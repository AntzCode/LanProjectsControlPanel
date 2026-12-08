# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 AntzCode
"""LanProjectsControlPanel: run several docker projects side by side.

Each registered project gets its own address and is started with its own `./dev up --bind=<address>`,
so every project keeps its usual ports (web, database, ...) without colliding with the others: a port
belongs to an address, not to the whole machine. Projects on loopback addresses (127.0.0.2, 127.0.0.3, ...)
are served at <name>.localhost through one Caddy proxy on 127.0.0.1:80/443 (`*.localhost` always resolves to
127.0.0.1, so there's no DNS or hosts file to edit). A project with real hostnames and its own TLS can be
bound to the LAN address instead and left out of the proxy. Standard library only.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import lpcp_logs

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
HOST_RE = re.compile(r"^(\*\.)?[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")   # a name, or *.name for its subdomains
ITEM_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")                       # a menu launcher's item id
DEFAULTS = {
    "domain": "localhost",      # proxied sites are <name>.<domain>
    "https": True,              # serve https (Caddy's local CA); false = plain http
    "http_port": 80,
    "https_port": 443,
    "bind": "127.0.0.1",        # the proxy's own address
    "admin": "localhost:2019",  # Caddy's admin endpoint (used for reloads)
    "address_range": ["127.0.0.2", "127.0.0.99"],  # where project addresses are assigned from
    "wait": 60,                 # seconds to wait for a started project to answer
    "caddy_image": "caddy:2.11.9",
    "container": "lpcp-caddy",
}
REMOVED_SETTINGS = {
    "port_range": "projects now get an address instead of a port; use address_range (see projects.example.toml)",
}
PROJECT_KEYS = {"dir", "host", "hosts", "bind", "port", "proxy", "url", "up", "down", "logs"}


class LpcpError(Exception):
    pass


def home() -> Path:
    """Directory holding projects.toml and .state/ (the repo itself unless LPCP_HOME is set)."""
    return Path(os.environ.get("LPCP_HOME") or Path(__file__).resolve().parent.parent)


# --------------------------------------------------------------------------- registry

@dataclass
class Project:
    name: str
    dir: Path
    host: str
    hosts: tuple[str, ...] = ()  # more names the proxy sends to the same address ("*.shop.localhost" for subdomains)
    bind: str = "auto"          # "auto" (an address from address_range), "lan", or an IPv4 address
    port: int = 80              # its web port on that address: what the proxy forwards to and `up` waits for
    proxy: bool = True          # serve `host` through the proxy
    url: str | None = None      # shown by ls/open instead of the derived URL
    up: str = "./dev up --bind={bind}"
    down: str = "./dev down"
    logs: str = "./dev logs"


@dataclass
class Registry:
    settings: dict = field(default_factory=lambda: dict(DEFAULTS))
    projects: dict[str, Project] = field(default_factory=dict)


def check_bind(value: str, where: str) -> str:
    if value in ("auto", "lan"):
        return value
    try:
        ip = ipaddress.IPv4Address(value)
    except ValueError:
        raise LpcpError(f"{where}: bind must be auto, lan or an IPv4 address, not {value!r}") from None
    if ip.is_unspecified:
        raise LpcpError(f"{where}: 0.0.0.0 takes every address and would block the other projects")
    return value


def address_range(settings: dict) -> tuple[int, int]:
    try:
        lo, hi = (ipaddress.IPv4Address(a) for a in settings["address_range"])
    except (ValueError, TypeError):
        raise LpcpError("address_range must be two IPv4 addresses, e.g. [\"127.0.0.2\", \"127.0.0.99\"]") from None
    if not (lo.is_loopback and hi.is_loopback and lo <= hi):
        raise LpcpError("address_range must be two addresses in 127.0.0.0/8, lowest first")
    return int(lo), int(hi)


def parse_registry(text: str) -> Registry:
    data = tomllib.loads(text)
    raw = data.get("settings", {})
    for key, why in REMOVED_SETTINGS.items():
        if key in raw:
            raise LpcpError(f"setting '{key}' was removed: {why}")
    unknown = set(raw) - set(DEFAULTS)
    if unknown:
        raise LpcpError(f"unknown setting(s) in projects.toml: {', '.join(sorted(unknown))}")
    settings = {**DEFAULTS, **raw}
    address_range(settings)
    reg = Registry(settings=settings)
    for name, p in data.get("projects", {}).items():
        where = f"project '{name}'"
        if not NAME_RE.match(name):
            raise LpcpError(f"project name '{name}' must be lowercase letters, digits and dashes")
        if "dir" not in p:
            raise LpcpError(f"{where} has no dir")
        unknown = set(p) - PROJECT_KEYS
        if unknown:
            raise LpcpError(f"{where}: unknown key(s) {', '.join(sorted(unknown))}")
        for key in ("up", "down", "logs"):
            if "{port}" in p.get(key, ""):
                raise LpcpError(f"{where}: the {{port}} token was removed; projects get an address now, so start "
                                f"them with --bind={{bind}} (see projects.example.toml)")
        port = p.get("port", 80)
        if not isinstance(port, int) or not 0 < port < 65536:
            raise LpcpError(f"{where}: port must be a number from 1 to 65535")
        if not isinstance(p.get("proxy", True), bool):
            raise LpcpError(f"{where}: proxy must be true or false")
        hosts = p.get("hosts", [])
        if not (isinstance(hosts, list) and all(isinstance(h, str) and HOST_RE.match(h) for h in hosts)):
            raise LpcpError(f"{where}: hosts must be a list of names, e.g. [\"*.{name}.{settings['domain']}\"]")
        reg.projects[name] = Project(
            name=name,
            dir=Path(p["dir"]).expanduser(),
            host=p.get("host", f"{name}.{settings['domain']}"),
            hosts=tuple(hosts),
            bind=check_bind(p.get("bind", "auto"), where),
            port=port,
            proxy=p.get("proxy", True),
            url=p.get("url"),
            **{k: p[k] for k in ("up", "down", "logs") if k in p},
        )
    return reg


def registry_path() -> Path:
    return home() / "projects.toml"


def load_registry() -> Registry:
    path = registry_path()
    return parse_registry(path.read_text(encoding="utf-8")) if path.exists() else Registry()


def toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(value)


def append_project(text: str, name: str, directory: str, options: dict | None = None) -> str:
    """Add a [projects.<name>] block to the registry text. `options` holds the optional keys to write."""
    if not NAME_RE.match(name):
        raise LpcpError(f"project name '{name}' must be lowercase letters, digits and dashes")
    if f"[projects.{name}]" in text:
        raise LpcpError(f"'{name}' is already registered")
    block = [f"[projects.{name}]", f"dir = {toml_value(directory)}"]
    for key, value in (options or {}).items():
        if value is not None:
            block.append(f"{key} = {toml_value(value)}")
    if text and not text.endswith("\n"):
        text += "\n"
    return text + ("\n" if text.strip() else "") + "\n".join(block) + "\n"


def missing(project: Project) -> str | None:
    """Why a registered project can't be run any more (its folder, or the ./dev its commands use, is gone);
    None when it's there."""
    if not project.dir.is_dir():
        return f"its folder {project.dir} no longer exists"
    if any(c.lstrip().startswith("./dev") for c in (project.up, project.down)) and \
            not (project.dir / "dev").is_file():
        return f"{project.dir} has no ./dev any more"
    return None


def remove_project(text: str, name: str) -> str:
    """Drop the [projects.<name>] block (up to the next table header) from the registry text."""
    out, skipping, found = [], False, False
    for line in text.splitlines(keepends=True):
        if line.strip() == f"[projects.{name}]":
            skipping = found = True
            continue
        if skipping and line.lstrip().startswith("["):
            skipping = False
        if not skipping:
            out.append(line)
    if not found:
        raise LpcpError(f"'{name}' is not registered")
    return re.sub(r"\n{3,}", "\n\n", "".join(out))


# --------------------------------------------------------------------------- state and addresses

def state_dir() -> Path:
    d = home() / ".state"
    d.mkdir(exist_ok=True)
    return d


def load_addresses() -> dict[str, str]:
    f = state_dir() / "addresses.json"
    return json.loads(f.read_text()) if f.exists() else {}


def save_addresses(addresses: dict[str, str]) -> None:
    (state_dir() / "addresses.json").write_text(json.dumps(addresses, indent=2, sort_keys=True) + "\n")


def listening(port: int, host: str = "127.0.0.1") -> bool:
    if host in ("0.0.0.0", ""):
        host = "127.0.0.1"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex((host, port)) == 0


def address_in_use(port: int, ip: str) -> bool:
    """Whether a new project should skip this address: something answers on its web port, or anything at all
    listens on the address (a project started by hand, for example), since a project owns its whole address."""
    if listening(port, ip):
        return True
    try:
        out = subprocess.run(["ss", "-Hltn"], text=True, capture_output=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return any(len(cols) > 3 and cols[3].rsplit(":", 1)[0] == ip for cols in map(str.split, out.splitlines()))


def lan_address() -> str:
    """This machine's LAN address: the source address of its default route (a UDP connect sends nothing)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
            ip = s.getsockname()[0]
        except OSError:
            ip = ""
    if not ip or ip.startswith("127."):
        raise LpcpError("no LAN address found (is there a default route?); set the project's bind to an IP")
    return ip


def project_address(project: Project, reg: Registry, addresses: dict[str, str], assign: bool = True,
                    in_use=address_in_use, lan=lan_address) -> str | None:
    """The address a project runs on: fixed, the LAN address, remembered from before, or the first free one."""
    if project.bind == "lan":
        return lan()
    if project.bind != "auto":
        return project.bind
    if project.name in addresses:
        return addresses[project.name]
    if not assign:
        return None
    taken = set(addresses.values()) | {reg.settings["bind"]}
    taken |= {p.bind for p in reg.projects.values() if p.bind not in ("auto", "lan")}
    lo, hi = address_range(reg.settings)
    for n in range(lo, hi + 1):
        ip = str(ipaddress.IPv4Address(n))
        if ip not in taken and not in_use(project.port, ip):
            addresses[project.name] = ip
            return ip
    raise LpcpError(f"no free address left in {reg.settings['address_range'][0]}-{reg.settings['address_range'][1]}")


def site_url(project: Project, settings: dict, ip: str | None = None) -> str:
    if project.url:
        return project.url
    if project.proxy:
        https = settings["https"]
        port = settings["https_port"] if https else settings["http_port"]
        default = 443 if https else 80
        return f"{'https' if https else 'http'}://{project.host}" + ("" if port == default else f":{port}")
    return f"http://{ip or '?'}" + ("" if project.port == 80 else f":{project.port}")


def project_env(project: Project, ip: str, settings: dict) -> dict[str, str]:
    return {"LPCP_PROJECT": project.name, "LPCP_BIND": ip, "LPCP_HOST": project.host,
            "LPCP_URL": site_url(project, settings, ip)}


# --------------------------------------------------------------------------- launchers
#
# A project lists the ways to open it with `./dev config.launchers`: a JSON list of {"app": ..., "title": ...},
# the first being the default. `./dev launch --app=<app>` opens one. An entry with `"type": "menu"` and a list of
# `"items": [{"id": ..., "title": ...}]` is a menu: the panel shows the items, and a chosen one runs
# `./dev launch --app=<app> --item=<id>`. A project without them (no ./dev, or a ./dev
# with no config commands) gets lpcp's own: open its URL.

LAUNCHER_TIMEOUT = 5    # seconds: config.* is meant to answer at once, without docker

# What a launcher opens, as the panel's icon shows it. A project may leave "class" out (web). A name that is
# well-formed but not listed (a newer project, an older lpcp) is kept and drawn as a tool, so it never errors.
LAUNCHER_CLASSES = ("web", "mail", "db", "logs", "config", "tool")
DEFAULT_LAUNCHER_CLASS = "web"


@dataclass(frozen=True)
class Launcher:
    app: str | None     # the --app value; None: run `./dev launch` without --app (or, built in, open the URL)
    title: str          # the tooltip: a short instruction
    builtin: bool = False   # lpcp's own "open its URL": the project has no launchers
    kind: str = DEFAULT_LAUNCHER_CLASS   # its "class": one of LAUNCHER_CLASSES (the icon)
    viewer: bool = False    # lpcp's own log viewer: the project lists log sources (`./dev config.logs`)
    items: tuple[tuple[str, str], ...] = ()   # a menu launcher's (id, title) entries; empty: a plain button


def parse_launchers(text: str) -> list[Launcher]:
    """The output of `./dev config.launchers`. An entry without "app" is accepted: it launches the default."""
    try:
        data = json.loads(text)
    except ValueError:
        raise LpcpError("config.launchers did not print JSON") from None
    if not isinstance(data, list) or not data:
        raise LpcpError("config.launchers must print a non-empty JSON list")
    out, seen = [], set()
    for n, item in enumerate(data, 1):
        if not isinstance(item, dict):
            raise LpcpError(f"config.launchers entry {n} is not an object")
        title, app = item.get("title"), item.get("app")
        if not isinstance(title, str) or not title.strip():
            raise LpcpError(f"config.launchers entry {n} has no title")
        if app is None and n > 1:
            raise LpcpError(f"config.launchers entry {n} has no app (only the first, the default, may leave it out)")
        if app is not None and not (isinstance(app, str) and NAME_RE.match(app)):
            raise LpcpError(f"config.launchers entry {n}: app must be lowercase letters, digits and dashes")
        if app in seen:
            raise LpcpError(f"config.launchers lists {'the default' if app is None else repr(app)} twice")
        seen.add(app)
        kind = item.get("class", DEFAULT_LAUNCHER_CLASS)
        if not (isinstance(kind, str) and NAME_RE.match(kind)):
            raise LpcpError(f"config.launchers entry {n}: class must be lowercase letters, digits and dashes "
                            f"(one of {', '.join(LAUNCHER_CLASSES)})")
        out.append(Launcher(app, title.strip(), kind=kind, items=parse_menu_items(item, n)))
    return out


def parse_menu_items(item: dict, n: int) -> tuple[tuple[str, str], ...]:
    """The (id, title) entries of a `"type": "menu"` launcher. Any other type is a plain button (and one an
    older lpcp doesn't know is drawn as one too), so a newer project never errors."""
    if item.get("type", "button") != "menu":
        return ()
    entries = item.get("items")
    if not (isinstance(entries, list) and entries):
        raise LpcpError(f"config.launchers entry {n} is a menu with no items")
    out, seen = [], set()
    for entry in entries:
        ident = entry.get("id") if isinstance(entry, dict) else None
        title = entry.get("title") if isinstance(entry, dict) else None
        if not (isinstance(ident, str) and ITEM_RE.match(ident)):
            raise LpcpError(f"config.launchers entry {n}: a menu item's id must be lowercase letters, digits, "
                            f"dots, dashes and underscores")
        if not isinstance(title, str) or not title.strip():
            raise LpcpError(f"config.launchers entry {n}: menu item {ident!r} has no title")
        if ident in seen:
            raise LpcpError(f"config.launchers entry {n} lists menu item {ident!r} twice")
        seen.add(ident)
        out.append((ident, title.strip()))
    return tuple(out)


def builtin_launcher(project: Project, settings: dict, ip: str | None) -> Launcher:
    url = site_url(project, settings, ip)
    return Launcher(None, f"Open {url.split('://', 1)[-1].rstrip('/')} in the browser", builtin=True)


def project_launchers(project: Project, settings: dict, ip: str | None = None) -> list[Launcher]:
    """The project's launchers, from its `./dev config.launchers`; lpcp's own when it provides none.
    Raises LpcpError when it answers with something that isn't a valid list."""
    dev = project.dir / "dev"
    if not (dev.is_file() and os.access(dev, os.X_OK)):
        return [builtin_launcher(project, settings, ip)]
    env = {**os.environ, **project_env(project, ip or "", settings)}
    try:
        r = subprocess.run([str(dev), "config.launchers"], cwd=project.dir, env=env, text=True,
                           capture_output=True, timeout=LAUNCHER_TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return [builtin_launcher(project, settings, ip)]
    if r.returncode != 0:                   # no config commands, or no launchers: not provided
        return [builtin_launcher(project, settings, ip)]
    return parse_launchers(r.stdout)


# --------------------------------------------------------------------------- logs
#
# A project lists its logs with `./dev config.logs` (see lpcp_logs.py): a JSON list of sources, each a command
# that streams or a file. lpcp's log viewer (./dev logview, and a logs icon in the panel) shows them with one
# interface: filter, find, pause, follow.

def log_launcher(sources: list[lpcp_logs.LogSource]) -> Launcher:
    names = ", ".join(src.id for src in sources)
    return Launcher(None, f"View logs ({names})", kind="logs", viewer=True)


def project_log_sources(project: Project, settings: dict, ip: str | None = None) -> list[lpcp_logs.LogSource]:
    """The project's log sources, from its `./dev config.logs`; none when it provides none (no ./dev, no config
    commands, or a non-zero exit). Raises LpcpError when it answers with something that isn't a valid list."""
    dev = project.dir / "dev"
    if not (dev.is_file() and os.access(dev, os.X_OK)):
        return []
    env = {**os.environ, **project_env(project, ip or "", settings)}
    try:
        r = subprocess.run([str(dev), "config.logs"], cwd=project.dir, env=env, text=True,
                           capture_output=True, timeout=LAUNCHER_TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if r.returncode != 0:
        return []
    try:
        return lpcp_logs.parse_log_sources(r.stdout)
    except lpcp_logs.LogError as e:
        raise LpcpError(str(e)) from None


def pick_log_source(project: Project, sources: list[lpcp_logs.LogSource], wanted: str | None) -> lpcp_logs.LogSource:
    if wanted is None:
        return sources[0]
    for src in sources:
        if src.id == wanted:
            return src
    raise LpcpError(f"{project.name} has no log source {wanted!r}; choose from: {', '.join(src.id for src in sources)}")


def open_url(url: str) -> None:
    opener = shutil.which("xdg-open") or shutil.which("open")
    if opener is None:
        raise LpcpError(f"no xdg-open or open to open {url} with")
    subprocess.Popen([opener, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def launch(project: Project, reg: Registry, app: str | None = None, item: str | None = None) -> int:
    """Open one of the project's launchers (the first without `app`): `./dev launch [--app=<app>]` in the
    project, with the LPCP_* variables set; or, when it has none, open its URL. `item` is one entry of a menu
    launcher (see parse_menu_items)."""
    ip = project_address(project, reg, load_addresses(), assign=False)
    launchers = project_launchers(project, reg.settings, ip)
    if launchers[0].builtin:
        if app is not None:
            raise LpcpError(f"{project.name} has no launchers (its ./dev has no config.launchers), so there is "
                            f"no app {app!r}")
        url = site_url(project, reg.settings, ip)
        print(url)
        open_url(url)
        return 0
    if app is not None and app not in {lch.app for lch in launchers}:
        names = ", ".join(lch.app or "(default)" for lch in launchers)
        raise LpcpError(f"{project.name} has no app {app!r}; choose from: {names}")
    if item is not None:
        chosen = next(lch for lch in launchers if lch.app == app) if app is not None else launchers[0]
        if item not in {ident for ident, _ in chosen.items}:
            choices = ", ".join(ident for ident, _ in chosen.items) or "it is not a menu"
            raise LpcpError(f"{project.name} app {chosen.app or '(default)'!r} has no item {item!r}; choose from: "
                            f"{choices}")
    env = {**os.environ, **project_env(project, ip or "", reg.settings)}
    cmd = ["./dev", "launch"] + ([f"--app={app}"] if app is not None else []) + (
        [f"--item={item}"] if item is not None else [])
    return subprocess.run(cmd, cwd=project.dir, env=env, stdin=subprocess.DEVNULL).returncode


def fill(template: str, project: Project, ip: str, settings: dict) -> str:
    """Substitute {bind} {host} {url} {name}. Plain replacement, so other braces pass through."""
    for token, value in (("{bind}", ip), ("{host}", project.host),
                         ("{url}", site_url(project, settings, ip)), ("{name}", project.name)):
        template = template.replace(token, value)
    return template


# --------------------------------------------------------------------------- who holds a port

def sh(cmd: list[str], check=True, quiet=True, **kw) -> subprocess.CompletedProcess:
    try:
        r = subprocess.run(cmd, text=True, capture_output=quiet, **kw)
    except FileNotFoundError:
        raise LpcpError(f"'{cmd[0]}' not found") from None
    if check and r.returncode != 0:
        raise LpcpError(f"{' '.join(cmd[:3])} failed: {(r.stderr or r.stdout or '').strip()}")
    return r


WILDCARDS = ("0.0.0.0", "*", "[::]", "::")


def port_holder(port: int, ip: str = "0.0.0.0") -> str:
    """Best-effort description of what listens on ip:port (or on every address, which covers it)."""
    published = [f"{w}:{port}->" for w in ("0.0.0.0", "[::]", "::")]
    if ip not in WILDCARDS:
        published.insert(0, f"{ip}:{port}->")
    r = sh(["docker", "ps", "--format", "{{.Names}}|{{.Ports}}"], check=False)
    for line in r.stdout.splitlines():
        name, _, ports = line.partition("|")
        if any(p in ports for p in published):
            return f"container {name}"
    r = sh(["ss", "-Hltnp", f"sport = :{port}"], check=False)
    for line in r.stdout.splitlines():
        m = re.search(r'users:\(\("([^"]+)",pid=(\d+)', line)
        if m:
            return f"process {m.group(1)} (pid {m.group(2)})"
    return "another process"


def wildcard_holder(port: int) -> str | None:
    """What holds `port` on every address (0.0.0.0 / [::]), which blocks every project's address, or None."""
    r = sh(["ss", "-Hltn", f"sport = :{port}"], check=False)
    for line in r.stdout.splitlines():
        cols = line.split()
        if len(cols) > 3 and cols[3].rsplit(":", 1)[0] in WILDCARDS:
            return port_holder(port)
    return None


# --------------------------------------------------------------------------- proxy

def render_caddyfile(settings: dict, sites: list[tuple[str, str]]) -> str:
    """Caddyfile for the given (host, "ip:port") sites. Caddy runs with host networking."""
    https = settings["https"]
    lines = [
        "# Generated by LanProjectsControlPanel. Do not edit: `./dev up` rewrites it.",
        "{",
        f"\tadmin {settings['admin']}",
        f"\tdefault_bind {settings['bind']}",
        f"\thttp_port {settings['http_port']}",
        f"\thttps_port {settings['https_port']}",
        "}",
    ]
    for host, upstream in sorted(sites):
        lines += ["", f"{host if https else 'http://' + host} {{"]
        if https:
            lines.append("\ttls internal")
        lines += [f"\treverse_proxy {upstream}", "}"]
    return "\n".join(lines) + "\n"


def container_state(name: str) -> str | None:
    r = sh(["docker", "inspect", "-f", "{{.State.Status}}", name], check=False)
    return r.stdout.strip() if r.returncode == 0 else None


def write_caddyfile(settings: dict, sites: list[tuple[str, str]]) -> Path:
    d = state_dir() / "caddy"          # a directory is mounted, so rewriting the file is always seen
    d.mkdir(exist_ok=True)
    f = d / "Caddyfile"
    f.write_text(render_caddyfile(settings, sites), encoding="utf-8")
    return f


def proxy_start(settings: dict) -> None:
    c, ip = settings["container"], settings["bind"]
    for key in ("http_port", "https_port"):
        if listening(settings[key], ip):
            raise LpcpError(
                f"cannot start the proxy: {ip}:{settings[key]} is held by {port_holder(settings[key], ip)}. "
                "Stop it, or change http_port/https_port/bind in projects.toml.")
    sh(["docker", "rm", "-f", c], check=False)
    sh(["docker", "run", "-d", "--name", c, "--restart", "unless-stopped", "--network", "host",
        "-v", f"{state_dir() / 'caddy'}:/etc/caddy:ro", "-v", "lpcp-caddy-data:/data",
        "-v", "lpcp-caddy-config:/config", settings["caddy_image"]])
    for _ in range(50):
        if listening(settings["https_port" if settings["https"] else "http_port"], ip):
            return
        time.sleep(0.2)
    logs = sh(["docker", "logs", "--tail", "15", c], check=False)
    raise LpcpError("the proxy did not start listening:\n" + (logs.stdout + logs.stderr).strip())


def proxy_stop(settings: dict) -> None:
    sh(["docker", "rm", "-f", settings["container"]], check=False)


def proxy_reload(settings: dict) -> None:
    sh(["docker", "exec", settings["container"], "caddy", "reload", "--config",
        "/etc/caddy/Caddyfile", "--adapter", "caddyfile"])


def active_sites(reg: Registry, addresses: dict[str, str], include: set[str] = frozenset()):
    """Sites to route: proxied projects that answer on their address, plus those just started."""
    sites = []
    for p in reg.projects.values():
        if not p.proxy:
            continue
        try:
            ip = project_address(p, reg, addresses, assign=False)
        except LpcpError:
            continue
        if ip and (p.name in include or listening(p.port, ip)):
            sites += [(host, f"{ip}:{p.port}") for host in (p.host, *p.hosts)]
    return sites


def sync_proxy(reg: Registry, addresses: dict[str, str], include: set[str] = frozenset()) -> str:
    """Make the proxy match what is running. It lives only while a site needs it (it holds 80/443)."""
    s = reg.settings
    sites = active_sites(reg, addresses, include)
    write_caddyfile(s, sites)
    state = container_state(s["container"])
    if not sites:
        if state:
            proxy_stop(s)
        return "stopped"
    if state == "running":
        proxy_reload(s)
        return "reloaded"
    proxy_start(s)
    return "started"


# --------------------------------------------------------------------------- commands

def select(reg: Registry, names: list[str]) -> list[Project]:
    if not reg.projects:
        raise LpcpError("no projects registered: ./dev add <name> <dir>")
    if not names:
        return list(reg.projects.values())
    missing = [n for n in names if n not in reg.projects]
    if missing:
        raise LpcpError(f"not registered: {', '.join(missing)} (see ./dev ls)")
    return [reg.projects[n] for n in names]


def run_project(project: Project, template: str, ip: str, reg: Registry) -> int:
    if not project.dir.is_dir():
        raise LpcpError(f"{project.name}: {project.dir} does not exist")
    env = {**os.environ, **project_env(project, ip, reg.settings)}
    cmd = fill(template, project, ip, reg.settings)
    return subprocess.run(["bash", "-c", cmd], cwd=project.dir, env=env).returncode


def cmd_up(reg: Registry, args) -> int:
    projects, addresses = select(reg, args.sites), load_addresses()
    started, failed = {}, []
    for p in projects:
        # First: a 0.0.0.0 listener answers on every address, so every address would look taken below.
        holder = wildcard_holder(p.port)
        if holder:
            print(f"{p.name}: port {p.port} is held on every address (0.0.0.0) by {holder}, which blocks it. "
                  "Stop that (a project started with --lan, for example), then run this again.", file=sys.stderr)
            failed.append(p.name)
            continue
        try:
            ip = project_address(p, reg, addresses)
        except LpcpError as e:
            print(f"{p.name}: {e}", file=sys.stderr)
            failed.append(p.name)
            continue
        save_addresses(addresses)
        if listening(p.port, ip):
            print(f"{p.name}: already running on {ip}")
            started[p.name] = ip
            continue
        print(f"{p.name}: starting on {ip} ...")
        if run_project(p, p.up, ip, reg) != 0:
            failed.append(p.name)
            print(f"{p.name}: start command failed", file=sys.stderr)
            continue
        deadline = time.time() + reg.settings["wait"]
        while not listening(p.port, ip) and time.time() < deadline:
            time.sleep(0.5)
        if not listening(p.port, ip):
            print(f"{p.name}: nothing answers on {ip}:{p.port} (does its ./dev support --bind, and is "
                  f"`port` its web port?)", file=sys.stderr)
        started[p.name] = ip
    status = None
    if any(reg.projects[n].proxy for n in started):
        try:
            status = sync_proxy(reg, addresses, set(started))
        except LpcpError as e:
            print(f"proxy: {e}", file=sys.stderr)
            failed.append("proxy")
    for name, ip in started.items():
        p = reg.projects[name]
        if p.proxy and status not in ("started", "reloaded"):
            url = site_url(Project(**{**p.__dict__, "proxy": False, "url": None}), reg.settings, ip)
        else:
            url = site_url(p, reg.settings, ip)
        print(f"{name}: {url}")
    return 1 if failed else 0


def cmd_down(reg: Registry, args) -> int:
    projects, addresses = select(reg, args.sites), load_addresses()
    failed = []
    for p in projects:
        try:
            ip = project_address(p, reg, addresses, assign=False)
        except LpcpError as e:
            print(f"{p.name}: {e}", file=sys.stderr)
            failed.append(p.name)
            continue
        # A named site is always stopped: half-started (nothing answers) still needs stopping.
        if not args.sites and (not ip or not listening(p.port, ip)):
            print(f"{p.name}: not running")
            continue
        print(f"{p.name}: stopping ...")
        if run_project(p, p.down, ip or "", reg) != 0:      # no address yet: started by hand, standalone
            failed.append(p.name)
    try:
        sync_proxy(reg, addresses)
    except LpcpError as e:
        print(f"proxy: {e}", file=sys.stderr)
        failed.append("proxy")
    return 1 if failed else 0


def cmd_restart(reg: Registry, args) -> int:
    rc = cmd_down(reg, args)
    return cmd_up(reg, args) or rc


def cmd_ls(reg: Registry, args) -> int:
    addresses = load_addresses()
    rows = [("NAME", "ADDRESS", "URL", "STATE")]
    for p in reg.projects.values():
        try:
            ip = project_address(p, reg, addresses, assign=False)
        except LpcpError:
            ip = None
        state = "running" if ip and listening(p.port, ip) else "missing" if missing(p) else "stopped"
        rows.append((p.name, ip or ("lan?" if p.bind == "lan" else "-"), site_url(p, reg.settings, ip), state))
    widths = [max(len(r[i]) for r in rows) for i in range(4)]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    if not reg.projects:
        print("(no projects registered: ./dev add <name> <dir>)")
    gone = [p.name for p in reg.projects.values() if missing(p)]
    if gone:
        sys.stdout.flush()
        print(f"missing: their folder or ./dev is gone; `./dev rm <name>` removes them ({', '.join(gone)})",
              file=sys.stderr)
    return 0


def cmd_logs(reg: Registry, args) -> int:
    """Without options: the project's own `./dev logs`. With --list, --source, --grep or --exclude: one of its
    log sources (`./dev config.logs`), filtered, written to stdout until it ends or Ctrl-C."""
    (p,) = select(reg, [args.site])
    ip = project_address(p, reg, load_addresses(), assign=False)
    if not (args.list or args.source or args.grep or args.exclude):
        return run_project(p, p.logs, ip or "", reg)
    sources = project_log_sources(p, reg.settings, ip)
    if not sources:
        raise LpcpError(f"{p.name} has no log sources (its ./dev has no config.logs)")
    if args.list:
        width = max(len(src.id) for src in sources)
        for src in sources:
            print(f"{src.id.ljust(width)}  {src.kind.ljust(4)}  {src.title}  ({src.cmd or src.file})")
        return 0
    source = pick_log_source(p, sources, args.source)
    try:
        flt = lpcp_logs.LineFilter(args.grep or "", args.exclude or "", args.ignore_case)
    except lpcp_logs.LogError as e:
        raise LpcpError(str(e)) from None
    stream = lpcp_logs.Stream(source, p.dir, project_env(p, ip or "", reg.settings))
    if stream.error:
        raise LpcpError(f"{source.id}: {stream.error}")
    # A terminated or hung-up ./dev must still end the source's processes (a following tail, docker compose logs)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda signum, _frame: sys.exit(128 + signum))
    try:
        return lpcp_logs.follow(stream, flt, lambda line: print(line, flush=True))
    except BrokenPipeError:
        return 0
    finally:
        stream.stop()


def cmd_logview(reg: Registry, args) -> int:
    """The log viewer window for one project (GTK)."""
    (p,) = select(reg, [args.site])
    ip = project_address(p, reg, load_addresses(), assign=False)
    sources = project_log_sources(p, reg.settings, ip)
    if not sources:
        raise LpcpError(f"{p.name} has no log sources (its ./dev has no config.logs)")
    pick_log_source(p, sources, args.source)
    import lpcp_logview  # GTK is only needed for the window
    return lpcp_logview.main(p, sources, project_env(p, ip or "", reg.settings), args.source)


def cmd_stats(reg: Registry, args) -> int:
    """The stats window for one project (GTK), or with --print the same figures as text."""
    (p,) = select(reg, [args.site])
    if args.print:
        import lpcp_stats
        print(lpcp_stats.report(p))
        return 0
    import lpcp_statsview  # GTK is only needed for the window
    return lpcp_statsview.main(p)


def cmd_open(reg: Registry, args) -> int:
    (p,) = select(reg, [args.site])
    if args.list:
        launchers = project_launchers(p, reg.settings, project_address(p, reg, load_addresses(), assign=False))
        if launchers[0].builtin:
            print(f"(no launchers of its own) {launchers[0].title}")
            return 0
        width = max(len(lch.app or "(default)") for lch in launchers)
        kind_width = max(len(lch.kind) for lch in launchers)
        for lch in launchers:
            note = "" if lch.kind in LAUNCHER_CLASSES else f"  (unknown class {lch.kind!r}: shown as a tool)"
            print(f"{(lch.app or '(default)').ljust(width)}  {lch.kind.ljust(kind_width)}  {lch.title}{note}")
            for ident, title in lch.items:
                print(f"{' ' * width}    --item {ident}  {title}")
        return 0
    return launch(p, reg, args.app, args.item)


def cmd_add(reg: Registry, args) -> int:
    directory = Path(args.dir).expanduser().resolve()
    if not directory.is_dir():
        raise LpcpError(f"{directory} is not a directory")
    path = registry_path()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    options = {"host": args.host, "bind": args.bind, "port": args.port,
               "proxy": False if args.no_proxy else None, "url": args.url, "up": args.up, "down": args.down}
    new = append_project(text, args.name, str(directory), options)
    parse_registry(new)                 # refuse to write anything invalid
    path.write_text(new, encoding="utf-8")
    print(f"added {args.name} -> {directory}")
    if not (directory / "dev").exists() and not args.up:
        print(f"note: {directory} has no ./dev; give it one that accepts --bind=IP, or re-add with --up '...'",
              file=sys.stderr)
    return 0


def cmd_new(reg: Registry, args) -> int:
    import lpcp_new as new  # it imports this module
    stack = new.Stack(php=args.php, mysql=None if args.no_mysql else args.mysql,
                      phpmyadmin=not (args.no_phpmyadmin or args.no_mysql), snapshots=args.snapshots,
                      docroot=args.docroot)
    made = new.create(args.name, args.dir, stack, register=not args.no_register)
    print(f"created {stack.summary()} in {made.directory}")
    for rel in made.written:
        print(f"  {rel}")
    if made.registered:
        print(f"registered {made.name}: {made.url}")
        print(f"start it with: ./dev up {made.name}")
    else:
        print(f"start it with: cd {made.directory} && ./dev up")
    return 0


def unregister(name: str) -> None:
    """Drop a project from projects.toml and forget its address. Its folder and containers are untouched."""
    path = registry_path()
    path.write_text(remove_project(path.read_text(encoding="utf-8"), name), encoding="utf-8")
    addresses = load_addresses()
    if addresses.pop(name, None) is not None:
        save_addresses(addresses)


def cmd_rm(reg: Registry, args) -> int:
    import lpcp_remove  # it imports this module
    return lpcp_remove.run(reg, args.name, destroy=args.destroy, yes=args.yes, dry_run=args.dry_run)


def cmd_proxy(reg: Registry, args) -> int:
    s, addresses = reg.settings, load_addresses()
    if args.action == "status":
        print(f"proxy container {s['container']}: {container_state(s['container']) or 'not created'}")
        for host, upstream in active_sites(reg, addresses):
            print(f"  {host} -> {upstream}")
        return 0
    if args.action == "down":
        proxy_stop(s)
        print("proxy stopped")
        return 0
    if args.action == "up":
        write_caddyfile(s, active_sites(reg, addresses))
        if container_state(s["container"]) == "running":
            proxy_reload(s)
        else:
            proxy_start(s)
        print("proxy running")
        return 0
    print(f"proxy {sync_proxy(reg, addresses)}")        # reload
    return 0


def cmd_trust(reg: Registry, args) -> int:
    s = reg.settings
    if container_state(s["container"]) != "running":
        raise LpcpError("the proxy isn't running; `./dev up` a site first")
    out = state_dir() / "lpcp-root.crt"
    sh(["docker", "cp", f"{s['container']}:/data/caddy/pki/authorities/local/root.crt", str(out)])
    print(f"Caddy's local CA certificate: {out}")
    print(f"  curl --cacert {out} https://<site>.{s['domain']}   # verifies without trusting it system-wide")
    print("  To stop browser warnings, import that file into the browser's or the OS's trusted authorities.")
    return 0


def cmd_doctor(reg: Registry, args) -> int:
    s, addresses, problems = reg.settings, load_addresses(), 0

    def report(ok: bool, text: str) -> None:
        nonlocal problems
        problems += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {text}")

    report(shutil.which("docker") is not None and sh(["docker", "info"], check=False).returncode == 0,
           "docker is installed and reachable")
    report(registry_path().exists(), f"registry {registry_path()} exists")
    ours = container_state(s["container"]) == "running"
    ports = {s["http_port"], s["https_port"]} | {p.port for p in reg.projects.values()}
    for port in sorted(ports):
        holder = wildcard_holder(port)
        if holder:
            report(False, f"port {port} is held on every address (0.0.0.0) by {holder}: it blocks every project")
    for key in ("http_port", "https_port"):
        port = s[key]
        if not listening(port, s["bind"]):
            report(True, f"proxy address {s['bind']}:{port} is free")
        elif ours:
            report(True, f"proxy address {s['bind']}:{port} is held by our proxy")
        else:
            report(False, f"proxy address {s['bind']}:{port} is held by {port_holder(port, s['bind'])}")
    if any(p.bind == "lan" for p in reg.projects.values()):
        try:
            report(True, f"LAN address is {lan_address()}")
        except LpcpError as e:
            report(False, str(e))
    for p in reg.projects.values():
        label = f"project {p.name}"
        report(p.dir.is_dir(), f"{label}: {p.dir} exists")
        if p.dir.is_dir() and p.up.startswith("./dev"):
            report(os.access(p.dir / "dev", os.X_OK), f"{label}: ./dev is executable")
        try:
            ip = project_address(p, reg, addresses, assign=False)
        except LpcpError:
            ip = None
        if ip and listening(p.port, ip):
            report(True, f"{label}: answering on {ip}:{p.port}")
    return 1 if problems else 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="./dev", description="Run several docker projects side by side, each on "
                                 "its own address, with <name>.localhost served by one proxy.")
    sub = ap.add_subparsers(dest="command", required=True)
    for name, helptext in (("up", "start sites (all registered when none are named)"),
                           ("down", "stop sites (all when none are named)"),
                           ("restart", "stop then start sites")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("sites", nargs="*", metavar="site")
    sub.add_parser("ls", help="list registered sites, their addresses and whether they run")
    p = sub.add_parser("logs", help="follow a site's logs (its ./dev logs), or one of its log sources "
                       "(its ./dev config.logs) with --source, --grep and --exclude")
    p.add_argument("site")
    p.add_argument("--list", action="store_true", help="list its log sources")
    p.add_argument("--source", help="show this log source (default: the first)")
    p.add_argument("-e", "--grep", metavar="PATTERN", help="only lines matching this regular expression")
    p.add_argument("-v", "--exclude", metavar="PATTERN", help="leave out lines matching this regular expression")
    p.add_argument("-i", "--ignore-case", action="store_true", help="ignore case in --grep and --exclude")
    p = sub.add_parser("logview", help="open a site's logs in the log viewer window (needs GTK 3 for Python)")
    p.add_argument("site")
    p.add_argument("--source", help="start on this log source (default: the first)")
    p = sub.add_parser("stats", help="open a site's stats window: CPU and memory over time, its containers and "
                       "volumes (needs GTK 3 for Python)")
    p.add_argument("site")
    p.add_argument("--print", action="store_true", help="print the figures as text instead (samples for 3 s)")
    p = sub.add_parser("open", help="open a site: its default launcher (its ./dev launch), or its URL")
    p.add_argument("site")
    p.add_argument("--app", help="which of its launchers to open (see --list)")
    p.add_argument("--item", help="which entry of that launcher's menu to open (see --list)")
    p.add_argument("--list", action="store_true", help="list its launchers (its ./dev config.launchers)")
    p = sub.add_parser("add", help="register a project")
    p.add_argument("name")
    p.add_argument("dir")
    p.add_argument("--bind", help="auto (default: an address from address_range), lan, or an IPv4 address")
    p.add_argument("--port", type=int, help="its web port on that address (default 80)")
    p.add_argument("--host", help="hostname served by the proxy (default <name>.localhost)")
    p.add_argument("--no-proxy", action="store_true", help="don't serve it through the proxy (real hostnames, "
                   "its own TLS)")
    p.add_argument("--url", help="URL shown by ls and open")
    p.add_argument("--up", help="start command; {bind} {host} {url} {name} are filled in "
                   "(default './dev up --bind={bind}')")
    p.add_argument("--down", help="stop command (default './dev down')")
    p = sub.add_parser("new", help="create a project (PHP + Apache, MySQL, phpMyAdmin, snapshots) in a folder "
                                   "and register it")
    p.add_argument("name", help="its subdomain: served at <name>.localhost")
    p.add_argument("dir", help="the project folder (created if missing; must not have a compose file, ./dev or docker/)")
    import lpcp_new as new
    p.add_argument("--php", choices=new.PHP_VERSIONS, default=new.DEFAULT_PHP,
                   help=f"PHP version (default {new.DEFAULT_PHP})")
    p.add_argument("--mysql", choices=new.MYSQL_VERSIONS, default=new.DEFAULT_MYSQL,
                   help=f"MySQL version (default {new.DEFAULT_MYSQL})")
    p.add_argument("--no-mysql", action="store_true", help="no database (and so no phpMyAdmin)")
    p.add_argument("--no-phpmyadmin", action="store_true", help="leave out phpMyAdmin")
    p.add_argument("--snapshots", action="store_true",
                   help="add Garage + restic and `./dev snapshot list|save|delete|restore` (files and database)")
    p.add_argument("--docroot", default="public", help="the web root inside the project folder (default public)")
    p.add_argument("--no-register", action="store_true", help="only write the files; don't register it")
    p = sub.add_parser("rm", help="stop and remove a project's containers and unregister it "
                                  "(--destroy: its volumes and images too)")
    p.add_argument("name")
    p.add_argument("--destroy", action="store_true",
                   help="also delete its volumes (databases, snapshots ...) and images; asks first")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask (needed for --destroy without a terminal)")
    p.add_argument("-n", "--dry-run", action="store_true", help="list what it would remove, and stop")
    p = sub.add_parser("proxy", help="control the proxy")
    p.add_argument("action", choices=["up", "down", "reload", "status"])
    sub.add_parser("trust", help="export Caddy's local CA certificate")
    sub.add_parser("doctor", help="check docker, addresses, ports and the registry")
    p = sub.add_parser("ui", help="open the control panel window (needs GTK 3 for Python)")
    p.add_argument("--install", action="store_true", help="add a launcher to the desktop's application menu")
    p.add_argument("--tray", action="store_true", help="start as a tray icon that shows and hides the window "
                   "(Linux Mint's XApp); with --install, also start it at login")
    return ap


COMMANDS = {"up": cmd_up, "down": cmd_down, "restart": cmd_restart, "ls": cmd_ls, "logs": cmd_logs,
            "logview": cmd_logview, "stats": cmd_stats, "open": cmd_open, "add": cmd_add, "new": cmd_new, "rm": cmd_rm, "proxy": cmd_proxy, "trust": cmd_trust,
            "doctor": cmd_doctor}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "ui":
            import lpcp_ui  # GTK is only needed for the panel, which reads the registry itself
            return lpcp_ui.main(args)
        return COMMANDS[args.command](load_registry(), args)
    except LpcpError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
