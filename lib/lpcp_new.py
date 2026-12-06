# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 AntzCode
"""Create a new project from a stack (PHP + Apache, MySQL, phpMyAdmin, snapshots) and register it with lpcp.

`./dev new <name> <dir> ...` and the panel's "New project" form both call create(). It writes:

  compose.yaml              the services, following lpcp's contract: the web port on ${BIND:-127.0.0.1},
                            private ports (MySQL, phpMyAdmin) on ${PRIVATE_BIND:-127.0.0.1}
  docker/                   the web image's Dockerfile, php.ini, Apache's vhost and MySQL's my.cnf; with
                            snapshots, Garage's garage.toml and restic's env and excludes
  dev                       up/down/logs/... with --bind, --lan and --host, launch and config.launchers/logs
  <docroot>/index.php       a start page, only when the web root doesn't exist yet

then registers the project as <name> (served at https://<name>.localhost). Nothing is written unless every
check passes, and no existing file is overwritten. Each service is one entry in SERVICES, so another one
(redis, node, ...) is a new entry. No GUI code; standard library only.
"""
from __future__ import annotations

import re
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import lpcp

# Offered versions, oldest first (each is a published tag: php:<v>-apache, mysql:<v>). Edit here: the command
# line and the form follow (the skill points agents at `./dev new --help`).
PHP_VERSIONS = ("7.4", "8.0", "8.1", "8.2", "8.3", "8.4", "8.5", "8.6")
MYSQL_VERSIONS = ("5.6", "5.7", "8.0", "8.4")
DEFAULT_PHP = "8.4"
DEFAULT_MYSQL = "8.4"
PHPMYADMIN_IMAGE = "phpmyadmin:5"
PHPMYADMIN_PORT = 8080          # on the project's private address, like MySQL's 3306
GARAGE_IMAGE = "dxflrs/garage:v2.4.1"   # snapshots: S3 storage, on the project's network only (no ports)
RESTIC_IMAGE = "restic/restic:0.20.0"   # snapshots: the backup tool, run by ./dev snapshot
EXISTING = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml", "dev", "docker")


@dataclass
class Stack:
    php: str = DEFAULT_PHP
    mysql: str | None = DEFAULT_MYSQL   # None: no database
    phpmyadmin: bool = True
    snapshots: bool = False             # Garage + restic, and ./dev snapshot
    docroot: str = "public"             # the web root, relative to the project folder

    def check(self) -> None:
        if self.php not in PHP_VERSIONS:
            raise lpcp.LpcpError(f"PHP {self.php} isn't offered; choose from {', '.join(PHP_VERSIONS)}")
        if self.mysql is not None and self.mysql not in MYSQL_VERSIONS:
            raise lpcp.LpcpError(f"MySQL {self.mysql} isn't offered; choose from {', '.join(MYSQL_VERSIONS)}")
        if self.phpmyadmin and self.mysql is None:
            raise lpcp.LpcpError("phpMyAdmin needs MySQL")
        root = PurePosixPath(self.docroot)
        if (not self.docroot or root.is_absolute() or ".." in root.parts
                or not re.fullmatch(r"[A-Za-z0-9._/-]+", self.docroot)):
            raise lpcp.LpcpError(f"the web root must be a folder inside the project, such as public, "
                                 f"not {self.docroot!r}")

    def summary(self) -> str:
        parts = [f"PHP {self.php} + Apache"]
        if self.mysql:
            parts.append(f"MySQL {self.mysql}")
        if self.phpmyadmin:
            parts.append("phpMyAdmin")
        if self.snapshots:
            parts.append("snapshots (Garage + restic)")
        return ", ".join(parts)


# --------------------------------------------------------------------------- templates

def render(template: str, **values: str) -> str:
    """Fill @@KEY@@ placeholders (bash, YAML and Apache all use ${...} and {...} themselves)."""
    out = template
    for key, value in values.items():
        out = out.replace(f"@@{key.upper()}@@", value)
    left = re.findall(r"@@[A-Z_]+@@", out)
    if left:
        raise AssertionError(f"unfilled placeholders: {left}")
    return out


WEB_SERVICE = """\
  web:
    build:
      context: ./docker/php
      args:
        PHP_VERSION: "@@PHP@@"
        UID: ${HOST_UID:-1000}        # Apache runs as your user, so it can write to the project folder
        GID: ${HOST_GID:-1000}
    ports:
      - "${BIND:-127.0.0.1}:80:80"
    volumes:
      - ./:/var/www/html
      - ./docker/php/php.ini:/usr/local/etc/php/conf.d/zz-project.ini:ro
      - ./docker/apache/vhost.conf:/etc/apache2/sites-available/000-default.conf:ro
    environment:
      SITE_HOST: ${SITE_HOST:-localhost}
      APP_URL: ${LPCP_URL:-http://${SITE_HOST:-localhost}}
@@DB_ENV@@    healthcheck:
      test: ["CMD", "curl", "-s", "-o", "/dev/null", "http://127.0.0.1/"]
      interval: 2s
      retries: 30
@@DEPENDS@@"""

WEB_DB_ENV = """\
      DB_HOST: db
      DB_PORT: "3306"
      DB_DATABASE: ${DB_DATABASE:-app}
      DB_USERNAME: ${DB_USERNAME:-app}
      DB_PASSWORD: ${DB_PASSWORD:-app}
"""

WEB_DEPENDS = """\
    depends_on:
      db:
        condition: service_healthy
"""

DB_SERVICE = """\
  db:
    image: mysql:@@MYSQL@@
    environment:
      MYSQL_ROOT_PASSWORD: ${DB_ROOT_PASSWORD:-root}     # development only
      MYSQL_DATABASE: ${DB_DATABASE:-app}
      MYSQL_USER: ${DB_USERNAME:-app}
      MYSQL_PASSWORD: ${DB_PASSWORD:-app}
    ports:
      - "${PRIVATE_BIND:-127.0.0.1}:3306:3306"
    volumes:
      - db-data:/var/lib/mysql
      - ./docker/mysql/my.cnf:/etc/mysql/conf.d/project.cnf:ro
    healthcheck:
      test: ["CMD-SHELL", "mysqladmin ping -h 127.0.0.1 -uroot -p\\"$$MYSQL_ROOT_PASSWORD\\" --silent"]
      interval: 3s
      start_period: 60s
      retries: 40
"""

PHPMYADMIN_SERVICE = """\
  phpmyadmin:
    image: @@IMAGE@@
    environment:
      PMA_HOST: db
      PMA_USER: root                                     # logs straight in: development only
      PMA_PASSWORD: ${DB_ROOT_PASSWORD:-root}
      UPLOAD_LIMIT: 256M
    ports:
      - "${PRIVATE_BIND:-127.0.0.1}:@@PORT@@:80"
    depends_on:
      db:
        condition: service_healthy
"""

GARAGE_SERVICE = """\
  garage:                                                # snapshot storage: S3, reachable only by restic
    image: @@IMAGE@@
    volumes:
      - ./docker/garage/garage.toml:/etc/garage.toml:ro
      - garage-meta:/var/lib/garage/meta
      - garage-data:/var/lib/garage/data
    healthcheck:
      test: ["CMD", "/garage", "status"]
      interval: 2s
      retries: 30
"""

RESTIC_SERVICE = """\
  restic:                                                # ./dev snapshot runs it; `up` doesn't start it
    image: @@IMAGE@@
    profiles: ["tools"]
    hostname: @@NAME@@                                   # the snapshots' host
    user: "${HOST_UID:-1000}:${HOST_GID:-1000}"          # restored files stay yours
    env_file: docker/restic/env
    environment:
      HOME: /tmp
    volumes:
      - ./:/project
      - ./docker/restic/excludes:/excludes:ro
      - /etc/localtime:/etc/localtime:ro                 # snapshot times in your time zone
"""

GARAGE_TOML = """\
# Garage: one node, storing this project's snapshots in the volumes garage-meta and garage-data.
# No ports are published: only restic, on the project's network, reaches it. ./dev snapshot sets it up.
metadata_dir = "/var/lib/garage/meta"
data_dir = "/var/lib/garage/data"
db_engine = "sqlite"
replication_factor = 1
rpc_bind_addr = "[::]:3901"
rpc_public_addr = "127.0.0.1:3901"
rpc_secret = "@@RPC_SECRET@@"

[s3_api]
s3_region = "garage"
api_bind_addr = "[::]:3900"
"""

RESTIC_ENV = """\
# restic's settings for ./dev snapshot (read by compose and by ./dev). Made for this project; development only.
# Changing them after the first snapshot loses access to the snapshots already saved.
RESTIC_REPOSITORY=s3:http://garage:3900/snapshots
RESTIC_PASSWORD=@@PASSWORD@@
AWS_ACCESS_KEY_ID=@@KEY_ID@@
AWS_SECRET_ACCESS_KEY=@@SECRET@@
AWS_DEFAULT_REGION=garage
"""

RESTIC_EXCLUDES = """\
# What snapshots leave out of the project folder: restic patterns, one per line. The project folder is
# /project; a pattern without a leading / matches at any depth. Restoring a snapshot leaves these alone too.
/project/.git
"""

COMPOSE = """\
# @@SUMMARY@@, created by LanProjectsControlPanel's `./dev new`.
# - The web port is on ${BIND:-127.0.0.1}: this machine only unless ./dev says otherwise (--bind=IP, or --lan).
#   Private ports (MySQL, phpMyAdmin) are on ${PRIVATE_BIND:-127.0.0.1}: they follow --bind to another loopback
#   address but never onto the network. Port numbers never change.
# - The site's name is ${SITE_HOST:-localhost} (./dev up --host=NAME); behind lpcp's proxy the app's public URL
#   is ${LPCP_URL}, passed on as APP_URL.
name: @@NAME@@

services:
@@SERVICES@@@@VOLUMES@@"""

DOCKERFILE = """\
# The web image: PHP with Apache. The version comes from compose.yaml (build arg PHP_VERSION).
# Add extensions with docker-php-ext-install, or apt-get packages, below; `./dev up` rebuilds.
ARG PHP_VERSION=@@PHP@@
FROM php:${PHP_VERSION}-apache

ARG UID=1000
ARG GID=1000

RUN docker-php-ext-install pdo_mysql mysqli \\
 && a2enmod rewrite headers \\
 && groupmod -o -g "$GID" www-data \\
 && usermod -o -u "$UID" -g "$GID" www-data
"""

PHP_INI = """\
; Development settings, loaded after PHP's own. Edit and `./dev restart` to apply.
display_errors = On
display_startup_errors = On
error_reporting = E_ALL
log_errors = On
memory_limit = 512M
upload_max_filesize = 64M
post_max_size = 64M
max_execution_time = 120
date.timezone = UTC
"""

VHOST = """\
# Apache's site. The project folder is /var/www/html; the web root is @@DOCROOT@@ inside it.
<VirtualHost *:80>
    ServerName ${SITE_HOST}
    DocumentRoot /var/www/html/@@DOCROOT@@

    <Directory /var/www/html/@@DOCROOT@@>
        Options FollowSymLinks
        AllowOverride All
        Require all granted
    </Directory>

    # Behind lpcp's HTTPS proxy: tell PHP the request was https ($_SERVER['HTTPS']).
    SetEnvIf X-Forwarded-Proto "^https$" HTTPS=on

    ErrorLog ${APACHE_LOG_DIR}/error.log
    CustomLog ${APACHE_LOG_DIR}/access.log combined
</VirtualHost>
"""

MY_CNF = """\
# MySQL settings for this project. Edit and `./dev restart` to apply.
[mysqld]
character-set-server = utf8mb4
collation-server = utf8mb4_unicode_ci
"""

INDEX_PHP = """\
<?php
// A start page from LanProjectsControlPanel's `./dev new`: replace it with your app.
$db = 'not configured';
if (getenv('DB_HOST')) {
    try {
        $pdo = new PDO(
            sprintf('mysql:host=%s;port=%s;dbname=%s', getenv('DB_HOST'), getenv('DB_PORT'), getenv('DB_DATABASE')),
            getenv('DB_USERNAME'),
            getenv('DB_PASSWORD')
        );
        $db = 'MySQL ' . $pdo->query('SELECT VERSION()')->fetchColumn();
    } catch (PDOException $e) {
        $db = 'unreachable: ' . $e->getMessage();
    }
}
$h = function ($s) { return htmlspecialchars((string) $s, ENT_QUOTES); };
?><!doctype html>
<meta charset="utf-8">
<title>@@NAME@@</title>
<h1>@@NAME@@</h1>
<ul>
  <li>PHP <?= $h(PHP_VERSION) ?></li>
  <li>Database: <?= $h($db) ?></li>
  <li>URL: <?= $h(getenv('APP_URL')) ?></li>
</ul>
"""

SNAPSHOT_FUNCS = r"""
# ---- snapshots: restic, saving to this project's own Garage (volumes garage-meta and garage-data).
# A snapshot is the project folder (less docker/restic/excludes)@@DB_WHAT@@.
garage_cli() { docker compose exec -T -e RUST_LOG=warn garage /garage "$@"; }
run_opts=()
restic_run() { docker compose --progress quiet run --rm --no-deps -T "${run_opts[@]}" restic "$@"; }
tmp=""
cleanup() { [[ -z "$tmp" ]] || rm -rf "$tmp"; }
trap cleanup EXIT

start_service() {
  local out
  out="$(docker compose up -d --wait "$1" 2>&1)" || { echo "$out" >&2; exit 1; }
}

snapshot_ready() {
  start_service garage
  set -a; source docker/restic/env; set +a
  if ! garage_cli bucket info snapshots >/dev/null 2>&1 || ! garage_cli key info restic >/dev/null 2>&1; then
    echo "setting up snapshot storage (once)" >&2
    if [[ "$(garage_cli layout show 2>/dev/null)" == *"layout version: 0"* ]]; then
      local node
      node="$(garage_cli node id -q)"
      # The capacity only weighs nodes against each other; with one node it limits nothing.
      garage_cli layout assign -z local -c 100G "${node%%@*}" >/dev/null
      garage_cli layout apply --version 1 >/dev/null
    fi
    garage_cli key info restic >/dev/null 2>&1 \
      || garage_cli key import --yes -n restic "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" >/dev/null
    garage_cli bucket info snapshots >/dev/null 2>&1 || garage_cli bucket create snapshots >/dev/null
    garage_cli bucket allow --read --write --owner snapshots --key restic >/dev/null
  fi
  restic_run cat config >/dev/null 2>&1 || restic_run init >/dev/null
}

# Messages are restic tags, which can't hold commas: stored as %2C, shown as commas.
encode_note() { local s=${1//%/%25}; printf '%s' "${s//,/%2C}"; }
decode_notes() { sed 's/%2C/,/g; s/%25/%/g'; }

snapshot_save() {
  local note="${1:-}" rc=0 args=(backup --exclude-file /excludes /project)
  [[ -n "$tmp" ]] || tmp="$(mktemp -d)"
@@DB_DUMP@@  [[ -z "$note" ]] || args+=(--tag "$(encode_note "$note")")
  run_opts=(-v "$tmp/dump:/dump:ro")
  mkdir -p "$tmp/dump"
  restic_run "${args[@]}" || rc=$?
  run_opts=()
  if (( rc == 3 )); then
    echo "warning: some files couldn't be read (see above); the snapshot has the rest" >&2
  elif (( rc != 0 )); then
    exit "$rc"
  fi
}

snapshot_restore() {
  local id="" yes="" answer
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --yes|-y) yes=1; shift ;;
      -*) echo "unknown option: $1" >&2; exit 2 ;;
      *) [[ -z "$id" ]] || snapshot_usage; id="$1"; shift ;;
    esac
  done
  [[ -n "$id" ]] || snapshot_usage
  snapshot_ready
  if [[ "$id" == latest ]]; then
    # Its own ID, so it still names the same snapshot once the current state is saved.
    id="$(restic_run snapshots --json --latest 1 2>/dev/null | grep -o '"short_id":"[0-9a-f]*"' | tail -n 1 \
          | cut -d'"' -f4)" || true
  elif ! restic_run cat snapshot "$id" >/dev/null 2>&1; then
    id=""
  fi
  if [[ -z "$id" ]]; then
    echo "no such snapshot: see ./dev snapshot list" >&2; exit 1
  fi
  if [[ -z "$yes" ]]; then
    if [[ ! -t 0 ]]; then
      echo "restore replaces the project's files@@DB_AND@@ with snapshot $id: add --yes to confirm" >&2; exit 2
    fi
    read -r -p "Replace the project's files@@DB_AND@@ with snapshot $id? The current state is saved as a snapshot first. [y/N] " answer
    [[ "$answer" == [yY]* ]] || { echo "nothing restored"; exit 1; }
  fi
  echo "saving the current state first"
  snapshot_save "Before restoring $id"
  # The restore reads the project folder alone, so the same patterns, less their /project prefix, keep what
  # snapshots leave out (such as .git) from being deleted.
  sed -E 's#^(!?)/project/#\1/#' docker/restic/excludes > "$tmp/restore-excludes"
  run_opts=(-v "$tmp/restore-excludes:/restore-excludes:ro")
  restic_run restore "$id:/project" --target /project --delete --exclude-file /restore-excludes
  run_opts=()
@@DB_RESTORE@@  echo "restored $id"
}

snapshot_usage() {
  echo 'usage: ./dev snapshot list | save ["MESSAGE"] | delete ID... | restore ID [--yes]' >&2
  exit 2
}

cmd_snapshot() {
  local what="${1:-list}"
  shift || true
  case "$what" in
    list|ls)  snapshot_ready; restic_run snapshots --compact "$@" | decode_notes ;;
    save)     if [[ $# -gt 1 ]]; then echo 'quote the message: ./dev snapshot save "Before upgrade to v3.3"' >&2; exit 2; fi
              snapshot_ready; snapshot_save "${1:-}" ;;
    delete|rm) [[ $# -gt 0 ]] || snapshot_usage; snapshot_ready; restic_run forget --prune "$@" ;;
    restore)  snapshot_restore "$@" ;;
    *)        snapshot_usage ;;
  esac
}
"""

SNAPSHOT_DB_DUMP = r"""  start_service db
  mkdir -p "$tmp/dump"
  docker compose exec -T db sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysqldump -uroot --databases "$MYSQL_DATABASE" \
    --add-drop-database --single-transaction --routines --triggers --events' > "$tmp/dump/db.sql"
  args+=(/dump)
"""

SNAPSHOT_DB_RESTORE = r"""  if restic_run dump "$id" /dump/db.sql > "$tmp/restore.sql" 2>/dev/null; then
    start_service db
    docker compose exec -T db sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot' < "$tmp/restore.sql"
  else
    echo "this snapshot has no database: the database is unchanged" >&2
  fi
"""

DEV = r"""#!/usr/bin/env bash
# @@SUMMARY@@. Created by LanProjectsControlPanel's `./dev new`; works without it.
#
#   ./dev up                        ports published on 127.0.0.1: this machine only (always the default)
#   ./dev up --bind=127.0.0.3       the same ports on 127.0.0.3 instead (what lpcp calls)
#   ./dev up --lan                  the web port on every address (0.0.0.0), for phones and tablets
#   ./dev up --host=example.loc     answer to example.loc (combines with the above)
#   ./dev down | restart | build | logs [service] | shell [-c CMD]@@MYSQL_USAGE@@
#   ./dev launch [--app=NAME] [--print]    open the site@@PMA_USAGE@@@@SNAPSHOT_USAGE@@
#   ./dev config.launchers | config.logs   what lpcp's control panel shows for this project
set -euo pipefail
cd "$(dirname "$0")"

cmd="${1:-}"
shift || true

bind="" lan="" host=""
if [[ "$cmd" == up || "$cmd" == restart ]]; then
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --bind=*) bind="${1#--bind=}"; [[ -n "$bind" ]] || { echo "--bind needs an address" >&2; exit 2; }; shift ;;
      --bind)   bind="${2:?--bind needs an address}"; shift 2 ;;
      --host=*) host="${1#--host=}"; [[ -n "$host" ]] || { echo "--host needs a name" >&2; exit 2; }; shift ;;
      --host)   host="${2:?--host needs a name}"; shift 2 ;;
      --lan)    lan=1; shift ;;
      *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
  done
fi
if [[ -n "$bind" && -n "$lan" ]]; then echo "--bind and --lan can't be used together" >&2; exit 2; fi
# Where: 127.0.0.1 unless --bind or --lan says otherwise (compose: "${BIND:-127.0.0.1}:80:80").
if [[ -n "$bind" ]]; then export BIND="$bind"; elif [[ -n "$lan" ]]; then export BIND=0.0.0.0; fi
# Private ports (database, admin tools) follow --bind only to another loopback address, never onto the network.
if [[ "$bind" == 127.* ]]; then export PRIVATE_BIND="$bind"; fi
# Which name: localhost unless --host says otherwise (compose: ${SITE_HOST:-localhost}).
if [[ -n "$host" ]]; then export SITE_HOST="$host"; fi
if [[ ( "$host" == localhost || "$host" == *.localhost ) && -n "$bind" && "$bind" != 127.0.0.1 ]]; then
  echo "--host $host always resolves to 127.0.0.1, so it can't reach $bind: use another name (and a hosts entry)" >&2
  exit 2
fi
# Apache runs as this user inside the container, so files it writes stay yours.
export HOST_UID="${HOST_UID:-$(id -u)}" HOST_GID="${HOST_GID:-$(id -g)}"
# shell and mysql: a terminal when there is one, plain pipes otherwise (./dev mysql < dump.sql).
tty=()
[[ -t 0 ]] || tty=(-T)

# One launcher per line: app|title|class. The first is the default.
launchers() {
  cat <<'EOF'
site|Open the site in the browser|
@@PMA_LAUNCHER@@EOF
}

json_str() { local s=${1//\\/\\\\}; s=${s//\"/\\\"}; printf '"%s"' "$s"; }

config_launchers() {
  local first=1 app title kind
  printf '['
  while IFS='|' read -r app title kind; do
    [[ -n "$app" ]] || continue
    (( first )) || printf ','
    first=0
    printf '{"app":%s,"title":%s' "$(json_str "$app")" "$(json_str "$title")"
    [[ -z "$kind" ]] || printf ',"class":%s' "$(json_str "$kind")"
    printf '}'
  done < <(launchers)
  printf ']\n'
}

config_logs() {
  cat <<'EOF'
[{"id":"containers","title":"All containers","cmd":"docker compose logs -f --tail=200"},
 {"id":"web","title":"Apache and PHP","cmd":"docker compose logs -f --tail=200 web"}@@DB_LOG@@@@GARAGE_LOG@@]
EOF
}

# The private address: lpcp's when it moved the project to another loopback address, else 127.0.0.1.
private_address() {
  if [[ "${LPCP_BIND:-}" == 127.* ]]; then echo "$LPCP_BIND"; else echo 127.0.0.1; fi
}

launcher_url() {
  case "$1" in
    site) echo "${LPCP_URL:-http://${SITE_HOST:-localhost}}/" ;;
@@PMA_URL@@  esac
}

cmd_launch() {
  local want="" print="" app title kind url=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --app=*) want="${1#--app=}"; shift ;;
      --app)   want="${2:?--app needs a name}"; shift 2 ;;
      --print) print=1; shift ;;
      *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
  done
  while IFS='|' read -r app title kind; do
    [[ -n "$app" ]] || continue
    if [[ -z "$want" || "$app" == "$want" ]]; then url="$(launcher_url "$app")"; break; fi
  done < <(launchers)
  if [[ -z "$url" ]]; then
    echo "unknown app '$want'; choose from: $(launchers | cut -d'|' -f1 | paste -sd' ')" >&2; exit 2
  fi
  echo "$url"
  [[ -n "$print" ]] && return 0
  if ! curl -ks -o /dev/null --max-time 3 "$url"; then echo "the project isn't running: ./dev up first" >&2; exit 1; fi
  if command -v xdg-open >/dev/null; then xdg-open "$url" >/dev/null 2>&1 &
  elif command -v open >/dev/null; then open "$url"
  fi
}

@@SNAPSHOT_FUNCS@@
up() {
  docker compose up -d --build --wait
  echo "http://${host:-${bind:-127.0.0.1}}/  (listening on ${BIND:-127.0.0.1})"
@@PMA_UP@@  if [[ -n "$host" && "$host" != localhost && "$host" != *.localhost ]]; then
    echo "needs a hosts entry: ${bind:-127.0.0.1} $host   (in /etc/hosts)"
  fi
}

case "$cmd" in
  up)               up ;;
  down)             docker compose stop ;;
  restart)          docker compose stop; up ;;
  build)            docker compose build --pull ;;
  logs)             exec docker compose logs -f "$@" ;;
  shell)            exec docker compose exec "${tty[@]}" web bash "$@" ;;
@@MYSQL_CMD@@@@SNAPSHOT_CMD@@  launch)           cmd_launch "$@" ;;
  config.launchers) config_launchers ;;
  config.logs)      config_logs ;;
  config.*)         echo "unknown config key: ${cmd#config.}" >&2; exit 2 ;;
  *) echo "usage: ./dev up [--bind=IP | --lan] [--host=NAME] | down | restart | build | logs | shell@@MYSQL_WORD@@@@SNAPSHOT_WORD@@ | launch" >&2
     exit 2 ;;
esac
"""


# --------------------------------------------------------------------------- the services

def plan(name: str, stack: Stack) -> dict[str, str]:
    """Every file to write, by its path relative to the project folder (the web root's index.php excluded)."""
    stack.check()
    db, pma = stack.mysql is not None, stack.phpmyadmin
    services = [render(WEB_SERVICE, php=stack.php, db_env=WEB_DB_ENV if db else "",
                       depends=WEB_DEPENDS if db else "")]
    if db:
        services.append(render(DB_SERVICE, mysql=stack.mysql))
    if pma:
        services.append(render(PHPMYADMIN_SERVICE, image=PHPMYADMIN_IMAGE, port=str(PHPMYADMIN_PORT)))
    snaps = stack.snapshots
    if snaps:
        services.append(render(GARAGE_SERVICE, image=GARAGE_IMAGE))
        services.append(render(RESTIC_SERVICE, image=RESTIC_IMAGE, name=name))
    volumes = (["db-data"] if db else []) + (["garage-meta", "garage-data"] if snaps else [])
    files = {
        "compose.yaml": render(COMPOSE, summary=stack.summary(), name=name, services="\n".join(services),
                               volumes="\nvolumes:\n" + "".join(f"  {v}:\n" for v in volumes) if volumes else ""),
        "docker/php/Dockerfile": render(DOCKERFILE, php=stack.php),
        "docker/php/php.ini": PHP_INI,
        "docker/apache/vhost.conf": render(VHOST, docroot=stack.docroot.strip("/")),
        "dev": render(
            DEV, summary=stack.summary(),
            mysql_usage=" | mysql [-e SQL] (< dump.sql)" if db else "", mysql_word=" | mysql" if db else "",
            mysql_cmd=('  mysql)            exec docker compose exec "${tty[@]}" db sh -c '
                       '\'exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE" "$@"\' mysql "$@" ;;\n')
            if db else "",
            db_log=',\n {"id":"db","title":"MySQL","cmd":"docker compose logs -f --tail=200 db"}' if db else "",
            pma_usage=", or --app=phpmyadmin" if pma else "",
            pma_launcher="phpmyadmin|Open phpMyAdmin|db\n" if pma else "",
            pma_url=f'    phpmyadmin) echo "http://$(private_address):{PHPMYADMIN_PORT}/" ;;\n' if pma else "",
            pma_up=f'  echo "phpMyAdmin: http://${{PRIVATE_BIND:-127.0.0.1}}:{PHPMYADMIN_PORT}/"\n' if pma else "",
            snapshot_usage='\n#   ./dev snapshot list | save ["MESSAGE"] | delete ID... | restore ID [--yes]' if snaps else "",
            snapshot_funcs=render(SNAPSHOT_FUNCS, db_what=" and the database" if db else "",
                                  db_and=" and database" if db else "",
                                  db_dump=SNAPSHOT_DB_DUMP if db else "",
                                  db_restore=SNAPSHOT_DB_RESTORE if db else "") if snaps else "",
            snapshot_cmd='  snapshot)         cmd_snapshot "$@" ;;\n' if snaps else "",
            snapshot_word=" | snapshot" if snaps else "",
            garage_log=(',\n {"id":"garage","title":"Garage (snapshots)",'
                        '"cmd":"docker compose logs -f --tail=200 garage"}') if snaps else ""),
    }
    if db:
        files["docker/mysql/my.cnf"] = MY_CNF
    if snaps:
        files["docker/garage/garage.toml"] = render(GARAGE_TOML, rpc_secret=secrets.token_hex(32))
        files["docker/restic/env"] = render(RESTIC_ENV, password=secrets.token_urlsafe(24),
                                            key_id="GK" + secrets.token_hex(12), secret=secrets.token_hex(32))
        files["docker/restic/excludes"] = RESTIC_EXCLUDES
    return files


def conflicts(directory: Path) -> list[str]:
    """What in the folder would be replaced: a project's compose file, ./dev or docker/ folder."""
    return [n for n in EXISTING if (directory / n).exists() or (directory / n).is_symlink()]


@dataclass
class Created:
    name: str
    directory: Path
    written: list[str]
    url: str
    registered: bool


def create(name: str, directory: str | Path, stack: Stack, register: bool = True) -> Created:
    """Check everything, then write the project's files and register it. Raises LpcpError, writing nothing,
    when the name, the stack or the folder doesn't fit."""
    if not lpcp.NAME_RE.match(name):
        raise lpcp.LpcpError(f"the subdomain '{name}' must be lowercase letters, digits and dashes "
                             f"(it becomes <name>.localhost)")
    stack.check()
    directory = Path(directory).expanduser().resolve()
    if directory.exists() and not directory.is_dir():
        raise lpcp.LpcpError(f"{directory} is a file, not a folder")
    found = conflicts(directory)
    if found:
        raise lpcp.LpcpError(f"{directory} already has {', '.join(found)}: choose an empty folder or a new one")
    reg_text, reg = None, lpcp.Registry()
    if register:
        path = lpcp.registry_path()
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        reg = lpcp.parse_registry(text) if text else lpcp.Registry()
        if name in reg.projects:
            raise lpcp.LpcpError(f"'{name}' is already registered (in {reg.projects[name].dir})")
        reg_text = lpcp.append_project(text, name, str(directory))
        reg = lpcp.parse_registry(reg_text)         # refuse to write anything invalid
    files = plan(name, stack)
    index = Path(stack.docroot.strip("/")) / "index.php"
    if not (directory / stack.docroot).exists():
        files[str(index)] = render(INDEX_PHP, name=name)

    written = []
    for rel, content in files.items():
        target = directory / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "x", encoding="utf-8") as f:     # "x": never overwrite
            f.write(content)
        written.append(rel)
    dev = directory / "dev"
    dev.chmod(dev.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if reg_text is not None:
        lpcp.registry_path().write_text(reg_text, encoding="utf-8")
    settings = reg.settings
    project = reg.projects.get(name) or lpcp.Project(name=name, dir=directory, host=f"{name}.{settings['domain']}")
    return Created(name, directory, written, lpcp.site_url(project, settings), reg_text is not None)


def default_name(directory: str | Path) -> str:
    """A subdomain from a folder's name: 'My Shop_2' -> 'my-shop-2'."""
    slug = re.sub(r"[^a-z0-9]+", "-", Path(directory).name.lower()).strip("-")
    return slug
