# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 AntzCode
"""A project's stack in detail, for the stats window (`./dev stats <site>`, or a click on a name in the panel):
its containers (technology, state, uptime, CPU and memory each), the volumes and folders they mount with their
size, the stack's uptime, and its CPU and memory over the last HISTORY seconds, sampled every second.

  StatsStream   one long-running `docker stats` (every running container, so restarted ones appear), parsed
                frame by frame; ended with the window (its own process group)
  Collector     background threads: the project's containers every few seconds (`docker ps -a` +
                `docker inspect`), the mounts' sizes now and then (`docker system df -v`, `du`), and a sample of
                the stream every second; the window only reads what they collected

No GUI code; standard library only. A container belongs to the project the way the panel counts it
(lpcp_monitor.belongs). CPU is in percent of one core and memory in GB (10^9 bytes), as in the panel's rows.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import lpcp
import lpcp_monitor as mon

HISTORY = 300           # seconds of CPU and memory kept for the charts
SAMPLE = 1.0            # seconds between samples
CONTAINERS_EVERY = 3.0  # seconds between reads of the project's containers
SIZES_EVERY = 60.0      # seconds between measurements of the mounts' sizes
STALE = 3.0             # seconds: a stats frame older than this no longer counts
DU_TIMEOUT = 30         # seconds for measuring one bind-mounted folder
ESC = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
MEASURED = re.compile(r"^\s*\d")     # a figure docker has measured ("--" and "N/A" are not)
STREAM_FORMAT = "{{.ID}}\t{{.CPUPerc}}\t{{.MemUsage}}"


# --------------------------------------------------------------------------- docker stats, streamed

def parse_frames(chunk: str, current: dict, done: list) -> dict:
    """Feed lines of the streamed `docker stats` output. Each frame starts with the cursor going home (ESC[H)
    and lists every running container; a finished frame is appended to `done` as {id: (cpu %, bytes)}.
    -> the frame being read."""
    for raw in chunk.splitlines():
        if "\x1b[H" in raw:
            if current:
                done.append(current)
            current = {}
        line = ESC.sub("", raw).strip()
        parts = line.split("\t")
        if len(parts) != 3 or not parts[0] or not (MEASURED.match(parts[1]) and MEASURED.match(parts[2])):
            continue        # "--" before the first measurement: unknown, not zero
        try:
            current[parts[0][:12]] = (mon.parse_cpu(parts[1]), mon.parse_bytes(parts[2].split("/")[0]))
        except (ValueError, IndexError):
            continue        # "--" before the first measurement
    return current


class StatsStream:
    """`docker stats` running in the background; latest() is the last complete frame, if it's fresh."""

    def __init__(self, argv: list[str] | None = None):
        self.argv = argv or ["docker", "stats", "--format", STREAM_FORMAT]
        self._lock = threading.Lock()
        self._frame: dict[str, tuple[float, float]] = {}
        self._at = 0.0
        self._proc: subprocess.Popen | None = None
        self._stopped = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while not self._stopped.is_set():
            try:
                self._proc = subprocess.Popen(self.argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                              stdin=subprocess.DEVNULL, text=True, start_new_session=True)
            except OSError:
                self._stopped.wait(5)
                continue
            current: dict = {}
            for line in self._proc.stdout:
                done: list = []
                current = parse_frames(line, current, done)
                if done:
                    with self._lock:
                        self._frame, self._at = done[-1], time.monotonic()
                if self._stopped.is_set():
                    break
            self._kill()
            self._stopped.wait(2)           # docker restarted, or not reachable: try again

    def latest(self) -> dict[str, tuple[float, float]] | None:
        with self._lock:
            return dict(self._frame) if self._at and time.monotonic() - self._at < STALE else None

    def _kill(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass

    def stop(self) -> None:
        self._stopped.set()
        self._kill()


# --------------------------------------------------------------------------- containers

@dataclass
class Mount:
    kind: str           # "volume" or "folder"
    name: str           # the volume's name, or the folder's path on this machine
    destination: str    # where the container sees it


@dataclass
class ContainerInfo:
    id: str
    name: str
    service: str        # compose's service name (or the container's name)
    image: str
    technology: str
    running: bool
    status: str         # docker's state: running, exited, restarting, ...
    started: datetime | None
    finished: datetime | None
    exit_code: int = 0
    mounts: list[Mount] = field(default_factory=list)


def parse_time(text: str | None) -> datetime | None:
    """docker's timestamps ('2026-12-05T01:28:34.143150449Z'), to the microsecond; its zero time is None."""
    if not text or text.startswith("0001-"):
        return None
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$", text)
    if not m:
        return None
    frac = (m.group(2) or ".0")[:7].ljust(7, "0")
    zone = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        return datetime.fromisoformat(m.group(1) + frac + zone)
    except ValueError:
        return None


# Known images by repository (the last part of the name, without registry or tag) -> (name, its version's env).
# Matched before the env, since images built on another one carry its env (phpMyAdmin carries PHP's).
TECHNOLOGIES = {
    "mysql": ("MySQL", "MYSQL_VERSION"), "mariadb": ("MariaDB", "MARIADB_VERSION"),
    "postgres": ("PostgreSQL", "PG_VERSION"), "phpmyadmin": ("phpMyAdmin", "VERSION"),
    "adminer": ("Adminer", "ADMINER_VERSION"), "redis": ("Redis", "REDIS_VERSION"),
    "valkey": ("Valkey", "VALKEY_VERSION"), "memcached": ("Memcached", "MEMCACHED_VERSION"),
    "mongo": ("MongoDB", "MONGO_VERSION"), "mailpit": ("Mailpit", None), "mailhog": ("MailHog", None),
    "caddy": ("Caddy", "CADDY_VERSION"), "nginx": ("nginx", "NGINX_VERSION"), "httpd": ("Apache", "HTTPD_VERSION"),
    "traefik": ("Traefik", None), "garage": ("Garage", None), "minio": ("MinIO", None),
    "rabbitmq": ("RabbitMQ", "RABBITMQ_VERSION"), "elasticsearch": ("Elasticsearch", None),
    "php": ("PHP", "PHP_VERSION"), "node": ("Node.js", "NODE_VERSION"), "python": ("Python", "PYTHON_VERSION"),
    "golang": ("Go", "GOLANG_VERSION"), "ruby": ("Ruby", "RUBY_VERSION"),
}
# For images built locally (no known repository): the base image's env says what it is.
ENV_TECHNOLOGIES = (("PHP_VERSION", "PHP"), ("NODE_VERSION", "Node.js"), ("PYTHON_VERSION", "Python"),
                    ("GOLANG_VERSION", "Go"), ("RUBY_VERSION", "Ruby"), ("JAVA_VERSION", "Java"),
                    ("CADDY_VERSION", "Caddy"), ("NGINX_VERSION", "nginx"), ("HTTPD_VERSION", "Apache"),
                    ("MYSQL_VERSION", "MySQL"), ("MARIADB_VERSION", "MariaDB"), ("PG_VERSION", "PostgreSQL"),
                    ("REDIS_VERSION", "Redis"), ("VALKEY_VERSION", "Valkey"))


def short_version(value: str) -> str:
    """'5.6.51-1debian9' -> '5.6.51', 'v2.11.7' -> '2.11.7', '1:10.11.6+maria~ubu2204' -> '10.11.6'."""
    m = re.search(r"\d+(\.\d+){0,2}", value.split(":", 1)[-1])
    return m.group(0) if m else value


def technology(image: str, env: dict[str, str]) -> str:
    """What a container runs, from its image's repository and its env: 'MySQL 8.4.13', 'PHP 8.4.1 + Apache'."""
    name, _, tag = image.rpartition(":") if ":" in image.rsplit("/", 1)[-1] else (image, "", "")
    repo = name.rsplit("/", 1)[-1]
    known = TECHNOLOGIES.get(repo)
    if known:
        title, key = known
        version = short_version(env[key]) if key and env.get(key) else (short_version(tag) if tag and tag != "latest"
                                                                         else "")
        label = f"{title} {version}".strip()
    else:
        found = next(((k, t) for k, t in ENV_TECHNOLOGIES if env.get(k)), None)
        if found is None:
            return image
        label = f"{found[1]} {short_version(env[found[0]])}"
    if label.startswith("PHP") and env.get("APACHE_CONFDIR"):
        label += " + Apache"
    return label


def parse_inspect(data: list[dict]) -> list[ContainerInfo]:
    """`docker inspect <ids>` -> the containers, sorted by service."""
    out = []
    for c in data:
        config, state = c.get("Config") or {}, c.get("State") or {}
        labels = config.get("Labels") or {}
        env = dict(e.split("=", 1) for e in config.get("Env") or [] if "=" in e)
        mounts = []
        for m in c.get("Mounts") or []:
            if m.get("Type") == "volume" and m.get("Name"):
                mounts.append(Mount("volume", m["Name"], m.get("Destination", "")))
            elif m.get("Type") == "bind" and m.get("Source") and os.path.isdir(m["Source"]):
                mounts.append(Mount("folder", m["Source"], m.get("Destination", "")))     # not files or sockets
        name = (c.get("Name") or "").lstrip("/")
        image = config.get("Image") or ""
        out.append(ContainerInfo(
            id=(c.get("Id") or "")[:12], name=name, service=labels.get("com.docker.compose.service") or name,
            image=image, technology=technology(image, env), running=bool(state.get("Running")),
            status=state.get("Status") or "", started=parse_time(state.get("StartedAt")),
            finished=parse_time(state.get("FinishedAt")), exit_code=state.get("ExitCode") or 0, mounts=mounts))
    counts: dict[str, int] = {}
    for c in out:
        counts[c.service] = counts.get(c.service, 0) + 1
    for c in out:       # two compose projects in one folder, or replicas: the service alone is ambiguous
        if counts[c.service] > 1:
            c.service = c.name
    return sorted(out, key=lambda c: (c.service, c.name))


def project_containers(project: lpcp.Project) -> list[ContainerInfo]:
    """Every container of the project, running or not."""
    try:
        project_dir = project.dir.resolve()
    except OSError:
        project_dir = project.dir
    ps = mon.docker(["ps", "-a", "--format", f'{{{{.ID}}}}\t{{{{.Label "{mon.LABEL}"}}}}'])
    ids = [line.split("\t")[0] for line in ps.splitlines()
           if "\t" in line and mon.belongs(line.split("\t", 1)[1], project_dir)]
    if not ids:
        return []
    return parse_inspect(json.loads(mon.docker(["inspect", *ids])))


# --------------------------------------------------------------------------- volumes and folders

@dataclass
class Volume:
    kind: str                           # "volume" or "folder"
    name: str
    used_by: list[str]                  # "service:/destination", one per mount
    size: float | None = None           # bytes; None until measured, or when it can't be


def volumes(containers: list[ContainerInfo]) -> list[Volume]:
    """One entry per volume or folder, listing every container and path that mounts it. Volumes first."""
    found: dict[tuple[str, str], Volume] = {}
    for c in containers:
        for m in c.mounts:
            vol = found.setdefault((m.kind, m.name), Volume(m.kind, m.name, []))
            use = f"{c.service}:{m.destination}"
            if use not in vol.used_by:
                vol.used_by.append(use)
    return sorted(found.values(), key=lambda v: (v.kind != "volume", v.name))


MAX_PARTS = 8           # segments in the volumes bar; past that, the smallest fold into "Other"


@dataclass
class Part:
    """One segment of the volumes bar."""
    key: tuple[str, str] | None         # (kind, name); None for "Other"
    title: str
    size: float                         # bytes
    share: float                        # of the total, 0..1
    slot: int | None                    # colour slot (0..MAX_PARTS-2), by the volume's place in the list, not its size;
                                        # None for "Other"
    members: list[Volume] = field(default_factory=list)


def distribution(vols: list[Volume], max_parts: int = MAX_PARTS) -> tuple[list[Part], float]:
    """The bar's segments, in the volumes' own order, and the total. Only measured, non-empty ones are drawn.
    A volume keeps its colour while sizes change: colours follow the volume list, never the size ranking. With
    more than max_parts, the largest max_parts-1 stay and the rest fold into "Other", drawn last."""
    sized = [v for v in vols if v.size]
    total = sum(v.size for v in sized)
    if not total:
        return [], 0.0
    keep = sized
    if len(sized) > max_parts:
        largest = sorted(sized, key=lambda v: v.size, reverse=True)[:max_parts - 1]
        keep = [v for v in sized if v in largest]
    parts = [Part((v.kind, v.name), v.name, v.size, v.size / total, slot, [v]) for slot, v in enumerate(keep)]
    rest = [v for v in sized if v not in keep]
    if rest:
        size = sum(v.size for v in rest)
        parts.append(Part(None, f"Other ({len(rest)})", size, size / total, None, rest))
    return parts, total


def parse_df_volumes(output: str) -> dict[str, float]:
    """`docker system df -v --format '{{json .Volumes}}'` -> {name: bytes}."""
    out = {}
    try:
        data = json.loads(output.strip() or "[]")
    except json.JSONDecodeError:
        return out
    for v in data or []:
        try:
            if MEASURED.match(v["Size"]):
                out[v["Name"]] = mon.parse_bytes(v["Size"])
        except (KeyError, ValueError, TypeError):
            continue
    return out


def measure(wanted: list[Volume], stopped: threading.Event | None = None) -> dict[tuple[str, str], float | None]:
    """The size of each volume (one `docker system df -v`) and folder (`du`), by (kind, name)."""
    sizes: dict[tuple[str, str], float | None] = {}
    if any(v.kind == "volume" for v in wanted):
        try:
            df = parse_df_volumes(mon.docker(["system", "df", "-v", "--format", "{{json .Volumes}}"], timeout=60))
        except (lpcp.LpcpError, OSError, subprocess.TimeoutExpired):
            df = {}
        for v in wanted:
            if v.kind == "volume":
                sizes[(v.kind, v.name)] = df.get(v.name)
    for v in wanted:
        if v.kind == "folder" and not (stopped and stopped.is_set()):
            sizes[(v.kind, v.name)] = folder_size(v.name)
    return sizes


def folder_size(path: str, timeout: float = DU_TIMEOUT) -> float | None:
    """The folder's size on disk in bytes (`du -sxb`); None when any of it can't be read, or it takes too long,
    rather than a partial number."""
    try:
        r = subprocess.run(["du", "-sxb", "--", path], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    try:
        return float(r.stdout.split()[0])
    except (IndexError, ValueError):
        return None


# --------------------------------------------------------------------------- formatting

def duration(seconds: float) -> str:
    """45s, 12m 3s, 3h 12m, 2d 4h."""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60}s"
    if s < 86400:
        return f"{s // 3600}h {s % 3600 // 60}m"
    return f"{s // 86400}d {s % 86400 // 3600}h"


def since(when: datetime | None, now: datetime | None = None) -> float | None:
    if when is None:
        return None
    return ((now or datetime.now(timezone.utc)) - when).total_seconds()


def container_uptime(c: ContainerInfo, now: datetime | None = None) -> str:
    if c.running:
        up = since(c.started, now)
        return f"up {duration(up)}" if up is not None else c.status
    ago = since(c.finished, now)
    what = c.status if c.status != "exited" else f"exited ({c.exit_code})"
    return f"{what} {duration(ago)} ago" if ago is not None else what or "created"


def stack_started(containers: list[ContainerInfo]) -> datetime | None:
    """When the stack came up: its oldest running container's start."""
    starts = [c.started for c in containers if c.running and c.started]
    return min(starts) if starts else None


def format_size(size: float | None) -> str:
    if size is None:
        return "-"
    for unit, scale in (("GB", 1e9), ("MB", 1e6), ("kB", 1e3)):
        if size >= scale:
            return f"{size / scale:.1f} {unit}"
    return f"{size:.0f} B"


def nice_ceiling(value: float, floor: float) -> float:
    """The axis' top: the next 1, 2 or 5 x 10^n at or above value, and never under floor (so idle noise doesn't
    rescale it)."""
    value = max(value, floor)
    exp = 10 ** int(f"{value:e}".split("e")[1])
    for step in (1, 2, 5, 10):
        if value <= step * exp + 1e-12:
            return step * exp
    return 10 * exp


# --------------------------------------------------------------------------- the collector

@dataclass
class Sample:
    at: float                           # time.monotonic()
    cpu: float | None                   # percent of one core, summed; None: nothing measured
    mem: float | None                   # GB, summed


class Collector:
    """Everything the window shows, gathered off its thread. Call stop() when done."""

    def __init__(self, project: lpcp.Project, stream: StatsStream | None = None, sizes: bool = True):
        self.project = project
        self.lock = threading.Lock()
        self.containers: list[ContainerInfo] = []
        self.error: str | None = None
        self.read_once = False
        self.history: deque[Sample] = deque(maxlen=HISTORY + 1)
        self.per_container: dict[str, tuple[float, float]] = {}     # id -> (cpu %, GB), the latest
        self.sizes: dict[tuple[str, str], float | None] = {}
        self.stopped = threading.Event()
        self.measure_now = threading.Event()
        self.stream = stream or StatsStream()
        loops = (self._containers_loop, self._sizes_loop, self._sample_loop) if sizes else \
            (self._containers_loop, self._sample_loop)
        for target in loops:
            threading.Thread(target=target, daemon=True).start()

    def _containers_loop(self) -> None:
        while not self.stopped.is_set():
            try:
                found, error = project_containers(self.project), None
            except (lpcp.LpcpError, OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
                found, error = None, f"Can't read docker: {e}"
            with self.lock:
                before = {(v.kind, v.name) for v in volumes(self.containers)}
                if found is not None:
                    self.containers = found
                self.error, self.read_once = error, True
                after = {(v.kind, v.name) for v in volumes(self.containers)}
            if after - before:
                self.measure_now.set()      # a new mount: measure it now rather than in a minute
            self.stopped.wait(CONTAINERS_EVERY)

    def _sizes_loop(self) -> None:
        while not self.stopped.is_set():
            with self.lock:
                wanted = volumes(self.containers)
            sizes = measure(wanted, self.stopped)
            with self.lock:
                self.sizes.update(sizes)
            self.measure_now.wait(SIZES_EVERY)
            self.measure_now.clear()

    def _sample_loop(self) -> None:
        next_at = time.monotonic()
        while not self.stopped.is_set():
            self.sample()
            next_at += SAMPLE
            self.stopped.wait(max(0.0, next_at - time.monotonic()))

    def sample(self) -> Sample:
        frame = self.stream.latest()
        with self.lock:
            running = [c.id for c in self.containers if c.running]
            cpu = mem = None
            per = {}
            if frame is not None:
                for cid in running:
                    if cid in frame:
                        per[cid] = (frame[cid][0], frame[cid][1] / 1e9)
                if per:
                    cpu, mem = sum(v[0] for v in per.values()), sum(v[1] for v in per.values())
            self.per_container = per
            sample = Sample(time.monotonic(), cpu, mem)
            self.history.append(sample)
        return sample

    def view(self) -> dict:
        """A consistent copy of everything, for one redraw."""
        with self.lock:
            vols = volumes(self.containers)
            for v in vols:
                v.size = self.sizes.get((v.kind, v.name))
            return {"containers": list(self.containers), "volumes": vols, "history": list(self.history),
                    "per_container": dict(self.per_container), "error": self.error, "read": self.read_once,
                    "measured": {k for k in self.sizes}}

    def stop(self) -> None:
        self.stopped.set()
        self.measure_now.set()
        self.stream.stop()


def report(project: lpcp.Project, seconds: float = 3.0) -> str:
    """The same figures as text, after sampling for a few seconds (`./dev stats <site> --print`)."""
    collector = Collector(project, sizes=False)
    try:
        time.sleep(max(seconds, 1.5))
        view = collector.view()
    finally:
        collector.stop()
    sizes = measure(view["volumes"])
    for v in view["volumes"]:
        v.size = sizes.get((v.kind, v.name))
    lines = [project.name]
    if view["error"]:
        lines.append(view["error"])
    containers, per = view["containers"], view["per_container"]
    running = [c for c in containers if c.running]
    started = stack_started(containers)
    lines.append(f"{len(running)} of {len(containers)} containers running"
                 + (f", up {duration(since(started))}" if started else ""))
    last = next((s for s in reversed(view["history"]) if s.cpu is not None), None)
    if last:
        lines.append(f"CPU {last.cpu:.1f}%   Memory {last.mem:.2f} GB")
    if containers:
        lines.append("")
        rows = [("CONTAINER", "TECHNOLOGY", "UPTIME", "CPU", "MEMORY")]
        for c in containers:
            cpu, mem = per.get(c.id, (None, None))
            rows.append((c.service, c.technology, container_uptime(c),
                         "-" if cpu is None else f"{cpu:.1f}%", "-" if mem is None else f"{mem * 1000:.0f} MB"))
        lines += table(rows)
    if view["volumes"]:
        lines.append("")
        rows = [("VOLUME", "SIZE", "MOUNTED AT")]
        for v in view["volumes"]:
            rows.append((v.name, format_size(v.size), ", ".join(v.used_by)))
        lines += table(rows)
    return "\n".join(lines)


def table(rows: list[tuple]) -> list[str]:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]
