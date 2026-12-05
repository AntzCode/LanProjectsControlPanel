# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 AntzCode
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import lpcp  # noqa: E402
import lpcp_system as system  # noqa: E402

STAT = "cpu  {} 0 {} {} {} 0 0 0 0 0\ncpu0 1 2 3 4 5 6 7 8 0 0\nintr 1\n"
MEMINFO = "MemTotal:       16000000 kB\nMemFree:         1000000 kB\nMemAvailable:    4000000 kB\n"


class Usage(unittest.TestCase):
    def test_cpu_times(self):
        # user 100, system 50, idle 800, iowait 50: busy 150 of 1000
        self.assertEqual(system.parse_cpu_times(STAT.format(100, 50, 800, 50)), (150, 1000))
        with self.assertRaises(ValueError):
            system.parse_cpu_times("intr 1\n")

    def test_mem_percent(self):
        self.assertAlmostEqual(system.parse_mem_percent(MEMINFO), 75.0)
        self.assertAlmostEqual(system.parse_mem_percent("MemTotal: 1000 kB\nMemFree: 250 kB\n"), 75.0)
        with self.assertRaises(ValueError):
            system.parse_mem_percent("MemFree: 1 kB\n")

    def test_read_between_samples(self):
        with tempfile.TemporaryDirectory() as d:
            proc = Path(d)
            (proc / "meminfo").write_text(MEMINFO)
            (proc / "stat").write_text(STAT.format(100, 50, 800, 50))
            usage = system.Usage(proc)
            self.assertEqual(usage.read(), (None, 75.0))            # one sample: no CPU yet
            (proc / "stat").write_text(STAT.format(400, 100, 1100, 100))   # +350 busy of +700
            cpu, mem = usage.read()
            self.assertAlmostEqual(cpu, 50.0)
            self.assertEqual(usage.read()[0], None)                 # no time passed: no CPU figure

    def test_read_without_proc(self):
        self.assertEqual(system.Usage(Path("/nonexistent")).read(), (None, None))


class Caches(unittest.TestCase):
    def test_parse_df(self):
        out = "\n".join(json.dumps(r) for r in (
            {"Type": "Images", "Reclaimable": "26.63GB (65%)", "Size": "40.9GB"},
            {"Type": "Build Cache", "Reclaimable": "18.88GB", "Size": "73.68GB"}))
        self.assertEqual(system.parse_df(out), {"Images": 26.63e9, "Build Cache": 18.88e9})

    def test_dangling_size(self):
        df = json.dumps({"Images": [
            {"ID": "sha256:a", "Containers": "0", "UniqueSize": "1.5GB"},
            {"ID": "sha256:b", "Containers": "1", "UniqueSize": "2GB"},     # used by a container: kept
            {"ID": "sha256:c", "Containers": "0", "UniqueSize": "3GB"},     # tagged: not dangling
            {"ID": "sha256:d", "Containers": "0", "UniqueSize": "500MB"}]})
        self.assertEqual(system.parse_dangling_size(df, "sha256:a\nsha256:b\nsha256:d\n"), 2.0e9)
        self.assertEqual(system.parse_dangling_size(json.dumps({"Images": None}), "sha256:a\n"), 0.0)

    def test_format_size(self):
        self.assertEqual(system.format_size(18.88e9), "18.9 GB")
        self.assertEqual(system.format_size(0), "0.0 GB")
        self.assertEqual(system.format_size(None), "?")

    def test_disk_usage(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "f").write_bytes(b"x" * 5000)
            self.assertGreaterEqual(system.disk_usage(Path(d)), 5000)
            self.assertEqual(system.disk_usage(Path(d) / "missing"), 0.0)

    def test_measure_npm_and_pip(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "_cacache").mkdir()
            (Path(d) / "_cacache" / "f").write_bytes(b"x" * 3000)
            with mock.patch.object(system, "run", side_effect=lambda cmd, timeout=30: (
                    f"{d}\n" if cmd[0] in ("npm", "pip3") else f"{os.path.getsize(Path(d) / '_cacache' / 'f')}\t{d}\n")):
                self.assertEqual(system.measure(system.CACHES[2]), 3000.0)     # npm: du of <cache>/_cacache
                self.assertEqual(system.measure(system.CACHES[3]), 3000.0)     # pip: du of its cache dir

    def test_measure_no_dangling_images(self):
        with mock.patch.object(system, "run", return_value="\n") as run:
            self.assertEqual(system.measure(system.CACHES[1]), 0.0)
            run.assert_called_once()        # no `docker system df -v` when there's nothing to prune

    def test_clear_reports_freed(self):
        cache = system.CACHES[2]
        with mock.patch.object(system, "run") as run, mock.patch.object(system, "measure", return_value=1e9), \
                mock.patch.object(system.mon, "log_event") as log:
            self.assertEqual(system.clear(cache, 3.5e9), "npm cache clean: freed 2.5 GB")
            run.assert_called_once_with(["npm", "cache", "clean", "--force"], timeout=1800)
            log.assert_called_once()

    def test_clear_failure(self):
        with mock.patch.object(system, "run", side_effect=lpcp.LpcpError("permission denied")), \
                mock.patch.object(system.mon, "log_event"):
            self.assertEqual(system.clear(system.CACHES[0], 1e9), "docker build prune failed: permission denied")

    def test_measure_all_missing_tool(self):
        got = []
        with mock.patch.object(system, "CACHES", (system.Cache("x", "x", ("nope",), "no-such-tool-lpcp", ""),)):
            system.measure_all(lambda cache, size, error: got.append((cache.id, size, error)))
            for _ in range(100):
                if got:
                    break
                import time
                time.sleep(0.01)
        self.assertEqual(got, [("x", None, "no-such-tool-lpcp is not installed")])


if __name__ == "__main__":
    unittest.main()
