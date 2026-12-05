# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 AntzCode
"""The machine as a whole, for the panel's header: its name, overall CPU and memory use (from /proc), and the
caches it can clear (docker's build cache and dangling images, npm's cache, pip's cache) with their sizes. No GUI
code, so it can be tested without a display.
"""
from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

import lpcp
import lpcp_monitor as mon


def hostname() -> str:
    return socket.gethostname().split(".")[0]


# --------------------------------------------------------------------------- CPU and memory

def parse_cpu_times(stat: str) -> tuple[int, int]:
    """The 'cpu' line of /proc/stat -> (busy, total) jiffies, summed over every core. iowait counts as idle."""
    for line in stat.splitlines():
        if line.startswith("cpu "):
            values = [int(v) for v in line.split()[1:9]]     # user nice system idle iowait irq softirq steal
            idle = values[3] + values[4]
            return sum(values) - idle, sum(values)
    raise ValueError("no cpu line in /proc/stat")


def parse_mem_percent(meminfo: str) -> float:
    """/proc/meminfo -> percent of RAM in use (MemTotal - MemAvailable), as `free` counts it."""
    fields = {}
    for line in meminfo.splitlines():
        m = re.match(r"(\w+):\s+(\d+)", line)
        if m:
            fields[m.group(1)] = int(m.group(2))
    total = fields.get("MemTotal", 0)
    if not total:
        raise ValueError("no MemTotal in /proc/meminfo")
    return 100.0 * (total - fields.get("MemAvailable", fields.get("MemFree", 0))) / total


class Usage:
    """Overall CPU use between two calls (0-100% of the whole machine, every core counted), and memory use."""

    def __init__(self, proc: Path = Path("/proc")):
        self.proc = proc
        self.last: tuple[int, int] | None = None

    def read(self) -> tuple[float | None, float | None]:
        """-> (cpu %, mem %). CPU is None on the first call (it needs two samples) or when /proc can't be read."""
        cpu = mem = None
        try:
            busy, total = parse_cpu_times((self.proc / "stat").read_text())
            if self.last and total > self.last[1]:
                cpu = 100.0 * (busy - self.last[0]) / (total - self.last[1])
            self.last = (busy, total)
        except (OSError, ValueError):
            pass
        try:
            mem = parse_mem_percent((self.proc / "meminfo").read_text())
        except (OSError, ValueError):
            pass
        return cpu, mem


# --------------------------------------------------------------------------- caches

@dataclass(frozen=True)
class Cache:
    id: str
    title: str              # the menu label, before its size
    command: tuple[str, ...]
    tool: str               # the program it needs on PATH
    what: str               # what it deletes, for the "are you sure" prompt


CACHES = (
    # -a: all unused build cache, not just dangling: it's only cache, the next build makes it again.
    Cache("docker-build", "docker build prune", ("docker", "builder", "prune", "-a", "-f"), "docker",
          "All of docker's build cache that no running build uses. Builds after this start from scratch."),
    # Dangling (untagged, unused) images only: images that are tagged or used by a container are kept.
    Cache("docker-image", "docker image prune", ("docker", "image", "prune", "-f"), "docker",
          "Dangling images: untagged, and not used by any container."),
    Cache("npm", "npm cache clean", ("npm", "cache", "clean", "--force"), "npm",
          "npm's download cache. Installs download their packages again."),
    Cache("pip", "pip cache purge", ("pip3", "cache", "purge"), "pip3",
          "pip's download and wheel cache. Installs download and build their packages again."),
)


def format_size(size: float | None) -> str:
    return "?" if size is None else f"{size / 1e9:.1f} GB"


def run(cmd: list[str], timeout: float = 30) -> str:
    r = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        lines = (r.stderr or r.stdout).strip().splitlines()
        raise lpcp.LpcpError(lines[-1] if lines else f"{cmd[0]} failed")
    return r.stdout


def parse_df(output: str) -> dict[str, float]:
    """Lines of `docker system df --format '{{json .}}'` -> {type: reclaimable bytes}."""
    out = {}
    for line in output.splitlines():
        if line.strip():
            row = json.loads(line)
            out[row["Type"]] = mon.parse_bytes(row.get("Reclaimable", ""))
    return out


def parse_dangling_size(df_verbose: str, dangling: str) -> float:
    """What `docker image prune` frees: the unique size of the dangling images no container uses.
    df_verbose: `docker system df -v --format '{{json .}}'`; dangling: `docker images -f dangling=true
    --no-trunc -q` (one id per line)."""
    ids = {line.strip() for line in dangling.splitlines() if line.strip()}
    images = json.loads(df_verbose).get("Images") or []
    return sum(mon.parse_bytes(i.get("UniqueSize", "")) for i in images
               if i.get("ID") in ids and str(i.get("Containers", "0")) == "0")


def disk_usage(path: Path) -> float:
    """Bytes under path (0 when it doesn't exist)."""
    if not path.exists():
        return 0.0
    out = run(["du", "-sb", str(path)], timeout=120)
    return float(out.split()[0])


def measure(cache: Cache) -> float:
    """How much clearing the cache would free, in bytes. Raises LpcpError (or OSError, TimeoutExpired)."""
    if cache.id == "docker-build":
        return parse_df(run(["docker", "system", "df", "--format", "{{json .}}"])).get("Build Cache", 0.0)
    if cache.id == "docker-image":
        dangling = run(["docker", "images", "-f", "dangling=true", "--no-trunc", "-q"])
        if not dangling.strip():
            return 0.0
        return parse_dangling_size(run(["docker", "system", "df", "-v", "--format", "{{json .}}"], timeout=60),
                                   dangling)
    if cache.id == "npm":
        return disk_usage(Path(run(["npm", "config", "get", "cache"]).strip()) / "_cacache")
    if cache.id == "pip":
        return disk_usage(Path(run(["pip3", "cache", "dir"]).strip()))
    raise ValueError(cache.id)


def available(cache: Cache) -> bool:
    return shutil.which(cache.tool) is not None


def measure_all(on_size) -> None:
    """Measure every cache at once, each in its own thread; on_size(cache, bytes or None, error or None) is
    called from those threads as each one finishes."""
    def work(cache: Cache):
        if not available(cache):
            on_size(cache, None, f"{cache.tool} is not installed")
            return
        try:
            on_size(cache, measure(cache), None)
        except (lpcp.LpcpError, OSError, ValueError, subprocess.TimeoutExpired) as e:
            on_size(cache, None, str(e))
    for cache in CACHES:
        threading.Thread(target=work, args=(cache,), daemon=True).start()


def clear(cache: Cache, before: float | None) -> str:
    """Run the cache's command (logged to .state/logs/caches.log) -> what happened, for a notification."""
    try:
        run(list(cache.command), timeout=1800)
    except (lpcp.LpcpError, OSError, subprocess.TimeoutExpired) as e:
        message = f"{cache.title} failed: {e}"
    else:
        try:
            after = measure(cache)
            freed = f"freed {format_size(max(0.0, before - after))}" if before is not None else "done"
        except (lpcp.LpcpError, OSError, ValueError, subprocess.TimeoutExpired):
            freed = "done"
        message = f"{cache.title}: {freed}"
    mon.log_event(["caches"], f"{' '.join(cache.command)}: {message}")
    return message
