# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 AntzCode
"""The control panel window (GTK 3): a header with the computer's name, its overall CPU and memory use and a
button to clear caches, then one row per registered project with a status dot (click to start or
stop it), its name, its CPU and memory use, and a launch button per launcher (its `./dev config.launchers`, or
"open" for its URL). `./dev ui` opens it; `./dev ui --tray` puts an icon in the
panel's tray instead, which shows and hides the window; `--install` adds a launcher to the desktop's
application menu (and, with --tray, starts the icon at login). Closing the window leaves every project as it is.

GTK is only needed here: the command line stays standard-library only. The tray icon uses XApp (Linux Mint);
without it, --tray opens the window as usual.
"""
from __future__ import annotations

import math
import os
import sys
import threading
import time
from pathlib import Path

import lpcp
import lpcp_monitor as mon
import lpcp_new as new
import lpcp_system as system

REPO = Path(__file__).resolve().parent.parent
ICON = REPO / "share" / "lpcp.svg"
APP_ID = "com.antzcode.lpcp"
WM_CLASS = "lpcp"
WIDTH = 450
REFRESH = 2.0           # seconds between refreshes; reading docker stats adds about 2 more
EDGE = 64               # px: with no work area known, a launch this close to a screen edge counts as a panel click
COLORS = {"green": (0.18, 0.74, 0.31, 1.0), "red": (0.89, 0.22, 0.21, 1.0), "off": (0.0, 0.0, 0.0, 0.25)}
CSS = b"""
.lpcp-dot, .lpcp-dot:hover, .lpcp-dot:active, .lpcp-dot:focus {
  padding: 4px; min-width: 0; min-height: 0;
  border-color: transparent; background: none; box-shadow: none;
}
.lpcp-name { font-weight: bold; }
.lpcp-dim { opacity: 0.45; }
.lpcp-note { opacity: 0.75; }
.lpcp-host { font-weight: bold; }
.lpcp-tool, .lpcp-tool:hover, .lpcp-tool:active, .lpcp-tool:focus {
  padding: 2px 4px; min-width: 0; min-height: 0;
}
.lpcp-launch, .lpcp-launch:hover, .lpcp-launch:active, .lpcp-launch:focus, .lpcp-launch:disabled {
  padding: 2px; min-width: 0; min-height: 0;
  border-color: transparent; background: none; box-shadow: none;
}
"""


# ---- launcher icons: a round, coloured badge with a white glyph per class (lpcp.LAUNCHER_CLASSES)

ICON_SIZE = 20          # px: a launcher icon's diameter
# The header's CPU and memory gauges: an arc from 7 o'clock, clockwise over the top, to 5 o'clock (300 degrees).
# Cairo's angles start at 3 o'clock and run clockwise: 7 o'clock is 120 degrees.
GAUGE_SIZE = 32         # px: the header's gauges
ROW_GAUGE_SIZE = 30     # px: a project row's: room for 4 digits
GAUGE_START = math.radians(120)
GAUGE_SWEEP = math.radians(300)
# Each gauge in its series' colour in the stats window (light and dark steps), so CPU and memory read the same.
GAUGE_COLORS = {"cpu": ("#257de0", "#338ced"), "mem": ("#6a4ce2", "#9887ef")}
LAUNCHER_COLORS = {     # badge colours, chosen to differ from each other and from the status dot's green and red
    "web": (0.20, 0.52, 0.89), "mail": (0.91, 0.45, 0.18), "db": (0.55, 0.36, 0.78),
    "logs": (0.15, 0.61, 0.58), "config": (0.74, 0.60, 0.10), "tool": (0.42, 0.47, 0.53),
}


def _ellipse(cr, x, y, rx, ry, start=0.0, end=2 * math.pi):
    cr.save()
    cr.translate(x, y)
    cr.scale(rx, ry)
    cr.arc(0, 0, 1, start, end)
    cr.restore()        # the path keeps its shape; the stroke that follows uses the normal line width


def _glyph_web(cr):     # a globe
    _ellipse(cr, 0, 0, 1, 1)
    cr.new_sub_path()
    _ellipse(cr, 0, 0, 0.45, 1)
    cr.move_to(-1, 0)
    cr.line_to(1, 0)


def _glyph_mail(cr):    # an envelope
    cr.rectangle(-1, -0.7, 2, 1.4)
    cr.move_to(-1, -0.7)
    cr.line_to(0, 0.1)
    cr.line_to(1, -0.7)


def _glyph_db(cr):      # a cylinder
    _ellipse(cr, 0, -0.65, 0.95, 0.35)
    cr.new_sub_path()
    _ellipse(cr, 0, 0, 0.95, 0.35, 0, math.pi)
    cr.new_sub_path()
    _ellipse(cr, 0, 0.65, 0.95, 0.35, 0, math.pi)
    cr.move_to(-0.95, -0.65)
    cr.line_to(-0.95, 0.65)
    cr.move_to(0.95, -0.65)
    cr.line_to(0.95, 0.65)


def _glyph_logs(cr):    # lines of text
    for y, x2 in ((-0.7, 1.0), (0.0, 0.5), (0.7, 0.8)):
        cr.move_to(-1, y)
        cr.line_to(x2, y)


def _glyph_config(cr):  # a gear
    cr.arc(0, 0, 0.5, 0, 2 * math.pi)
    for n in range(8):
        angle = n * math.pi / 4
        cr.new_sub_path()
        cr.move_to(0.7 * math.cos(angle), 0.7 * math.sin(angle))
        cr.line_to(1.0 * math.cos(angle), 1.0 * math.sin(angle))


def _glyph_tool(cr):    # a wrench: a ring open at the far end (the jaw), on a handle. A narrow gap reads as a magnifier
    cr.arc(-0.42, -0.42, 0.58, 4.88, 9.28)
    cr.move_to(-0.01, -0.01)
    cr.line_to(0.95, 0.95)


GLYPHS = {"web": _glyph_web, "mail": _glyph_mail, "db": _glyph_db, "logs": _glyph_logs,
          "config": _glyph_config, "tool": _glyph_tool}


def gauge_arc(fraction: float | None) -> tuple[float, float] | None:
    """The value arc's (start, end) angles for a share of 0..1; None when there's nothing to draw."""
    if fraction is None or fraction <= 0:
        return None
    return GAUGE_START, GAUGE_START + GAUGE_SWEEP * min(fraction, 1.0)


def gauge_figures(cpu: float | None, mem_gb: float | None) -> tuple[str, str]:
    """A project row's figures inside its gauges, without units: CPU in whole percent of one core, memory in GB
    to a tenth (whole GB from 100). Empty when nothing runs."""
    cpu_text = "" if cpu is None else f"{cpu:.0f}"
    mem_text = "" if mem_gb is None else f"{mem_gb:.1f}" if round(mem_gb, 1) < 100 else f"{mem_gb:.0f}"
    return cpu_text, mem_text


def project_shares(values: dict[str, float | None]) -> dict[str, float | None]:
    """Each project's share (0..1) of what every running lpcp project uses together; None when it runs nothing."""
    total = sum(v for v in values.values() if v)
    return {name: None if v is None else (v / total if total > 0 else 0.0) for name, v in values.items()}


BROOM_COLOR = (0.82, 0.56, 0.02)        # amber: something to look at, not a fault


def paint_broom(cr, size: float) -> None:
    """A broom leaning left (uncommitted changes): a handle, a band and splayed bristles."""
    cr.save()
    cr.translate(size / 2, size / 2)
    cr.rotate(math.pi / 5)                      # lean it
    u = size / 16
    cr.set_source_rgb(*BROOM_COLOR)
    cr.set_line_cap(1)                          # round
    cr.set_line_width(1.6 * u)
    cr.move_to(0, -7.5 * u)                     # the handle
    cr.line_to(0, -1 * u)
    cr.stroke()
    cr.rectangle(-2.2 * u, -1.5 * u, 4.4 * u, 2 * u)   # the band
    cr.fill()
    cr.move_to(-2.4 * u, 0.8 * u)               # the bristles
    cr.line_to(2.4 * u, 0.8 * u)
    cr.line_to(4.2 * u, 7.5 * u)
    cr.line_to(-4.2 * u, 7.5 * u)
    cr.close_path()
    cr.fill()
    cr.set_source_rgba(1, 1, 1, 0.55)           # a few gaps between bristles
    cr.set_line_width(0.7 * u)
    for x in (-1.6, 0, 1.6):
        cr.move_to(x * u, 3 * u)
        cr.line_to(x * 1.6 * u, 7.5 * u)
        cr.stroke()
    cr.restore()


def paint_launcher(cr, kind: str, size: float, alpha: float = 1.0, hover: bool = False, menu: bool = False) -> None:
    """Draw a launcher's icon, `size` px across, on a cairo context at its top left corner. An unknown class
    is drawn as a tool. `hover` lightens the badge; `menu` adds a small white triangle at the bottom right
    on a dark disc, which says the click opens a menu."""
    kind = kind if kind in GLYPHS else "tool"
    r, g, b = LAUNCHER_COLORS[kind]
    if hover:
        r, g, b = (c + (1 - c) * 0.25 for c in (r, g, b))
    radius = size / 2
    cr.save()
    cr.translate(radius, radius)
    cr.set_source_rgba(r, g, b, alpha)
    cr.arc(0, 0, radius - 0.5, 0, 2 * math.pi)
    cr.fill()
    cr.scale(radius * 0.52, radius * 0.52)      # glyph coordinates run -1..1
    cr.set_source_rgba(1, 1, 1, alpha)
    cr.set_line_width(0.3)
    cr.set_line_cap(1)      # round
    cr.set_line_join(1)
    GLYPHS[kind](cr)
    cr.stroke()
    cr.restore()
    if menu:
        cx, cy, d = size * 0.78, size * 0.78, size * 0.22
        cr.set_source_rgba(0.12, 0.12, 0.12, alpha)
        cr.arc(cx, cy, d * 1.15, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgba(1, 1, 1, alpha)
        cr.move_to(cx - d * 0.7, cy - d * 0.35)
        cr.line_to(cx + d * 0.7, cy - d * 0.35)
        cr.line_to(cx, cy + d * 0.55)
        cr.close_path()
        cr.fill()


SIDES = {0: "left", 1: "right", 2: "top", 3: "bottom"}   # Gtk.PositionType, as the tray reports the panel's side
TRAY_WAIT = 30.0       # s: how long --tray waits for the panel's tray applet to appear (it starts late at login)
FOCUS_GRACE = 0.5       # s: a tray click this soon after the window lost focus still counts as "it was in front"


def desktop_entry(tray: bool = False) -> str:
    command = f'"{REPO / "dev"}" ui' + (" --tray" if tray else "")
    if os.environ.get("LPCP_HOME"):
        command = f'env "LPCP_HOME={lpcp.home()}" {command}'
    return "\n".join([
        "[Desktop Entry]", "Type=Application", "Name=LPCP",
        "GenericName=Docker project control panel",
        "Comment=Start and stop your local docker projects", f"Exec={command}", f"Icon={ICON}",
        "Terminal=false", "Categories=Development;", f"StartupWMClass={WM_CLASS}",
        f"StartupNotify={'false' if tray else 'true'}", ""])


def install_launcher(tray: bool = False) -> list[str]:
    """Write the menu launcher; with tray, also an autostart entry (removed again by a plain --install)."""
    apps = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "applications"
    autostart = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "autostart" / "lpcp.desktop"
    apps.mkdir(parents=True, exist_ok=True)
    (apps / "lpcp.desktop").write_text(desktop_entry(tray), encoding="utf-8")
    done = [f"Launcher written to {apps / 'lpcp.desktop'}"]
    if tray:
        autostart.parent.mkdir(parents=True, exist_ok=True)
        autostart.write_text(desktop_entry(tray), encoding="utf-8")
        done.append(f"Autostart entry written to {autostart}: the tray icon starts when you log in")
    elif autostart.exists() and f'"{REPO / "dev"}" ui' in autostart.read_text(encoding="utf-8"):
        autostart.unlink()
        done.append(f"Autostart entry removed: {autostart}")
    return done


def anchor(point: tuple[int, int], side: str, monitor: tuple, size: tuple[int, int]):
    """Where to put the window for a click on its tray icon, like a menu dropping from the icon.
    `point` is what the tray reports: the panel's inner edge at the icon (top panel: the icon's left and bottom;
    bottom: left and top; left: right and top; right: left and top). Kept on the monitor.
    -> (gravity, x, y), (x, y) being the window corner named by the Gdk.Gravity."""
    x, y = point
    w, h = size
    mx, my, mw, mh = monitor

    def clamp(v, lo, hi):
        return max(lo, min(v, hi))

    if side == "top":
        return "NORTH_WEST", clamp(x, mx, mx + mw - w), y
    if side == "bottom":
        return "SOUTH_WEST", clamp(x, mx, mx + mw - w), y
    if side == "left":
        return "NORTH_WEST", x, clamp(y, my, my + mh - h)
    return "NORTH_EAST", x, clamp(y, my, my + mh - h)


def place(pointer: tuple[int, int], geometry: tuple, workarea: tuple, size: tuple[int, int]):
    """Where to put the window when it's launched with the pointer at `pointer` (on a panel launcher's icon):
    just inside the work area, against the panel the pointer is on, centred on the pointer.
    Rectangles are (x, y, width, height); size is the window's outer size.
    -> (gravity, x, y), where (x, y) is the window's corner named by the Gdk.Gravity; or None to leave the window
    where it is (the pointer is inside the work area: launched from a menu or a terminal).
    """
    px, py = pointer
    w, h = size
    ax, ay, aw, ah = workarea
    if tuple(workarea) == tuple(geometry):
        # No work area for this monitor (GTK knows it only for the primary one): if the pointer is near an edge,
        # take it as a panel there, as thick as twice the pointer's distance (launcher icons sit mid-panel).
        # Top and bottom panels (the usual layout) win in a corner: an icon at the end of a top panel is nearer
        # the side edge than the top.
        gx, gy, gw, gh = geometry
        distance = {"top": py - gy, "bottom": gy + gh - 1 - py, "left": px - gx, "right": gx + gw - 1 - px}
        edge = next((e for e in ("top", "bottom", "left", "right") if distance[e] < EDGE), None)
        if edge is None:
            return None
        t = 2 * distance[edge] + 1
        ax, ay, aw, ah = {"top": (gx, gy + t, gw, gh - t), "bottom": (gx, gy, gw, gh - t),
                          "left": (gx + t, gy, gw - t, gh), "right": (gx, gy, gw - t, gh)}[edge]

    def clamp(v, lo, hi):
        return max(lo, min(v, hi))

    if py < ay:
        return "NORTH_WEST", clamp(px - w // 2, ax, ax + aw - w), ay
    if py >= ay + ah:
        return "SOUTH_WEST", clamp(px - w // 2, ax, ax + aw - w), ay + ah
    if px < ax:
        return "NORTH_WEST", ax, clamp(py - h // 2, ay, ay + ah - h)
    if px >= ax + aw:
        return "NORTH_EAST", ax + aw, clamp(py - h // 2, ay, ay + ah - h)
    return None


def load_gtk():
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import Gdk, Gio, GLib, Gtk
    except (ImportError, ValueError) as e:
        raise lpcp.LpcpError(f"the panel needs GTK 3 for Python ({e}). On Debian/Ubuntu: "
                             "sudo apt install python3-gi gir1.2-gtk-3.0") from e
    return Gdk, Gio, GLib, Gtk


def load_xapp():
    """XApp's StatusIcon, or None (not Linux Mint, or no tray on the panel) with the reason."""
    try:
        import gi
        gi.require_version("XApp", "1.0")
        from gi.repository import XApp
    except (ImportError, ValueError):
        return None, "the tray icon needs XApp (Linux Mint: gir1.2-xapp-1.0)"
    # At login this can start before the panel's tray applet is up: give it a while instead of giving up.
    deadline = time.monotonic() + TRAY_WAIT
    while not XApp.StatusIcon.any_monitors():
        if time.monotonic() >= deadline:
            return None, "no XApp tray on the panel (Linux Mint: add the 'XApp Status Applet' to a panel)"
        time.sleep(0.5)
    return XApp, None


def main(args) -> int:
    tray = getattr(args, "tray", False)
    if getattr(args, "install", False):
        print("\n".join(install_launcher(tray)))
        if tray:
            print("Start it now with: ./dev ui --tray")
        else:
            print("To put it on the MATE panel: open the Applications menu > Programming, right-click LPCP, and "
                  "choose 'Add this launcher to panel'.")
        return 0
    Gdk, Gio, GLib, Gtk = load_gtk()
    XApp = None
    if tray:
        XApp, why = load_xapp()
        if XApp is None:
            print(f"lpcp: {why}; opening the window instead", file=sys.stderr)
    GLib.set_prgname(WM_CLASS)
    Gdk.set_program_class(WM_CLASS)
    build_classes(Gdk, Gio, GLib, Gtk)
    flags = Gio.ApplicationFlags.NON_UNIQUE if os.environ.get("LPCP_HOME") else Gio.ApplicationFlags.FLAGS_NONE
    app = Gtk.Application(application_id=APP_ID, flags=flags)
    app.panel = None

    def activate(application):
        # Runs on every launch: a second launch (any mode) hands over to this one, so each click on a panel
        # launcher brings the window to the launcher, or hides it when it's in front.
        if application.panel is None:
            application.panel = Panel(application, XApp)
            if XApp is not None:
                application.hold()      # stay alive with the window hidden: the tray icon is the way back
                return
            application.panel.move_to_launcher()
            application.panel.reveal(Gdk.CURRENT_TIME)
            return
        application.panel.launcher_click()

    app.connect("activate", activate)
    return app.run([sys.argv[0]])


# The widget classes subclass GTK types, so they are defined once GTK has loaded.
Panel = None


def build_classes(Gdk, Gio, GLib, Gtk) -> None:
    global Panel

    provider = Gtk.CssProvider()
    provider.load_from_data(CSS)
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), provider,
                                             Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    class Dot(Gtk.Button):
        """The status dot. Pulses while its project is starting or stopping."""

        def __init__(self, panel):
            super().__init__()
            self.panel, self.state, self.busy = panel, "off", None
            self.set_relief(Gtk.ReliefStyle.NONE)
            self.get_style_context().add_class("lpcp-dot")
            area = Gtk.DrawingArea()
            area.set_size_request(16, 16)
            area.connect("draw", self.draw)
            self.add(area)
            self.connect("enter-notify-event", lambda w, e: self.cursor("pointer"))
            self.connect("leave-notify-event", lambda w, e: self.cursor(None))

        def cursor(self, name):
            window = self.get_window()
            if window:
                window.set_cursor(Gdk.Cursor.new_from_name(self.get_display(), name) if name else None)

        def draw(self, area, cr):
            w, h = area.get_allocated_width(), area.get_allocated_height()
            r, g, b, a = COLORS["green" if self.busy else self.state]
            if self.busy:
                a = 0.3 + 0.7 * (0.5 + 0.5 * math.cos(self.panel.phase))
            cr.set_source_rgba(r, g, b, a)
            cr.arc(w / 2, h / 2, min(w, h) / 2 - 1, 0, 2 * math.pi)
            cr.fill()

    class Gauge(Gtk.DrawingArea):
        """A share as an arc donut from 7 o'clock to 5 o'clock, with a short text inside (its name, or a figure);
        the details are in the tooltip."""

        def __init__(self, key: str, title: str, size: int = GAUGE_SIZE, text: str | None = None):
            super().__init__()
            self.key, self.size = key, size
            self.text = key.upper() if text is None else text
            self.fraction: float | None = None
            self.set_size_request(size, size)
            self.set_valign(Gtk.Align.CENTER)
            self.get_accessible().set_name(title)
            self.connect("draw", self.draw)

        def set_value(self, fraction: float | None, tooltip: str, text: str | None = None) -> None:
            """fraction: how far round the arc (0..1); None draws the empty track. text: what's inside, if it changes."""
            if fraction != self.fraction or (text is not None and text != self.text):
                self.fraction = fraction
                self.text = self.text if text is None else text
                self.queue_draw()
            if tooltip != self.get_tooltip_text():
                self.set_tooltip_text(tooltip)
                self.get_accessible().set_description(tooltip)

        def draw(self, area, cr):
            w, h = self.get_allocated_width(), self.get_allocated_height()
            fg = self.get_style_context().get_color(self.get_state_flags())
            dark = 0.2126 * fg.red + 0.7152 * fg.green + 0.0722 * fg.blue > 0.5     # light text: a dark theme
            line = 3.0 if self.size >= GAUGE_SIZE else 2.5
            cx, cy, radius = w / 2, h / 2, min(w, h) / 2 - line / 2 - 0.5
            cr.set_line_width(line)
            cr.set_line_cap(1)                  # cairo.LINE_CAP_ROUND
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.15)
            cr.arc(cx, cy, radius, GAUGE_START, GAUGE_START + GAUGE_SWEEP)
            cr.stroke()
            arc = gauge_arc(self.fraction)
            if arc:
                color = Gdk.RGBA()
                color.parse(GAUGE_COLORS[self.key][1 if dark else 0])
                cr.set_source_rgba(color.red, color.green, color.blue, 1)
                cr.arc(cx, cy, radius, *arc)
                cr.stroke()
            if not self.text:
                return
            from gi.repository import Pango, PangoCairo
            layout = self.create_pango_layout(self.text)
            font = self.get_style_context().get_font(self.get_state_flags()).copy()
            font.set_weight(Pango.Weight.BOLD)
            room = 2 * (radius - line / 2) - 1.5        # the hole's width, less a margin
            # Figures: one size for every row, the largest that fits 4 digits, so 2, 112 and 1235 match.
            figures = self.text[:1].isdigit()
            for points in (7, 6.5, 6, 5.5, 5, 4.5) if figures else (6, 5.5):
                font.set_size(int(points * Pango.SCALE))
                layout.set_font_description(font)
                layout.set_text("8888" if figures else self.text, -1)
                if layout.get_pixel_extents()[1].width <= room:
                    break
            layout.set_text(self.text, -1)
            _, ext = layout.get_pixel_extents()
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.75)
            cr.move_to(cx - ext.width / 2 - ext.x, cy - ext.height / 2 - ext.y)
            PangoCairo.show_layout(cr, layout)

    class LaunchIcon(Gtk.Button):
        """A launcher: a round icon whose colour and glyph say what it opens (its class)."""

        def __init__(self, launcher):
            super().__init__()
            self.kind, self.hover, self.menu = launcher.kind, False, bool(launcher.items)
            self.set_relief(Gtk.ReliefStyle.NONE)
            self.set_focus_on_click(False)
            self.get_style_context().add_class("lpcp-launch")
            area = Gtk.DrawingArea()
            area.set_size_request(ICON_SIZE, ICON_SIZE)
            area.connect("draw", self.draw)
            self.add(area)
            self.connect("enter-notify-event", lambda w, e: self.hovered(True))
            self.connect("leave-notify-event", lambda w, e: self.hovered(False))

        def hovered(self, hover: bool) -> None:
            self.hover = hover and self.get_sensitive()
            window = self.get_window()
            if window:
                window.set_cursor(Gdk.Cursor.new_from_name(self.get_display(), "pointer") if self.hover else None)
            self.queue_draw()

        def draw(self, area, cr):
            paint_launcher(cr, self.kind, min(area.get_allocated_width(), area.get_allocated_height()),
                           alpha=1.0 if self.get_sensitive() else 0.3, hover=self.hover and self.get_sensitive(),
                           menu=self.menu)

    class ProjectRow(Gtk.ListBoxRow):
        def __init__(self, panel, name):
            super().__init__()
            self.set_activatable(False)
            self.set_selectable(False)
            self.dot = Dot(panel)
            self.dot.connect("clicked", lambda button: panel.toggle(name))
            self.label = Gtk.Label(label=name, xalign=0)
            self.label.set_ellipsize(3)        # Pango.EllipsizeMode.END
            self.label.get_style_context().add_class("lpcp-name")
            self.cpu = Gauge("cpu", f"{name}'s CPU use", ROW_GAUGE_SIZE, text="")
            self.mem = Gauge("mem", f"{name}'s memory use", ROW_GAUGE_SIZE, text="")
            self.panel, self.name = panel, name
            self.launch_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            self.launch_buttons: list = []
            self.shown_launchers: tuple = ()
            # Only for a project whose folder or ./dev is gone: it replaces the dot, the name is struck through.
            self.remove = Gtk.Button.new_from_icon_name("user-trash-symbolic", Gtk.IconSize.BUTTON)
            self.remove.set_relief(Gtk.ReliefStyle.NONE)
            self.remove.set_focus_on_click(False)
            self.remove.get_style_context().add_class("lpcp-tool")
            self.remove.set_tooltip_text(f"Remove {name} from LPCP")
            self.remove.connect("clicked", lambda *_: panel.forget(name))
            self.remove.set_no_show_all(True)
            self.gone: str | None = None
            # A broom beside the dot, only while git has changes not committed in the project's folder (the
            # name moves right to make room, so those rows stand out).
            self.broom = Gtk.DrawingArea()
            self.broom.set_size_request(16, 16)
            self.broom.set_valign(Gtk.Align.CENTER)
            self.broom.connect("draw", lambda area, cr: paint_broom(cr, min(area.get_allocated_width(),
                                                                            area.get_allocated_height())))
            self.broom.set_no_show_all(True)
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            box.set_margin_start(4)
            box.set_margin_end(8)
            box.pack_start(self.dot, False, False, 0)
            box.pack_start(self.remove, False, False, 0)      # in the dot's place, for a missing project
            box.pack_start(self.broom, False, False, 0)
            # The name opens the stack's stats window.
            name_box = Gtk.EventBox()
            name_box.add(self.label)
            name_box.connect("button-release-event", lambda w, e: (panel.stats(name) if e.button == 1 else None,
                                                                   True)[1])
            name_box.connect("enter-notify-event", lambda w, e: self.cursor(w, "pointer"))
            name_box.connect("leave-notify-event", lambda w, e: self.cursor(w, None))
            box.pack_start(name_box, True, True, 0)
            box.pack_start(self.launch_box, False, False, 0)     # left of the stats
            gauges = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
            gauges.pack_start(self.cpu, False, False, 0)
            gauges.pack_start(self.mem, False, False, 0)
            box.pack_start(gauges, False, False, 0)
            self.add(box)

        def set_launchers(self, launchers: list, running: bool, error: str | None) -> None:
            """One round icon per launcher, the default first; they work while the project runs."""
            if tuple(launchers) != self.shown_launchers:
                for button in self.launch_buttons:
                    self.launch_box.remove(button)
                self.launch_buttons = []
                for launcher in launchers:
                    button = LaunchIcon(launcher)
                    button.connect("clicked", lambda b, lch=launcher: self.clicked(b, lch))
                    self.launch_box.pack_start(button, False, False, 0)
                    self.launch_buttons.append(button)
                self.launch_box.show_all()
                self.shown_launchers = tuple(launchers)
            for button, launcher in zip(self.launch_buttons, launchers):
                usable = running or launcher.viewer     # logs can be read while the project is stopped
                button.set_sensitive(usable)
                tip = launcher.title if usable else f"{launcher.title}\n(start the project first)"
                if error and launcher.builtin:
                    tip += f"\nIts own launchers can't be read: {error}"
                button.set_tooltip_text(tip)

        def clicked(self, button, launcher) -> None:
            """A launch icon: run it, or for a menu launcher show its items and run the chosen one."""
            if not launcher.items:
                self.panel.launch(self.name, launcher)
                return
            menu = Gtk.Menu()
            for ident, title in launcher.items:
                entry = Gtk.MenuItem(label=title)
                entry.connect("activate", lambda e, i=ident: self.panel.launch(self.name, launcher, i))
                menu.append(entry)
            menu.show_all()
            menu.popup_at_widget(button, Gdk.Gravity.SOUTH_WEST, Gdk.Gravity.NORTH_WEST, None)

        def cursor(self, widget, name) -> None:
            window = widget.get_window()
            if window:
                window.set_cursor(Gdk.Cursor.new_from_name(self.get_display(), name) if name else None)

        def set_missing(self, why: str | None) -> None:
            if why == self.gone:
                return
            self.gone = why
            escaped = GLib.markup_escape_text(self.name)
            self.label.set_markup(f"<s>{escaped}</s>" if why else escaped)
            context = self.label.get_style_context()
            (context.add_class if why else context.remove_class)("lpcp-dim")
            self.remove.set_visible(bool(why))
            self.dot.set_visible(not why)

        def set_changes(self, changes) -> None:
            dirty = bool(changes and changes.files)
            if dirty != self.broom.get_visible():
                self.broom.set_visible(dirty)
            tip = changes.describe() if dirty else None
            if tip != self.broom.get_tooltip_text():
                self.broom.set_tooltip_text(tip)

        def update(self, row: mon.Row, busy: str | None, stats: bool,
                   shares: tuple[float | None, float | None] = (None, None)) -> None:
            self.set_missing(row.missing)
            self.set_changes(row.changes)
            self.set_launchers(row.launchers, row.state == "green" and not busy, row.launcher_error)
            self.dot.state, self.dot.busy = row.state, busy
            self.dot.queue_draw()
            if row.missing:
                self.dot.set_tooltip_text(f"Can't start or stop it: {row.missing}")
            elif busy:
                self.dot.set_tooltip_text("Starting..." if busy == "up" else "Stopping...")
            else:
                self.dot.set_tooltip_text("Click to start" if row.action == "up" else "Click to stop")
            why = f"Missing: {row.missing}" if row.missing else row.why
            self.label.set_tooltip_text("\n".join(x for x in (why, row.url, row.address and
                                                              f"address {row.address}",
                                                              "Click for its stats") if x))
            if not (stats or row.cpu is None):
                return                          # a quick refresh: keep the last figures
            # The arc: the project's share of what all running LPCP projects use; the tooltip: its own figures.
            of_all = "of what LPCP's running projects use together"
            across = f"across its {row.containers} running container{'s' if row.containers != 1 else ''}"
            cpu_share, mem_share = shares
            cpu_text, mem_text = gauge_figures(row.cpu, row.mem_gb)
            if row.cpu is None:
                self.cpu.set_value(None, "CPU: nothing of this project is running", "")
            else:
                self.cpu.set_value(cpu_share, f"CPU: {row.cpu:.1f}%, {100 * (cpu_share or 0):.0f}% {of_all}\n"
                                              f"Added up {across}. 100% = one full CPU core.", cpu_text)
            if row.mem_gb is None:
                self.mem.set_value(None, "Memory: nothing of this project is running", "")
            else:
                self.mem.set_value(mem_share, f"Memory: {row.mem_gb:.2f} GB, {100 * (mem_share or 0):.0f}% {of_all}\n"
                                              f"RAM in use, added up {across}. GB = 1,000,000,000 bytes.", mem_text)

    class Tray:
        """The tray icon (XApp): left click shows or hides the window, right click opens a small menu."""

        def __init__(self, panel, XApp):
            self.panel, self.XApp = panel, XApp
            self.icon = XApp.StatusIcon.new_with_name(WM_CLASS)
            self.icon.set_icon_name(str(ICON))           # XApp takes an icon name or a file path
            self.icon.set_tooltip_text("LPCP: click to show or hide")
            self.icon.connect("button-release-event", self.on_release)
            self.icon.connect("state-changed", self.on_state)
            menu = Gtk.Menu()
            for label, handler in (("Open", lambda item: panel.reveal(Gdk.CURRENT_TIME)),
                                   ("Quit LPCP", lambda item: panel.get_application().quit())):
                item = Gtk.MenuItem(label=label)
                item.connect("activate", handler)
                menu.append(item)
            menu.show_all()
            self.icon.set_secondary_menu(menu)
            self.icon.set_visible(True)

        def on_release(self, icon, x, y, button, timestamp, panel_position):
            if button == 1:
                self.panel.tray_click(x, y, SIDES.get(panel_position, "top"), timestamp)

        def on_state(self, icon, state):
            if state == self.XApp.StatusIconState.NO_SUPPORT:   # the tray went away: don't leave the window lost
                self.panel.tray_lost()

    class PanelWindow(Gtk.ApplicationWindow):
        def __init__(self, app, XApp=None):
            super().__init__(application=app, title="Lan Projects Control Panel")
            self.set_default_size(WIDTH, -1)
            self.set_border_width(6)
            try:
                self.set_icon_from_file(str(ICON))
            except GLib.Error:
                self.set_icon_name("applications-system")
            self.phase, self.pulsing, self.closed = 0.0, False, False
            self.current: dict[str, mon.Row] = {}
            self.rows: dict[str, ProjectRow] = {}
            self.reported: dict[str, str] = {}      # failures already sent as a notification
            self.actions = mon.Actions(on_change=lambda: GLib.idle_add(self.action_done))
            self.monitor = mon.Monitor(self.actions.failures)

            self.listbox = Gtk.ListBox()
            self.listbox.set_selection_mode(Gtk.SelectionMode.NONE)
            # A note under the list, only while there is something to say that the rows can't: the first read, or
            # an unreadable registry / unreachable docker. It's hidden the rest of the time.
            self.note = Gtk.Label(xalign=0, wrap=True, selectable=True)
            self.note.set_line_wrap_mode(2)  # Pango.WrapMode.WORD_CHAR (long paths)
            # Wrap at the window's width instead of widening it. The width request also makes the window's height
            # fit the wrapped text (otherwise GTK sizes it for the label at its narrowest, leaving a gap).
            self.note.set_max_width_chars(1)
            self.note.set_size_request(WIDTH - 12, -1)
            self.note.get_style_context().add_class("lpcp-note")
            self.note.set_no_show_all(True)
            self.set_note("Reading docker...")
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            box.pack_start(self.build_header(), False, False, 0)
            box.pack_start(Gtk.Separator(), False, False, 0)
            box.pack_start(self.listbox, False, False, 0)
            box.pack_start(self.note, False, False, 0)
            self.add(box)
            self.connect("destroy", self.on_destroy)
            self.connect("delete-event", self.on_close)
            self.focus_lost_at = 0.0
            self.panicking = False
            self.connect("focus-out-event", self.on_focus_out)

            self.wake = threading.Event()
            self.shown = threading.Event()      # cleared while hidden in the tray: no docker calls then
            self.tray = Tray(self, XApp) if XApp is not None else None
            if self.tray is None:
                self.shown.set()
            threading.Thread(target=self.poll, daemon=True).start()

        # ---- the header: this computer, its CPU and memory, and the caches it can clear

        def build_header(self):
            self.usage = system.Usage()
            self.usage.read()                   # the first CPU sample: the next refresh shows the use since now
            self.cache_sizes: dict[str, float | None] = {}
            self.clearing: system.Cache | None = None
            host = Gtk.Label(label=system.hostname(), xalign=0)
            host.set_ellipsize(3)               # Pango.EllipsizeMode.END
            host.get_style_context().add_class("lpcp-host")
            host.set_tooltip_text("This computer")
            self.host_cpu = Gauge("cpu", "CPU use of the whole computer")
            self.host_mem = Gauge("mem", "Memory (RAM) in use on the whole computer")
            self.show_usage(None, None)
            clean = Gtk.Button.new_from_icon_name("edit-clear-all-symbolic", Gtk.IconSize.BUTTON)
            clean.set_relief(Gtk.ReliefStyle.NONE)
            clean.set_focus_on_click(False)
            clean.get_style_context().add_class("lpcp-tool")
            clean.set_tooltip_text("Clear caches")
            clean.connect("clicked", self.caches_menu)
            self.clean_button = clean
            add = Gtk.Button.new_from_icon_name("list-add-symbolic", Gtk.IconSize.BUTTON)
            add.set_relief(Gtk.ReliefStyle.NONE)
            add.set_focus_on_click(False)
            add.get_style_context().add_class("lpcp-tool")
            add.set_tooltip_text("New project")
            add.connect("clicked", lambda *_: self.new_project())
            header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            header.set_margin_start(6)
            header.set_margin_end(4)
            header.pack_start(host, True, True, 0)
            gauges = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            gauges.pack_start(self.host_cpu, False, False, 0)
            gauges.pack_start(self.host_mem, False, False, 0)
            header.pack_start(gauges, False, False, 0)
            header.pack_start(add, False, False, 0)
            header.pack_start(clean, False, False, 0)
            return header

        def update_header(self) -> None:
            self.show_usage(*self.usage.read())

        def show_usage(self, cpu: float | None, mem: float | None) -> None:
            self.host_cpu.set_value(None if cpu is None else cpu / 100,
                                    f"CPU use of the whole computer: {'not read yet' if cpu is None else f'{cpu:.0f}%'}"
                                    "\n100% = every core fully busy.")
            self.host_mem.set_value(None if mem is None else mem / 100,
                                    f"Memory (RAM) in use on the whole computer: "
                                    f"{'not read yet' if mem is None else f'{mem:.0f}%'}\nAs `free` counts it.")

        def caches_menu(self, button) -> None:
            """The clear-caches button: a menu of the caches, their sizes filled in as they are measured."""
            menu = Gtk.Menu()
            items = {}
            if self.clearing is not None:
                busy = Gtk.MenuItem(label=f"Running {self.clearing.title}...")
                busy.set_sensitive(False)
                menu.append(busy)
                menu.append(Gtk.SeparatorMenuItem())
            for cache in system.CACHES:
                item = Gtk.MenuItem(label=f"{cache.title} (measuring...)")
                item.set_sensitive(False)
                item.set_tooltip_text(" ".join(cache.command))
                item.connect("activate", lambda i, c=cache: self.confirm_clear(c))
                menu.append(item)
                items[cache.id] = item
            menu.show_all()
            menu.popup_at_widget(button, Gdk.Gravity.SOUTH_EAST, Gdk.Gravity.NORTH_EAST, None)
            system.measure_all(lambda cache, size, error: GLib.idle_add(self.cache_measured, items[cache.id],
                                                                         cache, size, error))

        def cache_measured(self, item, cache, size, error) -> bool:
            self.cache_sizes[cache.id] = size
            if error:
                short = "not installed" if error.endswith("not installed") else "can't measure"
                item.set_label(f"{cache.title} ({short})")
                item.set_tooltip_text(f"{' '.join(cache.command)}\n{error}")
            else:
                item.set_label(f"{cache.title} ({system.format_size(size)})")
            item.set_sensitive(not error and self.clearing is None)
            return False

        def confirm_clear(self, cache) -> None:
            size = self.cache_sizes.get(cache.id)
            dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.WARNING,
                                       buttons=Gtk.ButtonsType.NONE, text="Are you sure?")
            dialog.format_secondary_text(
                f"This runs: {' '.join(cache.command)}\n\nIt deletes {cache.what[0].lower()}{cache.what[1:]}"
                f"\n\nIt frees about {system.format_size(size)} and can't be undone.")
            dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
            dialog.add_button(f"Run {cache.title}", Gtk.ResponseType.OK).get_style_context().add_class(
                "destructive-action")
            dialog.set_default_response(Gtk.ResponseType.CANCEL)
            response = dialog.run()
            dialog.destroy()
            if response != Gtk.ResponseType.OK or self.clearing is not None:
                return
            self.clearing = cache
            self.notify(f"Running {' '.join(cache.command)}...", "lpcp-caches")

            def work():
                try:
                    message = system.clear(cache, size)
                except Exception as e:  # never leave the menu stuck on "running"
                    message = f"{cache.title} failed: {e}"
                GLib.idle_add(self.clear_done, message)
            threading.Thread(target=work, daemon=True).start()

        def clear_done(self, message: str) -> bool:
            self.clearing = None
            self.notify(message, "lpcp-caches")
            return False

        # ---- a new project: the form, which hands the work to lpcp_new.create()

        def new_project(self) -> None:
            try:
                domain = lpcp.load_registry().settings["domain"]
            except Exception:  # a broken projects.toml: create() says what's wrong when it's submitted
                domain = lpcp.DEFAULTS["domain"]
            dialog = Gtk.Dialog(title="New project", transient_for=self, modal=True)
            dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
            dialog.add_button("Create", Gtk.ResponseType.OK).get_style_context().add_class("suggested-action")
            dialog.set_default_response(Gtk.ResponseType.OK)
            grid = Gtk.Grid(row_spacing=8, column_spacing=10, margin=12)
            dialog.get_content_area().add(grid)

            folder = Gtk.FileChooserButton(title="Choose or create the project folder",
                                           action=Gtk.FileChooserAction.SELECT_FOLDER)
            folder.set_create_folders(True)
            folder.set_hexpand(True)
            name = Gtk.Entry(activates_default=True, placeholder_text="shop")
            name_box = Gtk.Box(spacing=4)
            name_box.pack_start(name, True, True, 0)
            name_box.pack_start(Gtk.Label(label=f".{domain}"), False, False, 0)
            php = Gtk.ComboBoxText()
            for v in reversed(new.PHP_VERSIONS):
                php.append(v, f"PHP {v}")
            php.set_active_id(new.DEFAULT_PHP)
            mysql = Gtk.ComboBoxText()
            for v in reversed(new.MYSQL_VERSIONS):
                mysql.append(v, f"MySQL {v}")
            mysql.append("none", "No database")
            mysql.set_active_id(new.DEFAULT_MYSQL)
            pma = Gtk.CheckButton(label="phpMyAdmin", active=True)
            snapshots = Gtk.CheckButton(label="Snapshots (Garage + restic)", active=False)
            snapshots.set_tooltip_text("./dev snapshot save \"message\", list, delete and restore: "
                                       "the project's files and database")
            docroot = Gtk.Entry(text="public", activates_default=True)
            docroot.set_tooltip_text("The folder Apache serves, inside the project folder")
            start = Gtk.CheckButton(label="Start it when it's created", active=True)
            error = Gtk.Label(xalign=0, wrap=True, max_width_chars=48)
            error.set_no_show_all(True)

            rows = (("Folder", folder), ("Subdomain", name_box), ("Web server", php), ("Database", mysql),
                    ("", pma), ("", snapshots), ("Web root", docroot), ("", start))
            for n, (label, widget) in enumerate(rows):
                grid.attach(Gtk.Label(label=label, xalign=1), 0, n, 1, 1)
                grid.attach(widget, 1, n, 1, 1)
            grid.attach(error, 0, len(rows), 2, 1)

            named = {"auto": True}      # the subdomain follows the folder's name until it's typed in

            def folder_set(_):
                path = folder.get_filename()
                if path and named["auto"]:
                    name.set_text(new.default_name(path))
                    named["auto"] = True

            folder.connect("selection-changed", folder_set)
            name.connect("changed", lambda *_: named.update(auto=False))
            mysql.connect("changed", lambda *_: pma.set_sensitive(mysql.get_active_id() != "none"))
            dialog.show_all()
            while dialog.run() == Gtk.ResponseType.OK:
                db = mysql.get_active_id()
                stack = new.Stack(php=php.get_active_id(), mysql=None if db == "none" else db,
                                  phpmyadmin=pma.get_active() and db != "none",
                                  snapshots=snapshots.get_active(),
                                  docroot=docroot.get_text().strip())
                try:
                    if not folder.get_filename():
                        raise lpcp.LpcpError("choose a folder (the chooser can create one)")
                    made = new.create(name.get_text().strip(), folder.get_filename(), stack)
                except (lpcp.LpcpError, OSError) as e:
                    error.set_markup(f'<span foreground="#c01c28">{GLib.markup_escape_text(str(e))}</span>')
                    error.show()
                    continue
                self.notify(f"Created {made.name} ({stack.summary()}): {made.url}", "lpcp-new")
                if start.get_active():
                    self.start_when_listed = made.name
                self.wake.set()
                break
            dialog.destroy()

        # ---- showing and hiding

        def reveal(self, timestamp) -> None:
            self.show_all()
            self.present_with_time(timestamp)
            if not self.shown.is_set():
                self.shown.set()
                self.wake.set()                 # read docker straight away

        def conceal(self) -> None:
            self.hide()
            self.shown.clear()

        def in_front(self) -> bool:
            return self.get_visible() and (self.is_active() or time.monotonic() - self.focus_lost_at < FOCUS_GRACE)

        def tray_click(self, x: int, y: int, side: str, timestamp: int) -> None:
            # The tray doesn't pass key state, so read it now: Ctrl+Alt is still held as the click arrives.
            state = Gdk.Keymap.get_for_display(self.get_display()).get_modifier_state()
            panic_keys = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK
            if state & panic_keys == panic_keys:
                self.panic()
                return
            if self.in_front():
                self.conceal()
                return
            monitor = self.get_display().get_monitor_at_point(x, y)
            g = monitor.get_geometry()
            gdk_window = self.get_window()
            if gdk_window is not None and self.get_mapped():
                frame = gdk_window.get_frame_extents()
                size = (frame.width, frame.height)
            else:
                w, h = self.get_size()
                size = (w + 2, h + 32)          # not shown: allow for the window manager's frame
            gravity, wx, wy = anchor((x, y), side, (g.x, g.y, g.width, g.height), size)
            self.set_gravity(getattr(Gdk.Gravity, gravity))
            self.move(wx, wy)
            self.reveal(timestamp)
            self.move(wx, wy)       # again once shown: a window shown before reappears where it was otherwise

        def panic(self) -> None:
            """Ctrl+Alt+click on the tray icon: kill the busiest project (see lpcp_monitor.panic), off the UI
            thread, without showing the window; the result comes as a desktop notification."""
            if self.panicking:
                return
            self.panicking = True
            self.notify("Panic: finding the busiest project...")

            def work():
                try:
                    message = mon.panic(self.monitor)
                except Exception as e:  # never leave the panic button stuck
                    message = f"Panic failed: {e}"
                GLib.idle_add(self.panic_done, message)
            threading.Thread(target=work, daemon=True).start()

        def panic_done(self, message: str) -> bool:
            self.panicking = False
            self.notify(message)
            self.wake.set()
            return False

        def notify(self, text: str, nid: str = "lpcp-panic") -> None:
            note = Gio.Notification.new("LPCP")
            note.set_body(text)
            note.set_icon(Gio.FileIcon.new(Gio.File.new_for_path(str(ICON))))
            self.get_application().send_notification(nid, note)   # same id: replaces the last one

        def launcher_click(self) -> None:
            """Another launch handed over to this window: hide it if it's in front, else bring it to the launcher."""
            if self.get_visible() and self.is_active():
                self.conceal() if self.tray else self.iconify()
                return
            self.move_to_launcher()
            self.reveal(Gdk.CURRENT_TIME)

        def tray_lost(self) -> None:
            if self.tray is not None:
                self.tray = None
                self.get_application().release()    # closing the window quits again
                self.reveal(Gdk.CURRENT_TIME)

        def on_close(self, *_) -> bool:
            if self.tray is not None:
                self.conceal()
                return True                     # keep running in the tray
            return False

        def on_focus_out(self, *_) -> bool:
            self.focus_lost_at = time.monotonic()
            return False

        def move_to_launcher(self) -> None:
            """Put the window by the pointer's panel launcher (see place()); leave it be otherwise."""
            display = self.get_display()
            seat = display.get_default_seat()
            pointer = seat.get_pointer() if seat else None
            if pointer is None:
                return
            _, px, py = pointer.get_position()
            monitor = display.get_monitor_at_point(px, py)
            if monitor is None:
                return
            g, a = monitor.get_geometry(), monitor.get_workarea()
            gdk_window = self.get_window()
            if gdk_window is not None and self.get_mapped():
                frame = gdk_window.get_frame_extents()
                size = (frame.width, frame.height)
            else:
                w, h = self.get_size()
                size = (w + 2, h + 32)      # not shown yet: allow for the window manager's frame
            spot = place((px, py), (g.x, g.y, g.width, g.height), (a.x, a.y, a.width, a.height), size)
            if spot:
                gravity, x, y = spot
                self.set_gravity(getattr(Gdk.Gravity, gravity))
                self.move(x, y)

        # ---- background refresh

        def poll(self) -> None:
            fast = True
            while not self.closed:
                if not self.shown.is_set():
                    self.shown.wait()
                    fast = True
                    if self.closed:
                        break
                try:
                    snapshot = self.monitor.snapshot(stats=not fast)
                except Exception as e:  # keep refreshing: a launcher has nowhere to show a traceback
                    snapshot = mon.Snapshot(rows=list(self.current.values()), error=f"Can't read the projects: {e}")
                GLib.idle_add(self.apply, snapshot)
                # After a quick read (first run, or right after a start/stop), read cpu/mem straight away.
                fast = self.wake.wait(0 if fast else REFRESH)
                self.wake.clear()

        def apply(self, snapshot: mon.Snapshot) -> bool:
            if self.closed:
                return False
            names = [r.name for r in snapshot.rows]
            if names != list(self.rows):
                for child in self.listbox.get_children():
                    self.listbox.remove(child)
                self.rows = {name: ProjectRow(self, name) for name in names}
                for row in self.rows.values():
                    self.listbox.add(row)
                self.listbox.show_all()
                self.resize(max(WIDTH, self.get_size()[0]), 1)   # shrink to fit when rows go away
            self.current = {r.name: r for r in snapshot.rows}
            self.update_header()
            cpu = project_shares({r.name: r.cpu for r in snapshot.rows})
            mem = project_shares({r.name: r.mem_gb for r in snapshot.rows})
            for r in snapshot.rows:
                self.rows[r.name].update(r, self.actions.busy.get(r.name), snapshot.stats, (cpu[r.name], mem[r.name]))
            self.set_note(snapshot.error)
            pending = getattr(self, "start_when_listed", None)
            if pending and pending in self.current:     # a project just created with "Start it" ticked
                self.start_when_listed = None
                if self.current[pending].action == "up":
                    self.toggle(pending)
            # A failure the monitor has cleared (the project recovered) may notify again if it recurs.
            self.reported = {n: m for n, m in self.reported.items() if self.actions.failures.get(n) == m}
            return False

        # ---- start/stop

        def forget(self, name: str) -> None:
            """A missing project's remove button: after a confirmation, take it out of projects.toml."""
            row = self.current.get(name)
            dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                       buttons=Gtk.ButtonsType.NONE, text=f"Remove {name} from LPCP?")
            detail = f"{row.missing[0].upper()}{row.missing[1:]}.\n\n" if row and row.missing else ""
            running = (f"\n\n{row.containers} of its containers still run; stop them with docker if you no "
                       "longer need them.") if row and row.containers else ""
            dialog.format_secondary_text(f"{detail}This removes its entry from projects.toml and its address. "
                                         f"No files or containers are deleted.{running}")
            dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
            dialog.add_button("Remove", Gtk.ResponseType.OK).get_style_context().add_class("destructive-action")
            dialog.set_default_response(Gtk.ResponseType.CANCEL)
            response = dialog.run()
            dialog.destroy()
            if response != Gtk.ResponseType.OK:
                return
            try:
                lpcp.unregister(name)
            except (lpcp.LpcpError, OSError) as e:
                self.notify(f"Couldn't remove {name}: {e}", "lpcp-remove")
                return
            self.wake.set()

        def toggle(self, name: str) -> None:
            row = self.current.get(name)
            if row is None or row.missing or name in self.actions.busy:
                return
            if self.actions.request(name, row.action):
                self.rows[name].update(row, row.action, False)
                self.start_pulse()

        def stats(self, name: str) -> None:
            """A click on a project's name: its stats window, in its own process like the log viewer."""
            def work():
                ok, message = mon.open_stats(name)
                if not ok:
                    GLib.idle_add(self.notify, message, "lpcp-launch")
            threading.Thread(target=work, daemon=True).start()

        def launch(self, name: str, launcher, item: str | None = None) -> None:
            """A launch icon, or an item of a menu launcher: run it off the UI thread. Success needs no message
            (the browser opens); a failure is a notification."""
            def work():
                if launcher.viewer:
                    ok, message = mon.open_logs(name)
                else:
                    ok, message = mon.launch(name, None if launcher.builtin else launcher.app, item)
                if not ok:
                    GLib.idle_add(self.notify, message, "lpcp-launch")
            threading.Thread(target=work, daemon=True).start()

        def action_done(self) -> bool:
            """A start or stop finished. The dot says how it went; a failure is also sent as a notification."""
            if self.closed:
                return False
            failures = dict(self.actions.failures)
            for name, message in failures.items():
                if self.reported.get(name) != message:
                    self.notify(f"{name}: {message}", f"lpcp-{name}")
            self.reported = failures
            self.wake.set()
            return False

        def start_pulse(self) -> None:
            if not self.pulsing:
                self.pulsing = True
                GLib.timeout_add(50, self.pulse)

        def pulse(self) -> bool:
            if self.closed:
                return False
            self.phase += 0.25
            busy = self.actions.busy
            for name, row in self.rows.items():
                if row.dot.busy and name not in busy and name in self.current:
                    row.update(self.current[name], None, False)
                if name in busy:
                    row.dot.queue_draw()
            self.pulsing = bool(busy)
            return self.pulsing

        # ---- the note under the list

        def set_note(self, text: str | None) -> None:
            if (text or "") == self.note.get_text() and self.note.get_visible() == bool(text):
                return
            self.note.set_text(text or "")
            self.note.set_visible(bool(text))
            self.resize(self.get_size()[0], 1)      # fit the new text: shrink after a long message

        def on_destroy(self, *_) -> None:
            self.closed = True
            self.wake.set()
            self.shown.set()

    Panel = PanelWindow
