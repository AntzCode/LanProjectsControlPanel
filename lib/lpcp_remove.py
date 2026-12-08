# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 AntzCode
"""`./dev rm <name> [--destroy]`: take a project out of lpcp, with its containers, and with --destroy its data.

  ./dev rm shop             stop and remove its containers and networks, then unregister it. Volumes, images
                            and the folder stay: `./dev add` and `./dev up` bring it back with its data.
  ./dev rm shop --destroy   also delete its volumes (databases, snapshots ...) and its images. Asks first.

A project's containers are those compose started from its folder or a folder inside it (the working_dir label,
as the panel counts them), unless that folder belongs to another registered project nested inside this one.
Volumes are only those compose created for the project's compose projects (an `external` volume isn't one);
anonymous volumes go with their containers. Images are the containers' and the compose file's; one another
container still uses is kept. The project's own folder is never touched. Standard library only.
"""
from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import lpcp
import lpcp_monitor as mon

PROJECT_LABEL = "com.docker.compose.project"


@dataclass
class Found:
    id: str
    name: str
    running: bool
    image: str
    compose_project: str


@dataclass
class Plan:
    project: str
    containers: list[Found] = field(default_factory=list)
    networks: list[str] = field(default_factory=list)
    volumes: list[str] = field(default_factory=list)        # only with --destroy
    images: list[str] = field(default_factory=list)         # only with --destroy

    def lines(self, destroy: bool) -> list[str]:
        running = sum(c.running for c in self.containers)
        out = [f"containers: {', '.join(c.name for c in self.containers) or 'none'}"
               + (f" ({running} running: stopped first)" if running else "")]
        if self.networks:
            out.append(f"networks: {', '.join(self.networks)}")
        if destroy:
            out.append(f"volumes (deleted, with their data): {', '.join(self.volumes) or 'none'}")
            out.append(f"images: {', '.join(self.images) or 'none'}")
        return out


def docker(args: list[str], check: bool = True) -> str:
    return lpcp.sh(["docker", *args], check=check, timeout=120).stdout or ""


def owner(workdir: str, projects: dict[str, lpcp.Project]) -> str | None:
    """The registered project a container belongs to: the one with the deepest folder holding its working_dir."""
    best, depth = None, -1
    for p in projects.values():
        try:
            folder = p.dir.resolve()
        except OSError:
            folder = p.dir
        if mon.belongs(workdir, folder) and len(folder.parts) > depth:
            best, depth = p.name, len(folder.parts)
    return best


def parse_ps(output: str, name: str, projects: dict[str, lpcp.Project]) -> list[Found]:
    """Lines of `docker ps -a` in PS_FORMAT, kept when they belong to `name`."""
    out = []
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) == 6 and owner(parts[4], projects) == name:
            out.append(Found(parts[0][:12], parts[1], parts[2] == "running", parts[3], parts[5]))
    return out


PS_FORMAT = ('{{.ID}}\t{{.Names}}\t{{.State}}\t{{.Image}}\t'
             f'{{{{.Label "{mon.LABEL}"}}}}\t{{{{.Label "{PROJECT_LABEL}"}}}}')


def compose_config(folder: Path) -> dict:
    """The project's compose file, every profile included; {} when there is none or it doesn't parse."""
    if not folder.is_dir():
        return {}
    try:
        r = subprocess.run(["docker", "compose", "--profile", "*", "config", "--format", "json"], cwd=folder,
                           capture_output=True, text=True, timeout=30)
        return json.loads(r.stdout) if r.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def config_images(config: dict) -> list[str]:
    """Images the compose file uses: `image:`, or `<project>-<service>` for one it builds without naming it."""
    out = []
    for service, spec in (config.get("services") or {}).items():
        image = spec.get("image") or (f"{config.get('name')}-{service}" if spec.get("build") else None)
        if image and image not in out:
            out.append(image)
    return out


def plan(project: lpcp.Project, projects: dict[str, lpcp.Project], destroy: bool) -> Plan:
    found = Plan(project.name)
    found.containers = parse_ps(docker(["ps", "-a", "--no-trunc", "--format", PS_FORMAT]), project.name, projects)
    config = compose_config(project.dir)
    names = sorted({c.compose_project for c in found.containers if c.compose_project}
                   | ({config["name"]} if config.get("name") else set()))
    for n in names:
        found.networks += docker(["network", "ls", "-q", "--format", "{{.Name}}",
                                  "--filter", f"label={PROJECT_LABEL}={n}"]).split()
        if destroy:
            found.volumes += docker(["volume", "ls", "-q", "--filter", f"label={PROJECT_LABEL}={n}"]).split()
    if destroy:
        for image in [c.image for c in found.containers] + config_images(config):
            if image and image not in found.images:
                found.images.append(image)
    found.networks = sorted(set(found.networks))
    found.volumes = sorted(set(found.volumes))
    return found


def confirm(name: str, destroy: bool, yes: bool) -> bool:
    if not destroy or yes:
        return True
    if not sys.stdin.isatty():
        raise lpcp.LpcpError("--destroy deletes data: add --yes to confirm (there is no terminal to ask)")
    answer = input(f"Delete {name}'s volumes and images for good? [y/N] ")
    return answer.strip().lower().startswith("y")


def execute(found: Plan, destroy: bool) -> list[str]:
    """Stop and remove what the plan found. Returns what couldn't be removed."""
    left = []
    running = [c.id for c in found.containers if c.running]
    if running:
        print(f"stopping {len(running)} container(s) ...")
        docker(["stop", *running], check=False)
    for c in found.containers:
        r = lpcp.sh(["docker", "rm", "-f", *(["-v"] if destroy else []), c.id], check=False)
        print(f"removed container {c.name}" if r.returncode == 0 else f"couldn't remove container {c.name}: "
              f"{(r.stderr or '').strip()}")
        if r.returncode:
            left.append(f"container {c.name}")
    for n in found.networks:
        r = lpcp.sh(["docker", "network", "rm", n], check=False)
        print(f"removed network {n}" if r.returncode == 0 else f"kept network {n}: {(r.stderr or '').strip()}")
        if r.returncode:
            left.append(f"network {n}")
    for v in found.volumes:
        r = lpcp.sh(["docker", "volume", "rm", v], check=False)
        print(f"deleted volume {v}" if r.returncode == 0 else f"kept volume {v}: {(r.stderr or '').strip()}")
        if r.returncode:
            left.append(f"volume {v}")
    for image in found.images:
        r = lpcp.sh(["docker", "image", "rm", image], check=False)
        err = (r.stderr or "").strip()
        if r.returncode == 0:
            print(f"deleted image {image}")
        elif "No such image" in err:
            pass                                            # never pulled or built: nothing to delete
        else:
            print(f"kept image {image}: {'another container uses it' if 'in use' in err or 'conflict' in err else err}")
    return left


def run(reg: lpcp.Registry, name: str, destroy: bool, yes: bool, dry_run: bool) -> int:
    if name not in reg.projects:
        raise lpcp.LpcpError(f"no project named '{name}' (see ./dev ls)")
    project = reg.projects[name]
    found = plan(project, reg.projects, destroy)
    print(f"{name}: {project.dir}" + (" (missing)" if lpcp.missing(project) else ""))
    for line in found.lines(destroy):
        print(f"  {line}")
    if dry_run:
        print("dry run: nothing changed")
        return 0
    if not confirm(name, destroy, yes):
        print("nothing removed")
        return 1
    left = execute(found, destroy)
    if any(item.startswith("container ") for item in left):
        print(f"{name} is still registered: fix the above and run this again", file=sys.stderr)
        return 1
    lpcp.unregister(name)
    try:
        lpcp.sync_proxy(lpcp.load_registry(), lpcp.load_addresses())
    except lpcp.LpcpError as e:
        print(f"proxy: {e}", file=sys.stderr)
    folder = "its folder was already gone" if not project.dir.exists() else f"its folder {project.dir} is untouched"
    print(f"unregistered {name}: {folder}")
    if not destroy:
        print("its volumes and images are kept: `./dev add` and `./dev up` bring it back with its data")
    if left:
        print(f"left behind: {', '.join(left)}", file=sys.stderr)
        return 1
    return 0
