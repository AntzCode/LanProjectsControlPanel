# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 AntzCode
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import lpcp  # noqa: E402
import lpcp_stats as st  # noqa: E402
import lpcp_statsview as sv  # noqa: E402

# Two frames of `docker stats --format '{{.ID}}\t{{.CPUPerc}}\t{{.MemUsage}}'`, as docker streams them.
FRAMES = ("\x1b[2J\x1b[H"
          "a5c01260969e\t0.01%\t383.9MiB / 62.76GiB\x1b[K\n"
          "21c6694d565e\t--\t-- / --\x1b[K\n"
          "\x1b[J\x1b[H"
          "a5c01260969e\t7.13%\t383MiB / 62.76GiB\x1b[K\n"
          "21c6694d565e\t0.50%\t32.25MiB / 62.76GiB\x1b[K\n"
          "\x1b[K\n"
          "\x1b[J\x1b[H")


def container(**kw) -> st.ContainerInfo:
    base = dict(id="aaaaaaaaaaaa", name="shop-web-1", service="web", image="shop-web", technology="PHP 8.4",
                running=True, status="running", started=None, finished=None)
    return st.ContainerInfo(**{**base, **kw})


class Parsing(unittest.TestCase):
    def test_frames(self):
        done, current = [], {}
        for line in FRAMES.splitlines(keepends=True):
            current = st.parse_frames(line, current, done)
        self.assertEqual(len(done), 2)
        self.assertEqual(done[0], {"a5c01260969e": (0.01, 383.9 * 1024 ** 2)})     # "--" is skipped
        self.assertEqual(set(done[1]), {"a5c01260969e", "21c6694d565e"})
        self.assertAlmostEqual(done[1]["21c6694d565e"][0], 0.5)

    def test_time(self):
        t = st.parse_time("2026-12-05T01:28:34.143150449Z")
        self.assertEqual(t, datetime(2026, 12, 5, 1, 28, 34, 143150, tzinfo=timezone.utc))
        self.assertEqual(st.parse_time("2026-12-05T01:28:34Z").second, 34)
        self.assertEqual(st.parse_time("2026-12-05T13:28:34.5+12:00"),
                         datetime(2026, 12, 5, 1, 28, 34, 500000, tzinfo=timezone.utc))
        self.assertIsNone(st.parse_time("0001-01-01T00:00:00Z"))
        self.assertIsNone(st.parse_time(""))
        self.assertIsNone(st.parse_time("yesterday"))

    def test_technology(self):
        php_env = {"PHP_VERSION": "8.4.28", "APACHE_CONFDIR": "/etc/apache2"}
        self.assertEqual(st.technology("shop-web", php_env), "PHP 8.4.28 + Apache")       # built locally
        self.assertEqual(st.technology("phpmyadmin:5", {**php_env, "VERSION": "5.2.3"}), "phpMyAdmin 5.2.3")
        self.assertEqual(st.technology("mysql:5.6", {"MYSQL_VERSION": "5.6.51-1debian9"}), "MySQL 5.6.51")
        self.assertEqual(st.technology("mysql:8.4", {"MYSQL_VERSION": "8.4.13.1-1.el9"}), "MySQL 8.4.13")
        self.assertEqual(st.technology("postgres:18.4-alpine", {"PG_VERSION": "18.4"}), "PostgreSQL 18.4")
        self.assertEqual(st.technology("dxflrs/garage:v2.4.1", {}), "Garage 2.4.1")       # the tag, no env
        self.assertEqual(st.technology("axllent/mailpit:v1.31.4", {}), "Mailpit 1.31.4")
        self.assertEqual(st.technology("registry.example.com:5000/team/caddy:latest", {"CADDY_VERSION": "v2.11.7"}),
                         "Caddy 2.11.7")
        self.assertEqual(st.technology("node", {"NODE_VERSION": "24.22.1"}), "Node.js 24.22.1")
        self.assertEqual(st.technology("acme/thing:1.0", {"PATH": "/bin"}), "acme/thing:1.0")   # unknown: its name

    def test_inspect(self):
        data = [
            {"Id": "a" * 64, "Name": "/shop-web-1", "Config": {"Image": "shop-web", "Env": ["PHP_VERSION=8.4.1"],
                                                               "Labels": {"com.docker.compose.service": "web"}},
             "State": {"Running": True, "Status": "running", "StartedAt": "2026-12-05T01:00:00Z",
                       "FinishedAt": "0001-01-01T00:00:00Z"},
             "Mounts": [{"Type": "volume", "Name": "shop_db", "Destination": "/data"},
                        {"Type": "bind", "Source": "/", "Destination": "/host"},
                        {"Type": "bind", "Source": "/etc/hostname", "Destination": "/etc/hostname"}]},
            {"Id": "b" * 64, "Name": "/shop-e2e-web-1", "Config": {"Image": "x", "Labels": {
                "com.docker.compose.service": "web"}}, "State": {"Running": False, "Status": "exited",
                                                                 "ExitCode": 1}},
        ]
        found = st.parse_inspect(data)
        self.assertEqual([c.service for c in found], ["shop-e2e-web-1", "shop-web-1"])   # repeated: full names
        web = found[1]
        self.assertEqual((web.id, web.technology, web.running), ("a" * 12, "PHP 8.4.1", True))
        self.assertEqual([(m.kind, m.name) for m in web.mounts], [("volume", "shop_db"), ("folder", "/")])
        self.assertEqual(found[0].exit_code, 1)

    def test_df_volumes(self):
        out = '[{"Name":"shop_db","Size":"218.3MB"},{"Name":"x","Size":"N/A"},{"Name":"y","Size":"0B"}]\n'
        self.assertEqual(st.parse_df_volumes(out), {"shop_db": 218.3e6, "y": 0.0})
        self.assertEqual(st.parse_df_volumes("not json"), {})


class Figures(unittest.TestCase):
    def test_volumes_group_mounts(self):
        a = container(service="web", mounts=[st.Mount("folder", "/p", "/var/www/html"),
                                             st.Mount("volume", "v", "/cache")])
        b = container(id="b" * 12, service="worker", mounts=[st.Mount("folder", "/p", "/app")])
        vols = st.volumes([a, b])
        self.assertEqual([(v.kind, v.name) for v in vols], [("volume", "v"), ("folder", "/p")])
        self.assertEqual(vols[1].used_by, ["web:/var/www/html", "worker:/app"])

    def test_durations(self):
        self.assertEqual([st.duration(s) for s in (5, 65, 3 * 3600 + 720, 2 * 86400 + 4 * 3600)],
                         ["5s", "1m 5s", "3h 12m", "2d 4h"])
        now = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
        up = container(started=now - timedelta(minutes=5))
        self.assertEqual(st.container_uptime(up, now), "up 5m 0s")
        down = container(running=False, status="exited", exit_code=137, finished=now - timedelta(seconds=30))
        self.assertEqual(st.container_uptime(down, now), "exited (137) 30s ago")
        self.assertEqual(st.container_uptime(container(running=False, status="created"), now), "created")
        older = container(id="c" * 12, started=now - timedelta(hours=2))
        self.assertEqual(st.stack_started([up, down, older]), now - timedelta(hours=2))
        self.assertIsNone(st.stack_started([down]))

    def test_axis_and_sizes(self):
        self.assertEqual([st.nice_ceiling(v, 10) for v in (0, 3, 12, 106.6, 250, 999)], [10, 10, 20, 200, 500, 1000])
        self.assertEqual(st.nice_ceiling(0.564, 0.1), 1)
        self.assertEqual(st.nice_ceiling(0.05, 0.1), 0.1)
        self.assertEqual([st.format_size(v) for v in (None, 12, 10600, 218.3e6, 5.8e9)],
                         ["-", "12 B", "10.6 kB", "218.3 MB", "5.8 GB"])

    def test_chart_points_break_at_gaps(self):
        now = 100.0
        history = [st.Sample(now - 5, 1.0, 0.1), st.Sample(now - 4, None, None), st.Sample(now - 3, 3.0, 0.3),
                   st.Sample(now - 2, 4.0, 0.4), st.Sample(now - st.HISTORY - 10, 9.0, 0.9)]     # too old
        runs = sv.chart_points(history, "cpu", now, 300)
        self.assertEqual([[v for _, v in run] for run in runs], [[1.0], [3.0, 4.0]])
        self.assertAlmostEqual(runs[1][1][0], 300 * (1 - 2 / st.HISTORY))
        self.assertEqual([sv.ago_text(s) for s in (45, 120, 130)], ["45s", "2m", "2m 10s"])


class VolumeBar(unittest.TestCase):
    def vol(self, name, size, kind="volume"):
        return st.Volume(kind, name, [f"web:/{name}"], size)

    def test_distribution_keeps_list_order_and_colours(self):
        vols = [self.vol("a", 100.0), self.vol("b", None), self.vol("c", 0.0), self.vol("d", 300.0)]
        parts, total = st.distribution(vols)
        self.assertEqual(total, 400.0)
        self.assertEqual([(p.title, p.slot, p.share) for p in parts], [("a", 0, 0.25), ("d", 1, 0.75)])
        vols[3].size = 10.0             # sizes change: colours stay with the volume, not its rank
        self.assertEqual([(p.title, p.slot) for p in st.distribution(vols)[0]], [("a", 0), ("d", 1)])
        self.assertEqual(st.distribution([self.vol("x", None)]), ([], 0.0))

    def test_distribution_folds_the_smallest_into_other(self):
        vols = [self.vol(f"v{n}", float(n + 1)) for n in range(10)]     # sizes 1..10
        parts, total = st.distribution(vols, max_parts=8)
        self.assertEqual(len(parts), 8)
        self.assertEqual([p.title for p in parts[:7]], [f"v{n}" for n in range(3, 10)])  # the 7 largest, in order
        other = parts[-1]
        self.assertEqual((other.key, other.slot, other.title, other.size), (None, None, "Other (3)", 6.0))
        self.assertAlmostEqual(sum(p.share for p in parts), 1.0)

    def test_blocks(self):
        blocks = sv.bar_blocks([0.5, 0.0, 0.5], 102)
        self.assertEqual(blocks, [(0.0, 50.0), (52.0, 0.0), (52.0, 50.0)])      # a 2 px gap, nothing for zero
        self.assertEqual(sv.bar_blocks([0.0001, 0.9999], 100)[0][1], 1.0)       # tiny, but visible


class FakeStream:
    def __init__(self, frame):
        self.frame = frame

    def latest(self):
        return self.frame

    def stop(self):
        pass


class Collecting(unittest.TestCase):
    def test_sample_sums_running_containers(self):
        project = lpcp.Project("shop", Path("/nowhere"), "shop.localhost")
        stream = FakeStream({"aaaaaaaaaaaa": (50.0, 2e9), "bbbbbbbbbbbb": (25.0, 1e9), "other0000000": (99.0, 9e9)})
        with mock.patch.object(st, "project_containers", return_value=[
                container(), container(id="bbbbbbbbbbbb", service="db"),
                container(id="cccccccccccc", service="old", running=False)]), \
                mock.patch.object(st, "measure", return_value={}):
            collector = st.Collector(project, stream=stream)
            try:
                deadline = time.monotonic() + 5
                while not collector.view()["read"] and time.monotonic() < deadline:
                    time.sleep(0.05)
                sample = collector.sample()
            finally:
                collector.stop()
        self.assertEqual((sample.cpu, sample.mem), (75.0, 3.0))       # not the other project's container
        self.assertEqual(collector.view()["per_container"], {"aaaaaaaaaaaa": (50.0, 2.0),
                                                             "bbbbbbbbbbbb": (25.0, 1.0)})
        stream.frame = None                                           # no fresh frame: a gap, not zero
        self.assertIsNone(collector.sample().cpu)


if __name__ == "__main__":
    unittest.main()
