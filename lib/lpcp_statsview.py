# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 AntzCode
"""The stats window (GTK 3) for one project's stack: its CPU and memory over the last 5 minutes (one line chart
each, updated every second), its uptime, each container with its technology, uptime, CPU and memory, and the
volumes and folders they mount with their size.

`./dev stats <site>` opens it (so does a click on the project's name in the panel). The figures are gathered by
lpcp_stats.Collector in background threads; closing the window ends its `docker stats`. Each project has one
window; opening it again brings it forward.
"""
from __future__ import annotations

import math
import os
import re
import sys
import time
from datetime import datetime, timezone

import lpcp_stats as st

WIDTH, HEIGHT = 820, 720
CHART_HEIGHT = 120
TICK = 60               # seconds between the time axis' labels
AXIS_WIDTH = 64         # px left of each chart for its labels (more only if a label needs it)
CSS = b"""
.lpcp-stats-title { font-weight: bold; font-size: 120%; }
.lpcp-stats-heading { font-weight: bold; }
.lpcp-stats-value { font-feature-settings: "tnum"; font-weight: bold; }
.lpcp-stats-cell { font-feature-settings: "tnum"; }
.lpcp-stats-dim { opacity: 0.6; }
"""
# One hue per chart (each chart is a single series, named by its title): the reference palette's slot 1 (blue)
# and slot 7 (violet), with their steps for a light and a dark surface.
SERIES = {"cpu": {"light": "#257de0", "dark": "#338ced"}, "mem": {"light": "#6a4ce2", "dark": "#9887ef"}}
# The volumes bar: the reference palette's categorical slots in their validated order, light and dark steps;
# "Other" is a neutral grey. A label inside a block is white, or near-black on yellow (the palette's rule).
CATEGORICAL = (("#257de0", "#338ced"), ("#f47230", "#e76624"), ("#00b894", "#00a888"), ("#f2a600", "#d28e05"),
               ("#ee7fac", "#e24d8b"), ("#008a17", "#0aac23"), ("#6a4ce2", "#9887ef"), ("#ec4647", "#eb6263"))
OTHER = ("#8c8c8c", "#6e6e6e")
DARK_LABEL_ON = {"#f2a600"}
BAR_HEIGHT = 28
STATUS = {"running": (0.0, 0.54, 0.09), "stopped": (0.55, 0.55, 0.55)}


def part_color(slot: int | None, dark: bool) -> str:
    pair = OTHER if slot is None else CATEGORICAL[slot % len(CATEGORICAL)]
    return pair[1 if dark else 0]


def bar_blocks(shares: list[float], width: float, gap: float = 2.0) -> list[tuple[float, float]]:
    """(x, width) of each block of a 100% bar `width` px wide, with a `gap` px surface gap between blocks. A share
    of zero draws nothing; a tiny one still gets 1 px, so it can be seen and hovered."""
    shown = [s for s in shares if s > 0]
    room = max(0.0, width - gap * (len(shown) - 1))
    out, x = [], 0.0
    for share in shares:
        if share <= 0:
            out.append((x, 0.0))
            continue
        w = max(1.0, room * share)
        out.append((x, w))
        x += w + gap
    return out


def application_id(project_name: str) -> str:
    return "com.antzcode.lpcp.stats.p_" + re.sub(r"[^A-Za-z0-9]", "_", project_name)


def hex_rgb(value: str) -> tuple[float, float, float]:
    return tuple(int(value[i:i + 2], 16) / 255 for i in (1, 3, 5))


def ago_text(secs: int) -> str:
    """45 -> '45s', 120 -> '2m', 130 -> '2m 10s'."""
    if secs < 60:
        return f"{secs}s"
    return f"{secs // 60}m" + (f" {secs % 60}s" if secs % 60 else "")


def chart_points(history: list[st.Sample], key: str, now: float, width: float) -> list[list[tuple[float, float]]]:
    """The samples of the last HISTORY seconds as (x, value) runs: a missing sample breaks the line (a gap,
    never a zero). x runs from 0 (HISTORY seconds ago) to width (now)."""
    runs, run = [], []
    for sample in history:
        age = now - sample.at
        if age > st.HISTORY + 0.5:
            continue
        value = getattr(sample, key)
        if value is None:
            if run:
                runs.append(run)
            run = []
            continue
        run.append((width * (1 - age / st.HISTORY), value))
    if run:
        runs.append(run)
    return runs


def main(project) -> int:
    import lpcp_ui      # only for loading GTK the same way as the panel
    Gdk, Gio, GLib, Gtk = lpcp_ui.load_gtk()
    window_class = build_window_class(Gdk, GLib, Gtk)
    GLib.set_prgname("lpcp-stats")
    flags = Gio.ApplicationFlags.NON_UNIQUE if os.environ.get("LPCP_HOME") else Gio.ApplicationFlags.FLAGS_NONE
    app = Gtk.Application(application_id=application_id(project.name), flags=flags)
    app.window = None

    def activate(application):
        if application.window is None:
            application.window = window_class(application, project)
            application.window.show_all()
        application.window.present()

    app.connect("activate", activate)
    for sig in (2, 15):                 # SIGINT, SIGTERM: close the window, which ends its docker stats
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, lambda: (app.quit(), False)[1])
    try:
        return app.run([sys.argv[0]])
    finally:
        if app.window is not None:
            app.window.shutdown()


def build_window_class(Gdk, GLib, Gtk):
    provider = Gtk.CssProvider()
    provider.load_from_data(CSS)
    screen = Gdk.Screen.get_default()
    if screen is not None:
        Gtk.StyleContext.add_provider_for_screen(screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def label(text="", xalign=0.0, classes=(), ellipsize=None, width_chars=None):
        widget = Gtk.Label(label=text, xalign=xalign)
        for c in classes:
            widget.get_style_context().add_class(c)
        if ellipsize is not None:
            widget.set_ellipsize(ellipsize)     # Pango.EllipsizeMode: 1 start, 2 middle, 3 end
        if width_chars is not None:
            widget.set_width_chars(width_chars)
        return widget

    class Chart(Gtk.DrawingArea):
        """A single-series line chart of the last HISTORY seconds, with a hover crosshair and value."""

        def __init__(self, key: str, unit: str, floor: float, fmt):
            super().__init__()
            self.key, self.unit, self.floor, self.fmt = key, unit, floor, fmt
            self.history: list[st.Sample] = []
            self.hover_x: float | None = None
            self.set_size_request(-1, CHART_HEIGHT)
            self.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
            self.connect("draw", self.draw)
            self.connect("motion-notify-event", lambda w, e: self.hover(e.x))
            self.connect("leave-notify-event", lambda w, e: self.hover(None))

        def hover(self, x) -> None:
            self.hover_x = x
            self.queue_draw()

        def colors(self):
            ctx = self.get_style_context()
            fg = ctx.get_color(Gtk.StateFlags.NORMAL)
            ok, bg = ctx.lookup_color("theme_bg_color")
            if not ok:
                bg = Gdk.RGBA(1, 1, 1, 1) if fg.red + fg.green + fg.blue < 1.5 else Gdk.RGBA(0.1, 0.1, 0.1, 1)
            dark = 0.2126 * bg.red + 0.7152 * bg.green + 0.0722 * bg.blue < 0.5
            return fg, bg, hex_rgb(SERIES[self.key]["dark" if dark else "light"])

        def draw(self, area, cr) -> None:
            fg, bg, series = self.colors()
            layout = self.create_pango_layout("100%")
            _, logical = layout.get_pixel_extents()
            text_h = logical.height
            w, h = self.get_allocated_width(), self.get_allocated_height()
            now = time.monotonic()
            runs = chart_points(self.history, self.key, now, 1.0)
            values = [v for run in runs for _, v in run]
            ceiling = st.nice_ceiling(max(values, default=0.0), self.floor)
            ticks = [(ceiling * frac, self.fmt(ceiling * frac, top=ceiling)) for frac in (0.0, 0.5, 1.0)]
            widest = 0
            for _, tick in ticks:
                layout.set_text(tick, -1)
                widest = max(widest, layout.get_pixel_extents()[1].width)
            left, right, top, bottom = max(widest + 10, AXIS_WIDTH), 10, 6, text_h + 6   # both charts align
            plot_w, plot_h = max(1, w - left - right), max(1, h - top - bottom)
            runs = [[(x * plot_w, v) for x, v in run] for run in runs]

            def y_of(v):
                return top + plot_h * (1 - v / ceiling)

            def text(s, x, y, align="left", alpha=0.6):
                layout.set_text(s, -1)
                _, ext = layout.get_pixel_extents()
                dx = {"left": 0, "right": -ext.width, "center": -ext.width / 2}[align]
                cr.set_source_rgba(fg.red, fg.green, fg.blue, alpha)
                cr.move_to(x + dx, y)
                from gi.repository import PangoCairo
                PangoCairo.show_layout(cr, layout)

            # Gridlines: hairlines, recessive; labels in the text ink.
            cr.set_line_width(1)
            for value, tick in ticks:
                y = round(y_of(value)) + 0.5
                cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.12)
                cr.move_to(left, y)
                cr.line_to(left + plot_w, y)
                cr.stroke()
                text(tick, left - 6, y - text_h / 2, "right")
            for secs in range(st.HISTORY, -1, -TICK):         # a label and a faint line each minute
                x = left + plot_w * (1 - secs / st.HISTORY)
                align = "left" if secs == st.HISTORY else "right" if secs == 0 else "center"
                text("now" if secs == 0 else f"-{ago_text(secs)}", x, top + plot_h + 4, align)
                if 0 < secs < st.HISTORY:
                    cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.06)
                    cr.move_to(round(x) + 0.5, top)
                    cr.line_to(round(x) + 0.5, top + plot_h)
                    cr.stroke()

            if not values:
                text("no data: nothing of it is running" if self.history else "measuring...",
                     left + plot_w / 2, top + plot_h / 2 - text_h / 2, "center")
                return
            r, g, b = series
            for run in runs:
                pts = [(left + x, y_of(v)) for x, v in run]
                if len(pts) > 1:            # the area wash, then the line
                    cr.move_to(pts[0][0], top + plot_h)
                    for x, y in pts:
                        cr.line_to(x, y)
                    cr.line_to(pts[-1][0], top + plot_h)
                    cr.close_path()
                    cr.set_source_rgba(r, g, b, 0.10)
                    cr.fill()
                    cr.set_line_width(2)
                    cr.set_line_join(1)     # round
                    cr.set_line_cap(1)
                    cr.move_to(*pts[0])
                    for x, y in pts[1:]:
                        cr.line_to(x, y)
                    cr.set_source_rgb(r, g, b)
                    cr.stroke()
            # The latest value: an end marker with a ring in the surface colour.
            last_run = runs[-1]
            ex, ev = left + last_run[-1][0], last_run[-1][1]
            self.marker(cr, ex, y_of(ev), series, bg)

            if self.hover_x is not None and left <= self.hover_x <= left + plot_w:
                points = [(left + x, v) for run in runs for x, v in run]
                hx, hv = min(points, key=lambda p: abs(p[0] - self.hover_x))
                cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.35)
                cr.set_line_width(1)
                cr.move_to(round(hx) + 0.5, top)
                cr.line_to(round(hx) + 0.5, top + plot_h)
                cr.stroke()
                self.marker(cr, hx, y_of(hv), series, bg)
                ago = round((left + plot_w - hx) / plot_w * st.HISTORY)
                tip = f"{self.fmt(hv, exact=True)}   {'now' if ago == 0 else f'{ago_text(ago)} ago'}"
                layout.set_text(tip, -1)
                _, ext = layout.get_pixel_extents()
                bx = min(max(hx + 10, left), left + plot_w - ext.width - 12)
                if hx + 10 + ext.width + 12 > left + plot_w:
                    bx = hx - ext.width - 22
                by = top + 2
                cr.rectangle(bx, by, ext.width + 12, ext.height + 6)
                cr.set_source_rgba(bg.red, bg.green, bg.blue, 0.95)
                cr.fill_preserve()
                cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.25)
                cr.stroke()
                text(tip, bx + 6, by + 3, alpha=1.0)

        def marker(self, cr, x, y, series, bg):
            cr.arc(x, y, 6, 0, 2 * math.pi)             # the 2px ring in the surface colour
            cr.set_source_rgba(bg.red, bg.green, bg.blue, 1)
            cr.fill()
            cr.arc(x, y, 4, 0, 2 * math.pi)             # an 8px dot
            cr.set_source_rgb(*series)
            cr.fill()

    def is_dark(widget) -> bool:
        ok, bg = widget.get_style_context().lookup_color("theme_bg_color")
        return ok and 0.2126 * bg.red + 0.7152 * bg.green + 0.0722 * bg.blue < 0.5

    def share_text(share: float) -> str:
        return "<1%" if share < 0.01 else f"{share * 100:.0f}%"

    class VolumeBar(Gtk.DrawingArea):
        """A tall segmented bar: each volume's share of the space, its share printed inside when it fits."""

        def __init__(self):
            super().__init__()
            self.parts: list[st.Part] = []
            self.blocks: list[tuple[float, float]] = []
            self.labelled: set[int] = set()     # parts whose share is printed inside their block
            self.set_size_request(-1, BAR_HEIGHT)
            self.set_has_tooltip(True)
            self.connect("draw", self.draw)
            self.connect("query-tooltip", self.tooltip)

        def set_parts(self, parts) -> None:
            self.parts = parts
            self.queue_draw()

        def draw(self, area, cr) -> None:
            from gi.repository import PangoCairo
            w = self.get_allocated_width()
            dark = is_dark(self)
            if not self.parts:
                fg = self.get_style_context().get_color(Gtk.StateFlags.NORMAL)
                cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.08)
                self.rounded(cr, 0, 0, w, BAR_HEIGHT)
                cr.fill()
                return
            self.blocks = bar_blocks([p.share for p in self.parts], w)
            self.labelled = set()
            layout = self.create_pango_layout("")
            for n, (part, (x, bw)) in enumerate(zip(self.parts, self.blocks)):
                if bw <= 0:
                    continue
                color = part_color(part.slot, dark)
                cr.set_source_rgb(*hex_rgb(color))
                self.rounded(cr, x, 0, bw, BAR_HEIGHT)
                cr.fill()
                layout.set_text(share_text(part.share), -1)
                _, ext = layout.get_pixel_extents()
                if ext.width + 12 <= bw:            # only when it fits with room on both sides
                    ink = (0.043, 0.043, 0.043) if color in DARK_LABEL_ON else (1, 1, 1)
                    cr.set_source_rgb(*ink)
                    cr.move_to(x + 6, (BAR_HEIGHT - ext.height) / 2)
                    PangoCairo.show_layout(cr, layout)
                    self.labelled.add(n)

        @staticmethod
        def rounded(cr, x, y, w, h, r=4.0):
            r = min(r, w / 2, h / 2)
            cr.new_sub_path()
            cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
            cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
            cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
            cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
            cr.close_path()

        def tooltip(self, widget, x, y, keyboard, tip) -> bool:
            for part, (bx, bw) in zip(self.parts, self.blocks):
                if bw > 0 and bx - 1 <= x <= bx + bw + 1:
                    names = "\n".join(v.name for v in part.members) if part.key is None else part.title
                    tip.set_text(f"{names}\n{st.format_size(part.size)}, {share_text(part.share)} of the space")
                    return True
            return False

    def cpu_fmt(v, exact=False, top=None):
        return f"{v:.1f}%" if exact else f"{v:g}%"

    def mem_fmt(v, exact=False, top=None):
        """An axis label uses the unit of the axis' top, so one axis never mixes GB and MB."""
        gb = (top if top is not None else v) >= 1
        if exact:
            return f"{v:.2f} GB" if gb else f"{v * 1000:.0f} MB"
        return f"{v:g} GB" if gb else f"{v * 1000:g} MB"

    class StatsWindow(Gtk.ApplicationWindow):
        def __init__(self, app, project, collector=None):
            super().__init__(application=app, title=f"{project.name}: stats")
            self.set_default_size(WIDTH, HEIGHT)
            self.project = project
            self.collector = collector or st.Collector(project)
            self.closed = False
            self.container_key = None
            self.volume_key = None
            self.container_cells: dict[str, tuple] = {}
            self.volume_cells: dict[tuple, Gtk.Label] = {}

            outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=12)
            head = Gtk.Box(spacing=8)
            head.pack_start(label(project.name, classes=("lpcp-stats-title",)), False, False, 0)
            self.summary = label("Reading docker...", classes=("lpcp-stats-dim",))
            head.pack_start(self.summary, False, False, 0)
            outer.pack_start(head, False, False, 0)
            self.error = label(classes=("lpcp-stats-dim",))
            self.error.set_line_wrap(True)
            self.error.set_no_show_all(True)
            outer.pack_start(self.error, False, False, 0)

            self.cpu_chart = Chart("cpu", "%", 10.0, cpu_fmt)
            self.mem_chart = Chart("mem", "GB", 0.1, mem_fmt)
            self.cpu_value = label(xalign=1, classes=("lpcp-stats-value",))
            self.mem_value = label(xalign=1, classes=("lpcp-stats-value",))
            charts = Gtk.Box(spacing=16, homogeneous=True)          # CPU and memory side by side
            for title, tip, chart, value in (
                    ("CPU", "CPU use of all its running containers, added up, each second.\n"
                     "100% = one full CPU core, so a busy stack can go above 100%.", self.cpu_chart, self.cpu_value),
                    ("Memory", "Memory (RAM) in use by all its running containers, added up, each second.\n"
                     "GB = 1,000,000,000 bytes.", self.mem_chart, self.mem_value)):
                column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                row = Gtk.Box(spacing=8)
                heading = label(title, classes=("lpcp-stats-heading",))
                heading.set_tooltip_text(tip)
                row.pack_start(heading, False, False, 0)
                row.pack_end(value, False, False, 0)
                column.pack_start(row, False, False, 0)
                column.pack_start(chart, False, False, 0)
                charts.pack_start(column, True, True, 0)
            outer.pack_start(charts, False, False, 0)

            # Volumes: one 100% bar of the space they take, and a key listing each.
            vol_head = Gtk.Box(spacing=8)
            heading = label("Volumes and folders", classes=("lpcp-stats-heading",))
            heading.set_tooltip_text("What its containers mount, and the space each takes on disk.\n"
                                     "Sizes are measured when the window opens, then every minute.")
            vol_head.pack_start(heading, False, False, 0)
            self.volume_total = label(xalign=1, classes=("lpcp-stats-value",))
            vol_head.pack_end(self.volume_total, False, False, 0)
            outer.pack_start(vol_head, False, False, 0)
            self.volume_bar = VolumeBar()
            outer.pack_start(self.volume_bar, False, False, 0)
            self.volume_grid = Gtk.Grid(column_spacing=12, row_spacing=4)
            outer.pack_start(self.volume_grid, False, False, 0)

            details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            details.pack_start(label("Containers", classes=("lpcp-stats-heading",)), False, False, 0)
            self.container_grid = Gtk.Grid(column_spacing=14, row_spacing=4)
            details.pack_start(self.container_grid, False, False, 0)
            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroll.add(details)
            outer.pack_start(Gtk.Separator(), False, False, 0)
            outer.pack_start(scroll, True, True, 0)
            self.add(outer)
            self.connect("destroy", lambda w: self.shutdown())
            self.connect("key-press-event", self.on_key)
            self.refresh()
            GLib.timeout_add(int(st.SAMPLE * 1000), self.refresh)

        def on_key(self, widget, event) -> bool:
            if event.keyval == Gdk.KEY_Escape or (event.state & Gdk.ModifierType.CONTROL_MASK
                                                   and event.keyval in (Gdk.KEY_w, Gdk.KEY_q)):
                self.close()
                return True
            return False

        # ---- once a second: everything from the collector's last readings

        def refresh(self) -> bool:
            if self.closed:
                return False
            view = self.collector.view()
            now = datetime.now(timezone.utc)
            containers, per = view["containers"], view["per_container"]
            running = [c for c in containers if c.running]
            if not view["read"]:
                self.summary.set_text("Reading docker...")
            elif not containers:
                self.summary.set_text("no containers: it hasn't been started")
            else:
                started = st.stack_started(containers)
                text = f"{len(running)} of {len(containers)} container{'s' if len(containers) != 1 else ''} running"
                if started:
                    text += f"   up {st.duration(st.since(started, now))}"
                self.summary.set_text(text)
                self.summary.set_tooltip_text(
                    f"Up since {started.astimezone().strftime('%Y-%m-%d %H:%M:%S')}: when its longest-running "
                    "container started." if started else "None of its containers is running.")
            if view["error"]:
                self.error.set_text(view["error"])
                self.error.show()
            else:
                self.error.hide()
            last = next((s for s in reversed(view["history"]) if s.cpu is not None), None)
            fresh = last is not None and view["history"] and view["history"][-1] is last
            self.cpu_value.set_text(cpu_fmt(last.cpu, exact=True) if fresh else "-")
            self.mem_value.set_text(mem_fmt(last.mem, exact=True) if fresh else "-")
            for chart in (self.cpu_chart, self.mem_chart):
                chart.history = view["history"]
                chart.queue_draw()
            self.update_containers(containers, per, now)
            self.update_volumes(view["volumes"], view["measured"])
            return True

        def update_containers(self, containers, per, now) -> None:
            key = tuple((c.id, c.running) for c in containers)
            if key != self.container_key:
                self.container_key = key
                for child in self.container_grid.get_children():
                    self.container_grid.remove(child)
                self.container_cells = {}
                for col, (title, xalign) in enumerate((("", 0), ("Container", 0), ("Technology", 0),
                                                       ("Uptime", 0), ("CPU", 1), ("Memory", 1))):
                    if containers:
                        self.container_grid.attach(label(title, xalign, ("lpcp-stats-dim",)), col, 0, 1, 1)
                for n, c in enumerate(containers, start=1):
                    dot = Gtk.DrawingArea()
                    dot.set_size_request(10, 10)
                    dot.set_valign(Gtk.Align.CENTER)
                    rgb = STATUS["running" if c.running else "stopped"]
                    dot.connect("draw", lambda a, cr, rgb=rgb: (cr.set_source_rgb(*rgb),
                                                                cr.arc(5, 5, 4, 0, 2 * math.pi), cr.fill()))
                    dot.set_tooltip_text(c.status)
                    name = label(c.service, ellipsize=3)
                    name.set_hexpand(True)
                    name.set_tooltip_text(f"{c.name}\nimage {c.image}\nid {c.id}")
                    tech = label(c.technology, ellipsize=3)
                    tech.set_tooltip_text(c.image)
                    cells = (label(classes=("lpcp-stats-cell",)), label(xalign=1, classes=("lpcp-stats-cell",)),
                             label(xalign=1, classes=("lpcp-stats-cell",)))
                    for col, widget in enumerate((dot, name, tech) + cells):
                        self.container_grid.attach(widget, col, n, 1, 1)
                    self.container_cells[c.id] = cells
                if not containers:
                    self.container_grid.attach(label("None yet.", classes=("lpcp-stats-dim",)), 0, 1, 6, 1)
                self.container_grid.show_all()
            for c in containers:
                uptime, cpu, mem = self.container_cells[c.id]
                uptime.set_text(st.container_uptime(c, now))
                figures = per.get(c.id)
                cpu.set_text(cpu_fmt(figures[0], exact=True) if figures else "-")
                mem.set_text(mem_fmt(figures[1], exact=True) if figures else "-")

        def update_volumes(self, vols, measured) -> None:
            """The bar, then its key: one row per volume or folder, in the bar's order, with a swatch of its
            colour (none when it takes no space or isn't measured), where it's mounted, its size and its share."""
            parts, total = st.distribution(vols)
            self.volume_bar.set_parts(parts)
            self.volume_bar.set_visible(bool(vols))
            pending = any((v.kind, v.name) not in measured for v in vols)
            self.volume_total.set_text(f"{st.format_size(total)} in all" + (" so far" if pending else "")
                                       if total else "")
            dark = is_dark(self)
            part_of = {}
            for part in parts:
                for v in part.members:
                    part_of[(v.kind, v.name)] = part
            in_bar = [m for part in parts for m in part.members]
            order = in_bar + [v for v in vols if v not in in_bar]       # the bar's order, then the rest
            key = (tuple((v.kind, v.name, v.size, (v.kind, v.name) in measured) for v in order),
                   tuple((p.key, p.slot) for p in parts), dark, frozenset(self.volume_bar.labelled))
            if key == self.volume_key:
                return
            self.volume_key = key
            for child in self.volume_grid.get_children():
                self.volume_grid.remove(child)
            if not vols:
                self.volume_grid.attach(label("None.", classes=("lpcp-stats-dim",)), 0, 0, 5, 1)
                self.volume_grid.show_all()
                return
            home = os.path.expanduser("~")
            folded = {id(v) for p in parts if p.key is None for v in p.members}
            for n, v in enumerate(order):
                part = part_of.get((v.kind, v.name))
                swatch = Gtk.DrawingArea()
                swatch.set_size_request(12, 12)
                swatch.set_valign(Gtk.Align.CENTER)
                if part is not None:
                    rgb = hex_rgb(part_color(part.slot, dark))
                    swatch.connect("draw", lambda a, cr, rgb=rgb: (cr.set_source_rgb(*rgb),
                                                                   VolumeBar.rounded(cr, 0, 0, 12, 12, 3), cr.fill()))
                shown = v.name if v.kind == "volume" else re.sub(f"^{re.escape(home)}", "~", v.name)
                name = label(shown + ("  (in Other)" if id(v) in folded else ""), ellipsize=2, width_chars=28)
                name.set_tooltip_text(f"{'Docker volume' if v.kind == 'volume' else 'Folder'}: {v.name}")
                used = label(", ".join(v.used_by), ellipsize=3, classes=("lpcp-stats-dim",))
                used.set_hexpand(True)
                used.set_tooltip_text("Mounted at:\n" + "\n".join(v.used_by))
                size = label(xalign=1, classes=("lpcp-stats-cell",))
                share = label(xalign=1, classes=("lpcp-stats-cell", "lpcp-stats-dim"), width_chars=4)
                if (v.kind, v.name) not in measured:
                    size.set_text("measuring...")
                elif v.size is None:
                    size.set_text("?")
                    size.set_tooltip_text("Can't be measured (no permission to read all of it, or it took too long)")
                else:
                    size.set_text(st.format_size(v.size))
                    printed = part is not None and part.key is not None and \
                        parts.index(part) in self.volume_bar.labelled
                    if total and v.size and not printed:      # a share the bar couldn't print inside its block
                        share.set_text(share_text(v.size / total))
                for col, widget in enumerate((swatch, name, used, size, share)):
                    self.volume_grid.attach(widget, col, n, 1, 1)
            self.volume_grid.show_all()

        def shutdown(self) -> None:
            if not self.closed:
                self.closed = True
                self.collector.stop()

    return StatsWindow
