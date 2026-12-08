# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 AntzCode
"""The panel's logic (no GTK, no display, no docker: docker's output is faked)."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import lpcp  # noqa: E402
import lpcp_monitor as mon  # noqa: E402


class Parsing(unittest.TestCase):
    def test_bytes(self):
        self.assertEqual(mon.parse_bytes("20.71MiB"), 20.71 * 1024 ** 2)
        self.assertEqual(mon.parse_bytes("1.5GiB"), 1.5 * 1024 ** 3)
        self.assertEqual(mon.parse_bytes("512kB"), 512e3)
        self.assertEqual(mon.parse_bytes("0B"), 0)
        self.assertEqual(mon.parse_bytes("--"), 0)
        self.assertEqual(mon.parse_bytes(""), 0)

    def test_cpu(self):
        self.assertEqual(mon.parse_cpu("12.34%"), 12.34)
        self.assertEqual(mon.parse_cpu("--"), 0)

    def test_published(self):
        ports = "0.0.0.0:443->443/tcp, [::]:443->443/tcp, 127.0.0.2:8080->80/tcp, 5432/tcp, 0.0.0.0:53->53/udp"
        self.assertEqual(mon.parse_published(ports),
                         {("0.0.0.0", 443), ("[::]", 443), ("127.0.0.2", 8080), ("0.0.0.0", 53)})
        self.assertEqual(mon.parse_published(""), set())
        # docker collapses adjacent ports (seen with Docker 29)
        self.assertEqual(mon.parse_published("80/tcp, 127.0.0.9:3000-3002->3000-3002/tcp, 127.0.0.9:3005->3005/tcp"),
                         {("127.0.0.9", 3000), ("127.0.0.9", 3001), ("127.0.0.9", 3002), ("127.0.0.9", 3005)})

    def test_ps_and_stats(self):
        ps = mon.parse_ps("0123456789abcdef\t/srv/a\t127.0.0.2:80->80/tcp\nfedcba987654\t\t\n")
        self.assertEqual([(c.id, c.workdir, c.published) for c in ps],
                         [("0123456789ab", "/srv/a", {("127.0.0.2", 80)}), ("fedcba987654", "", set())])
        stats = mon.parse_stats("0123456789ab\t1.50%\t100MiB / 62.76GiB\nbad line\n")
        self.assertEqual(stats, {"0123456789ab": (1.5, 100 * 1024 ** 2)})

    def test_belongs(self):
        self.assertTrue(mon.belongs("/srv/a", Path("/srv/a")))
        self.assertTrue(mon.belongs("/srv/a/infra", Path("/srv/a")))   # compose file in a subfolder
        self.assertFalse(mon.belongs("/srv/ab", Path("/srv/a")))
        self.assertFalse(mon.belongs("", Path("/srv/a")))

    def test_web_addresses(self):
        c = [mon.Container("x", "/a", {("0.0.0.0", 443), ("[::]", 443), ("127.0.0.1", 5432)})]
        self.assertEqual(mon.web_addresses(c, 443, "192.168.1.5"), ["192.168.1.5"])
        self.assertEqual(mon.web_addresses(c, 443, None), ["127.0.0.1"])
        self.assertEqual(mon.web_addresses(c, 80, "127.0.0.2"), [])

    def test_host_network(self):
        # A host-network container publishes nothing; it is probed on the project's address
        ps = mon.parse_ps("0123456789ab\t/srv/piki/docker\t\thost\nfedcba987654\t/srv/b\t\tb_default,host2\n")
        self.assertEqual([c.host_network for c in ps], [True, False])
        self.assertEqual(mon.web_addresses(ps[:1], 3000, "127.0.0.7"), ["127.0.0.7"])
        self.assertEqual(mon.web_addresses(ps[:1], 3000, None), ["127.0.0.1"])
        self.assertEqual(mon.web_addresses(ps[1:], 3000, "127.0.0.7"), [])

    def test_state(self):
        self.assertEqual(mon.derive_state(True, True, None)[0], "green")
        self.assertEqual(mon.derive_state(True, True, "start failed")[0], "green")   # running wins
        self.assertEqual(mon.derive_state(True, False, None)[0], "red")
        self.assertEqual(mon.derive_state(False, False, "start failed"), ("red", "start failed"))
        self.assertEqual(mon.derive_state(False, False, None)[0], "off")

    def test_failure_line(self):
        lines = ["p1: starting on 127.0.0.2 ...", "Error response from daemon: boom", "p1: start command failed"]
        self.assertEqual(mon.failure_line("p1", lines), "start command failed")
        self.assertEqual(mon.failure_line("p1", ["error: not registered: p1 (see ./dev ls)"]),
                         "error: not registered: p1 (see ./dev ls)")
        self.assertEqual(mon.failure_line("p1", ["something odd"]), "something odd")
        self.assertEqual(mon.failure_line("p1", []), "failed")


class Snapshot(unittest.TestCase):
    """Monitor.snapshot() against a temporary registry and faked docker output."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        for d in ("web", "lan", "idle"):
            (root / d).mkdir()
        (root / "projects.toml").write_text(f"""
[projects.web]
dir = "{root / 'web'}"
bind = "127.0.0.2"
[projects.lan]
dir = "{root / 'lan'}"
bind = "192.168.1.5"
port = 443
proxy = false
[projects.idle]
dir = "{root / 'idle'}"
bind = "127.0.0.3"
up = "BIND={{bind}} docker compose up -d"
down = "docker compose stop"
""")
        self.root = root
        env = mock.patch.dict(os.environ, {"LPCP_HOME": str(root)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_snapshot(self, ps: str, stats: str, answering: set, failures=None):
        def docker(args, timeout=15):
            return ps if args[0] == "ps" else stats
        with mock.patch.object(mon, "docker", docker), \
                mock.patch.object(lpcp, "listening", lambda port, host="127.0.0.1": (host, port) in answering):
            return mon.Monitor(failures).snapshot()

    def test_states_and_usage(self):
        r = self.root
        ps = (f"aaaaaaaaaaaa\t{r / 'web'}\t127.0.0.2:80->80/tcp, 127.0.0.2:5432->5432/tcp\n"
              f"bbbbbbbbbbbb\t{r / 'web'}\t\n"
              f"cccccccccccc\t{r / 'lan'}\t0.0.0.0:443->443/tcp, [::]:443->443/tcp\n"
              f"dddddddddddd\t{r / 'idle' / 'tests'}\t127.0.0.1:5433->5432/tcp\n"
              f"eeeeeeeeeeee\t/elsewhere\t0.0.0.0:80->80/tcp\n")
        stats = ("aaaaaaaaaaaa\t10.25%\t1GiB / 62GiB\nbbbbbbbbbbbb\t2.00%\t512MiB / 62GiB\n"
                 "cccccccccccc\t0.50%\t100MB / 62GB\ndddddddddddd\t1.00%\t50MB / 62GB\n")
        snap = self.run_snapshot(ps, stats, answering={("127.0.0.2", 80)})
        rows = {row.name: row for row in snap.rows}
        self.assertIsNone(snap.error)
        self.assertTrue(snap.stats)
        web, lan, idle = rows["web"], rows["lan"], rows["idle"]
        self.assertEqual((web.state, web.action, web.containers), ("green", "down", 2))
        self.assertAlmostEqual(web.cpu, 12.25)
        self.assertAlmostEqual(web.mem_gb, (1024 ** 3 + 512 * 1024 ** 2) / 1e9)
        # Published on 0.0.0.0 but nothing answers on its address: red, and a click stops it.
        self.assertEqual((lan.state, lan.action), ("red", "down"))
        # Only a test container from a subfolder runs: off (with usage), and a click starts it.
        self.assertEqual((idle.state, idle.action, idle.containers), ("off", "up", 1))
        self.assertIn("1 other container", idle.why)
        self.assertAlmostEqual(idle.mem_gb, 0.05)

    def test_nothing_running(self):
        snap = self.run_snapshot("", "", answering=set())
        self.assertEqual([(r.state, r.action, r.cpu, r.mem_gb) for r in snap.rows], [("off", "up", None, None)] * 3)

    def test_failure_shows_red_until_running(self):
        failures = {"idle": "start failed: port 80 is held", "web": "start failed: old"}
        r = self.root
        snap = self.run_snapshot(f"aaaaaaaaaaaa\t{r / 'web'}\t127.0.0.2:80->80/tcp\n", "",
                                 answering={("127.0.0.2", 80)}, failures=failures)
        rows = {row.name: row for row in snap.rows}
        self.assertEqual((rows["idle"].state, rows["idle"].why, rows["idle"].action),
                         ("red", "start failed: port 80 is held", "up"))
        self.assertEqual(rows["web"].state, "green")
        self.assertNotIn("web", failures)          # cleared once it runs

    def test_registry_error_is_reported(self):
        (self.root / "projects.toml").write_text("[settings]\nport_range = [1, 2]\n")
        snap = self.run_snapshot("", "", answering=set())
        self.assertEqual(snap.rows, [])
        self.assertIn("projects.toml", snap.error)

    def test_launchers(self):
        r = self.root
        (r / "web" / "dev").write_text("#!/usr/bin/env bash\n[[ \"$1\" == config.launchers ]] || exit 2\n"
                                       "echo x >> asked\n"
                                       "echo '[{\"app\":\"site\",\"title\":\"Open the site\"}]'\n")
        (r / "web" / "dev").chmod(0o755)
        (r / "lan" / "dev").write_text("#!/usr/bin/env bash\necho broken\n")
        (r / "lan" / "dev").chmod(0o755)
        monitor = mon.Monitor()
        for _ in range(2):
            with mock.patch.object(mon, "docker", lambda args, timeout=15: ""), \
                    mock.patch.object(lpcp, "listening", lambda port, host="127.0.0.1": False):
                rows = {row.name: row for row in monitor.snapshot().rows}
        self.assertEqual(rows["web"].launchers, [lpcp.Launcher("site", "Open the site")])
        self.assertEqual((r / "web" / "asked").read_text(), "x\n")       # asked once, then cached
        # No ./dev: lpcp's own button. Invalid output: the same, with the reason kept for the tooltip.
        self.assertTrue(rows["idle"].launchers[0].builtin)
        self.assertIsNone(rows["idle"].launcher_error)
        self.assertTrue(rows["lan"].launchers[0].builtin)
        self.assertIn("JSON", rows["lan"].launcher_error)

    def test_log_viewer_icon(self):
        """A project that lists log sources (./dev config.logs) gets lpcp's own logs icon after its launchers."""
        r = self.root
        (r / "web" / "dev").write_text(
            "#!/usr/bin/env bash\ncase \"$1\" in\n"
            "  config.launchers) echo '[{\"app\":\"site\",\"title\":\"Open the site\"}]' ;;\n"
            "  config.logs) echo '[{\"id\":\"app\",\"title\":\"App\",\"cmd\":\"docker compose logs -f\"},"
            "{\"id\":\"err\",\"title\":\"Errors\",\"file\":\"data/error.log\"}]' ;;\n"
            "  *) exit 2 ;;\nesac\n")
        (r / "web" / "dev").chmod(0o755)
        (r / "lan" / "dev").write_text("#!/usr/bin/env bash\n[[ \"$1\" == config.logs ]] && echo not json\nexit 0\n")
        (r / "lan" / "dev").chmod(0o755)
        with mock.patch.object(mon, "docker", lambda args, timeout=15: ""), \
                mock.patch.object(lpcp, "listening", lambda port, host="127.0.0.1": False):
            rows = {row.name: row for row in mon.Monitor().snapshot().rows}
        site, viewer = rows["web"].launchers
        self.assertEqual(site, lpcp.Launcher("site", "Open the site"))
        self.assertEqual((viewer.viewer, viewer.kind, viewer.title), (True, "logs", "View logs (app, err)"))
        self.assertFalse(site.viewer)
        self.assertEqual([lch.viewer for lch in rows["idle"].launchers], [False])      # no ./dev: no logs icon
        # Invalid log sources: no icon, and the reason is kept for the tooltip
        self.assertFalse(any(lch.viewer for lch in rows["lan"].launchers))
        self.assertIn("JSON", rows["lan"].launcher_error)

    def test_missing_folder_or_dev(self):
        """A project whose folder or ./dev is gone is marked missing, with no launchers; one with its own
        commands needs no ./dev."""
        r = self.root
        (r / "web" / "dev").write_text("#!/usr/bin/env bash\nexit 2\n")
        (r / "web" / "dev").chmod(0o755)
        (r / "lan").rmdir()
        with mock.patch.object(mon, "docker", lambda args, timeout=15: ""), \
                mock.patch.object(lpcp, "listening", lambda port, host="127.0.0.1": False):
            rows = {row.name: row for row in mon.Monitor().snapshot().rows}
        self.assertIsNone(rows["web"].missing)
        self.assertIsNone(rows["idle"].missing)           # no ./dev, but it doesn't use one
        self.assertIn("no longer exists", rows["lan"].missing)
        self.assertEqual(rows["lan"].launchers, [])
        (r / "web" / "dev").unlink()
        with mock.patch.object(mon, "docker", lambda args, timeout=15: ""), \
                mock.patch.object(lpcp, "listening", lambda port, host="127.0.0.1": False):
            rows = {row.name: row for row in mon.Monitor().snapshot().rows}
        self.assertIn("has no ./dev", rows["web"].missing)

    def test_unregister(self):
        lpcp.save_addresses({"web": "127.0.0.2", "idle": "127.0.0.3"})
        lpcp.unregister("web")
        self.assertNotIn("web", lpcp.load_registry().projects)
        self.assertEqual(lpcp.load_addresses(), {"idle": "127.0.0.3"})
        with self.assertRaises(lpcp.LpcpError):
            lpcp.unregister("web")

    def test_open_logs_runs_logview_detached(self):
        with mock.patch.object(mon.subprocess, "Popen") as popen:
            self.assertEqual(mon.open_logs("blog"), (True, "blog: opened the log viewer"))
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[1:], [str(mon.REPO / "dev"), "logview", "blog"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])      # outlives the panel
        with mock.patch.object(mon.subprocess, "Popen", side_effect=OSError("no python")):
            ok, message = mon.open_logs("blog")
        self.assertFalse(ok)
        self.assertIn("no python", message)

    def test_launch_message(self):
        def run(cmd, stdout, stderr, **kw):
            if cmd[-1] == "bad":
                stderr.write("error: st has no app 'bad'; choose from: site\n")
                return SimpleNamespace(returncode=1)
            stdout.write("https://dev.example.test/\n")
            return SimpleNamespace(returncode=0)
        with mock.patch.object(mon.subprocess, "run", run):
            self.assertEqual(mon.launch("st", "site"), (True, "st: opened https://dev.example.test/"))
            self.assertEqual(mon.launch("st", "bad"),
                             (False, "st: launch failed: st has no app 'bad'; choose from: site"))

    def test_docker_unreachable(self):
        def docker(args, timeout=15):
            raise lpcp.LpcpError("Cannot connect to the Docker daemon")
        with mock.patch.object(mon, "docker", docker):
            snap = mon.Monitor().snapshot()
        self.assertIn("Docker is not reachable", snap.error)
        self.assertEqual({r.state for r in snap.rows}, {"off"})


class Panic(unittest.TestCase):
    """Ctrl+Alt+click on the tray icon kills the registered project using the most CPU."""

    def row(self, name, cpu, ids):
        return mon.Row(name, "green" if ids else "off", "", "down", None, "", cpu=cpu, ids=ids)

    def test_target(self):
        rows = [self.row("a", 30.0, ["a1"]), self.row("b", 180.5, ["b1", "b2"]), self.row("c", None, [])]
        self.assertEqual(mon.panic_target(rows).name, "b")
        self.assertIsNone(mon.panic_target([self.row("a", 4.9, ["a1"])]))   # nothing busy: kill nothing
        self.assertIsNone(mon.panic_target([self.row("c", None, [])]))

    def run_panic(self, rows):
        killed = []

        def docker(args, timeout=15):
            killed.append(args)
            return ""
        monitor = mock.Mock()
        monitor.snapshot.return_value = mon.Snapshot(rows=rows, stats=True)
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"LPCP_HOME": home}), \
                mock.patch.object(mon, "docker", docker):
            message = mon.panic(monitor)
            logs = {f.stem: f.read_text() for f in Path(home, ".state/logs").glob("*.log")}
        monitor.snapshot.assert_called_once_with(stats=True)      # fresh CPU figures, not the last refresh's
        return message, killed, logs

    def test_kills_the_busiest(self):
        message, killed, logs = self.run_panic([self.row("a", 30.0, ["a1"]), self.row("b", 180.5, ["b1", "b2"])])
        self.assertEqual(killed, [["kill", "b1", "b2"]])
        self.assertIn("killed b (180% CPU, 2 containers; all: a 30.0%, b 180.5%)", message)
        self.assertIn("./dev up b", message)
        self.assertEqual(sorted(logs), ["b", "panic"])            # the panic log and the killed project's log
        self.assertIn(message, logs["panic"])
        self.assertIn(message, logs["b"])

    def test_nothing_busy(self):
        message, killed, logs = self.run_panic([self.row("a", 1.2, ["a1"])])
        self.assertEqual(killed, [])
        self.assertIn("nothing killed", message)
        self.assertIn("(a 1.2%)", message)
        self.assertEqual(sorted(logs), ["panic"])                 # logged even when nothing was killed
        self.assertIn(message, logs["panic"])


class DownNamed(unittest.TestCase):
    def test_named_site_is_stopped_even_when_nothing_answers(self):
        reg = lpcp.parse_registry('[projects.a]\ndir = "/tmp"\nbind = "127.0.0.2"\n'
                                  '[projects.b]\ndir = "/tmp"\nbind = "127.0.0.3"\n')
        ran = []
        with mock.patch.object(lpcp, "listening", lambda *a, **k: False), \
                mock.patch.object(lpcp, "run_project", lambda p, *a: ran.append(p.name) or 0), \
                mock.patch.object(lpcp, "sync_proxy", lambda *a, **k: "stopped"), \
                mock.patch.object(lpcp, "load_addresses", dict):
            self.assertEqual(lpcp.cmd_down(reg, SimpleNamespace(sites=["a"])), 0)
            self.assertEqual(ran, ["a"])
            lpcp.cmd_down(reg, SimpleNamespace(sites=[]))     # all: only running ones
            self.assertEqual(ran, ["a"])

    def test_named_site_without_an_address(self):
        """An auto project never started by lpcp (started by hand) has no address; stopping it must still work."""
        with tempfile.TemporaryDirectory() as home:
            reg = lpcp.parse_registry(f'[projects.solo]\ndir = "{home}"\ndown = "true"\n')
            with mock.patch.dict(os.environ, {"LPCP_HOME": home}), \
                    mock.patch.object(lpcp, "sync_proxy", lambda *a, **k: "stopped"):
                self.assertEqual(lpcp.cmd_down(reg, SimpleNamespace(sites=["solo"])), 0)


class Worker(unittest.TestCase):
    def test_survives_an_exception(self):
        import threading
        done = threading.Event()
        actions = mon.Actions(on_change=done.set)
        calls = []

        def run(name, verb):
            calls.append(name)
            if name == "bad":
                raise OSError("disk full")
            return True, "started"
        actions.run = run
        actions.request("bad", "up")
        self.assertTrue(done.wait(5))
        self.assertEqual(actions.failures, {"bad": "start failed: disk full"})
        done.clear()
        actions.request("good", "up")
        self.assertTrue(done.wait(5))
        self.assertEqual((calls, actions.busy), (["bad", "good"], {}))


class Placement(unittest.TestCase):
    """Where a launch puts the window: by the panel launcher the pointer is on."""

    SIZE = (452, 120)
    PRIMARY = (0, 0, 1920, 1200)          # a 34 px top panel: work area known
    PRIMARY_WA = (0, 34, 1920, 1166)
    SECOND = (1920, 0, 1920, 1080)        # second monitor: GTK reports no work area (= geometry)

    def place(self, pointer, geometry=PRIMARY, workarea=PRIMARY_WA):
        import lpcp_ui
        return lpcp_ui.place(pointer, geometry, workarea, self.SIZE)

    def test_top_panel(self):
        self.assertEqual(self.place((700, 17)), ("NORTH_WEST", 700 - 226, 34))   # centred under the icon
        self.assertEqual(self.place((40, 17)), ("NORTH_WEST", 0, 34))            # kept on screen
        self.assertEqual(self.place((1910, 17)), ("NORTH_WEST", 1920 - 452, 34))

    def test_other_edges(self):
        geometry = (0, 0, 1920, 1200)
        self.assertEqual(self.place((700, 1190), geometry, (0, 0, 1920, 1176)), ("SOUTH_WEST", 474, 1176))
        self.assertEqual(self.place((10, 500), geometry, (24, 0, 1896, 1200)), ("NORTH_WEST", 24, 440))
        self.assertEqual(self.place((1910, 500), geometry, (0, 0, 1896, 1200)), ("NORTH_EAST", 1896, 440))

    def test_launched_from_a_menu_or_terminal(self):
        self.assertIsNone(self.place((700, 400)))
        self.assertIsNone(self.place((2500, 400), self.SECOND, self.SECOND))

    def test_monitor_without_a_work_area(self):
        # pointer mid-panel at y=17: a panel 35 px thick is assumed
        self.assertEqual(self.place((2500, 17), self.SECOND, self.SECOND), ("NORTH_WEST", 2500 - 226, 35))
        self.assertEqual(self.place((3830, 17), self.SECOND, self.SECOND), ("NORTH_WEST", 3840 - 452, 35))


class TrayAnchor(unittest.TestCase):
    """A tray click reports the panel's inner edge at the icon and the panel's side (as Mint's applet does)."""

    MONITOR = (1920, 0, 1920, 1080)
    SIZE = (452, 120)

    def anchor(self, point, side):
        import lpcp_ui
        return lpcp_ui.anchor(point, side, self.MONITOR, self.SIZE)

    def test_sides(self):
        self.assertEqual(self.anchor((2500, 34), "top"), ("NORTH_WEST", 2500, 34))          # drops from the icon
        self.assertEqual(self.anchor((3800, 34), "top"), ("NORTH_WEST", 3840 - 452, 34))    # kept on the monitor
        self.assertEqual(self.anchor((2500, 1046), "bottom"), ("SOUTH_WEST", 2500, 1046))
        self.assertEqual(self.anchor((1954, 500), "left"), ("NORTH_WEST", 1954, 500))
        self.assertEqual(self.anchor((3806, 1050), "right"), ("NORTH_EAST", 3806, 1080 - 120))

    def test_panel_positions(self):
        import lpcp_ui
        self.assertEqual([lpcp_ui.SIDES[n] for n in range(4)], ["left", "right", "top", "bottom"])


@unittest.skipUnless(shutil.which("git"), "needs git")
class GitChanges(unittest.TestCase):
    def test_parse(self):
        out = "\0".join(["M  staged.txt", " M edited.txt", "MM both.txt", "?? new.txt",
                         "R  renamed.txt", "old-name.txt", "A  added.txt", ""])
        c = mon.parse_git_status(out)
        self.assertEqual((c.files, c.staged, c.unstaged, c.untracked), (6, 4, 2, 1))
        self.assertEqual(c.describe(), "6 files with changes not committed: 4 staged, 2 not staged, 1 new (untracked)")
        self.assertEqual(mon.parse_git_status("").files, 0)
        self.assertEqual(mon.parse_git_status(" M a\0").describe(), "1 file with changes not committed: 1 not staged")

    def test_a_real_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "site").mkdir(parents=True)
            env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test"}
            git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, env=env)
            git("init", "-q")
            (repo / "site" / "a.txt").write_text("a")
            (repo / "other.txt").write_text("o")
            git("add", ".")
            git("commit", "-q", "-m", "x")
            self.assertEqual(mon.git_changes(repo).files, 0)
            (repo / "site" / "a.txt").write_text("changed")
            (repo / "site" / "b.txt").write_text("new")
            (repo / "other.txt").write_text("changed")              # outside the project's folder
            c = mon.git_changes(repo / "site")                      # a project in a subfolder of a repository
            self.assertEqual((c.files, c.unstaged, c.untracked), (2, 1, 1))
            git("add", "site/a.txt")
            self.assertEqual(mon.git_changes(repo / "site").staged, 1)
            self.assertFalse((repo / ".git" / "index.lock").exists())
            self.assertIsNone(mon.git_changes(Path(tmp)))           # not a repository
            self.assertIsNone(mon.git_changes(Path(tmp) / "gone"))

    def test_asked_at_most_every_few_seconds(self):
        monitor = mon.Monitor()
        project = lpcp.Project("shop", Path("/srv/shop"), "shop.localhost")
        with mock.patch.object(mon, "git_changes", return_value=mon.Changes(1, 0, 1, 0)) as ask, \
                mock.patch.object(mon.time, "monotonic", side_effect=[100.0, 105.0, 100.0 + mon.GIT_EVERY + 1]):
            for _ in range(3):
                monitor.changes(project)
        self.assertEqual(ask.call_count, 2)


class Gauge(unittest.TestCase):
    def test_arc_runs_from_7_to_5_oclock(self):
        import math
        import lpcp_ui

        def clock(angle):       # cairo's angle (0 = 3 o'clock, clockwise) as the hour a clock hand points at
            return round((math.degrees(angle) + 90) / 30) % 12 or 12

        self.assertIsNone(lpcp_ui.gauge_arc(None))
        self.assertIsNone(lpcp_ui.gauge_arc(0))
        start, end = lpcp_ui.gauge_arc(1.0)
        self.assertEqual((clock(start), clock(end)), (7, 5))
        self.assertAlmostEqual(end - start, math.radians(300))              # clockwise over the top
        self.assertEqual(clock(lpcp_ui.gauge_arc(0.5)[1]), 12)              # half is straight up
        self.assertEqual(lpcp_ui.gauge_arc(2.5), lpcp_ui.gauge_arc(1.0))   # never past 5 o'clock

    def test_figures(self):
        import lpcp_ui
        self.assertEqual(lpcp_ui.gauge_figures(112.3, 1.44), ("112", "1.4"))      # no units
        self.assertEqual(lpcp_ui.gauge_figures(0.4, 0.04), ("0", "0.0"))
        self.assertEqual(lpcp_ui.gauge_figures(1234.6, 23.96), ("1235", "24.0"))
        self.assertEqual(lpcp_ui.gauge_figures(5.0, 99.96), ("5", "100"))         # whole GB from 100: 4 digits at most
        self.assertEqual(lpcp_ui.gauge_figures(None, None), ("", ""))

    def test_project_shares(self):
        import lpcp_ui
        shares = lpcp_ui.project_shares({"a": 150.0, "b": 50.0, "c": 0.0, "off": None})
        self.assertEqual(shares, {"a": 0.75, "b": 0.25, "c": 0.0, "off": None})   # of all running projects
        self.assertEqual(lpcp_ui.project_shares({"a": 0.0, "off": None}), {"a": 0.0, "off": None})   # all idle


class LauncherIcons(unittest.TestCase):
    """Each launcher class has its own round icon (drawn with cairo, so no display is needed)."""

    def render(self, kind, **kw):
        try:
            import cairo
        except ImportError:
            self.skipTest("pycairo is not installed")
        import lpcp_ui
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 20, 20)
        lpcp_ui.paint_launcher(cairo.Context(surface), kind, 20, **kw)
        return bytes(surface.get_data())

    def test_every_class_has_an_icon(self):
        import lpcp_ui
        self.assertEqual(set(lpcp_ui.GLYPHS), set(lpcp.LAUNCHER_CLASSES))
        self.assertEqual(set(lpcp_ui.LAUNCHER_COLORS), set(lpcp.LAUNCHER_CLASSES))

    def test_icons_are_round_and_different(self):
        images = {kind: self.render(kind) for kind in lpcp.LAUNCHER_CLASSES}
        self.assertEqual(len(set(images.values())), len(images))          # no two look alike
        for kind, data in images.items():
            pixels = [data[i:i + 4] for i in range(0, len(data), 4)]       # BGRA, 20x20
            self.assertEqual(pixels[0][3], 0, kind)                       # the corner is transparent: a circle
            self.assertEqual(pixels[10 * 20 + 10][3], 255, kind)          # the middle is solid
            self.assertTrue(any(p[:3] == b"\xff\xff\xff" for p in pixels), kind)   # the white glyph is there

    def test_states(self):
        normal = self.render("web")
        self.assertNotEqual(normal, self.render("web", hover=True))
        self.assertNotEqual(normal, self.render("web", alpha=0.3))
        self.assertEqual(self.render("nonsense"), self.render("tool"))    # unknown class: a tool


class Launcher(unittest.TestCase):
    def test_install_with_and_without_tray(self):
        import lpcp_ui
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_DATA_HOME": f"{tmp}/data", "XDG_CONFIG_HOME": f"{tmp}/config",
                                             "LPCP_HOME": ""}):
            menu, autostart = Path(tmp, "data/applications/lpcp.desktop"), Path(tmp, "config/autostart/lpcp.desktop")
            lpcp_ui.install_launcher(tray=True)
            self.assertIn(" ui --tray\n", menu.read_text())
            self.assertEqual(autostart.read_text(), menu.read_text())
            lpcp_ui.install_launcher(tray=False)
            self.assertIn(" ui\n", menu.read_text())
            self.assertFalse(autostart.exists())        # back to a plain launcher: no icon at login

    def test_desktop_entry(self):
        import lpcp_ui  # imports without GTK: GTK loads only when the window opens
        with mock.patch.dict(os.environ, {"LPCP_HOME": ""}):
            entry = lpcp_ui.desktop_entry()
        self.assertIn(f'Exec="{lpcp_ui.REPO / "dev"}" ui\n', entry)
        self.assertIn(f"Icon={lpcp_ui.ICON}\n", entry)
        self.assertIn("StartupWMClass=lpcp\n", entry)
        self.assertTrue(lpcp_ui.ICON.is_file())


if __name__ == "__main__":
    unittest.main()
