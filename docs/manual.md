# LanProjectsControlPanel manual

The full reference. For the short version, see the [README](../README.md).

A port belongs to an address, not to the whole machine, and Linux gives you a whole range of loopback
addresses (127.0.0.1 to 127.255.255.254). So this tool gives each project its own address and starts it with
`./dev up --bind=<address>`. Every project keeps its usual ports (80, 443, 5432, ...) and none of them collide.
One Caddy proxy on 127.0.0.1 serves them by name:

```
https://nan.localhost   ─┐                          ┌─►  127.0.0.2   nan   (./dev up --bind=127.0.0.2)   :80 :5432
https://blog.localhost  ─┴─►  proxy 127.0.0.1:443  ─┴─►  127.0.0.3   blog  (./dev up --bind=127.0.0.3)   :80 :5432

https://dev.example.com  ───────────────────────────►  192.168.1.20  a project with real hostnames and its
                                                                       own TLS, bound to the LAN address
```

- **No DNS, no hosts file, no sudo.** `*.localhost` always resolves to 127.0.0.1, where the proxy is.
- **Projects stay standalone.** A project only learns `--bind=IP` and ignores it unless it's given, so anyone
  who clones it without this tool runs it exactly as before.
- **Databases don't collide either**, because every port of a project moves to its address.
- **Projects with real hostnames and their own certificates** (for example, ones you test on a phone over the
  LAN) are bound to the LAN address and left out of the proxy. They keep their own TLS and renewal.

Why not label-based proxies (Traefik, caddy-docker-proxy)? They need every project's compose file changed
(labels, a shared external network), which breaks it for anyone who clones it without the proxy, and they don't
help with database ports.

## Requirements

Linux, Docker with Compose, Python 3.11+, `ss`. No packages to install: the tool is the Python standard
library, and Caddy runs as a container. (macOS has only 127.0.0.1 unless an admin adds loopback aliases.)

The optional [control panel](#control-panel) window also needs GTK 3 for Python, which most Linux desktops
already have (Debian/Ubuntu: `python3-gi` and `gir1.2-gtk-3.0`). Its tray icon uses XApp, which Linux Mint has
(`gir1.2-xapp-1.0`); without it, the window works as usual.

## Quick start

```bash
git clone https://github.com/AntzCode/LanProjectsControlPanel.git
cd LanProjectsControlPanel

./dev add nan  ~/Projects/NaNPhone        # registers it in projects.toml (git-ignored)
./dev add st   ~/Projects/ScriptureTips --bind lan --port 443 --no-proxy --url https://dev.scripturetips.com

./dev up            # every registered site; or ./dev up nan st
./dev ls            # address, URL and state of each
./dev down nan      # one site; ./dev down stops all of them (and the proxy)
```

`./dev up` gives each project a free address from 127.0.0.2-127.0.0.99 the first time and remembers it (an
address where anything already listens is skipped, since a project owns its whole address), runs
the project's `./dev up --bind=<address>`, waits until it answers, then starts or reloads the proxy. The proxy
holds 127.0.0.1:80/443 only while a proxied site is running.

A project has to accept `--bind` first. See [Making a project compatible](#making-a-project-compatible).

## Commands

| Command | What it does |
|---|---|
| `./dev up [site...]` | Start sites (all registered when none are named), then update the proxy |
| `./dev down [site...]` | Stop sites (all when none are named). The proxy stops when nothing needs it |
| `./dev restart [site...]` | Stop then start |
| `./dev ls` | Registered sites, their addresses, URLs and whether they are running (`missing` when the folder, or the `./dev` its commands use, is gone) |
| `./dev logs <site>` | Follow a site's logs (runs its `logs` command, default `./dev logs`) |
| `./dev logs <site> --list \| --source ID [-e PATTERN] [-v PATTERN] [-i]` | Its log sources (`./dev config.logs`): list them, or print one, filtered like `grep -E` / `grep -v`, until Ctrl-C |
| `./dev stats <site> [--print]` | Open its [stats window](#stats-window): CPU and memory over the last 5 minutes, its containers and volumes. `--print` prints the same figures as text |
| `./dev logview <site> [--source ID]` | Open its logs in the log viewer window (needs GTK 3 for Python) |
| `./dev open <site> [--app A] [--item I] [--list]` | Open it: runs its `./dev launch [--app=A] [--item=I]`, or opens its URL when it has no launchers. `--item` picks an entry of a menu launcher. `--list` shows its launchers and their menu items |
| `./dev add <name> <dir> [options]` | Register a project: `--bind auto\|lan\|IP`, `--port N`, `--host H`, `--no-proxy`, `--url U`, `--up CMD`, `--down CMD` |
| `./dev new <name> <dir> [options]` | Create a PHP + Apache project in `dir` (MySQL and phpMyAdmin optional) and register it as `<name>`: `--php X.Y`, `--mysql X.Y`, `--no-mysql`, `--no-phpmyadmin`, `--snapshots`, `--docroot DIR`, `--no-register`. See [New projects](#new-projects) |
| `./dev rm <name> [--destroy] [--yes] [--dry-run]` | Stop and remove its containers and networks, then unregister it; volumes, images and the folder stay. `--destroy` also deletes its volumes and images. See [Removing a project](#removing-a-project) |
| `./dev proxy up\|down\|reload\|status` | Control the proxy directly |
| `./dev trust` | Export Caddy's local CA certificate (see HTTPS) |
| `./dev doctor` | Check Docker, the registry, project folders, and anything blocking ports |
| `./dev ui [--tray] [--install]` | Open the control panel window, or with `--tray` put its icon in the panel's tray; `--install` adds it to the application menu (and with `--tray`, starts the icon at login) |

`./dev down <site>` always runs the site's stop command; `./dev down` with no names stops only sites that answer.

## Control panel

`./dev ui` opens a small window (450 px wide): a header for the computer, then one row per registered project:

```
ripzee                                (CPU) (MEM)  [+] [clear]
─────────────────────────────────────────────────────────────────
●  nan                             [open]  (112) (1.4)
● 🧹 crm                                     (3) (0.2)
●  st                       [site] [data]   (40) (3.2)
```

- **The header** shows the computer's name and two gauges: its overall CPU use (0-100% of the whole machine,
  every core counted, unlike the rows) and memory use (RAM in use, as `free` counts it), read from `/proc` at
  each refresh. Each gauge is an arc from 7 o'clock, clockwise over the top, to 5 o'clock, filled as far as
  the use (half full points straight up). Hover over one for the exact percentage.
- **Clear caches**: the button at the end of the header opens a menu of caches, each with what clearing it would
  free, measured when the menu opens:

  | item | runs | deletes |
  |---|---|---|
  | docker build prune | `docker builder prune -a -f` | all build cache no running build uses |
  | docker image prune | `docker image prune -f` | dangling images (untagged, used by no container) |
  | npm cache clean | `npm cache clean --force` | npm's download cache (`<npm cache>/_cacache`) |
  | pip cache purge | `pip3 cache purge` | pip's download and wheel cache |

  Choosing one asks "Are you sure?" with the command, what it deletes and its size; Cancel is the default.
  The command runs in the background, one at a time, and a desktop notification says how much it freed. Each run
  is logged to `.state/logs/caches.log`. A tool that isn't installed shows as "not installed" and can't be chosen.

- **New project**: the `+` button in the header opens a form for [`./dev new`](#new-projects): a folder
  (the chooser can create one), the subdomain (filled in from the folder's name), the PHP version, the MySQL
  version or none, phpMyAdmin, snapshots (off by default), the web root, and whether to start it. Create writes the files, registers the
  project, and its row appears (and starts, if ticked). A problem (a taken name, a folder that already has a
  project) shows in the form, and nothing is written.

- **The dot** is green when the project's web port is published and answers, red when its last start from the
  panel failed (or the port is published but nothing answers), and translucent black when it's stopped. A
  container on the host network publishes no ports, so its web port is checked on the project's address.
  Click it to start or stop the project: the panel runs `./dev up <name>` or `./dev down <name>`, one at a time,
  and the dot pulses meanwhile. Hover over the name for the reason, URL and address; click it for the project's
  [stats window](#stats-window).
- **A missing project** (its folder was removed, or the `./dev` its start and stop commands use is gone) has
  a bin button in place of its dot, its name struck through, and no launchers; hover over the name for the
  reason. The bin button removes it from `projects.toml` (and forgets its address) after an "Are you
  sure?" prompt. No files or containers are deleted (`./dev rm <name>` also removes its containers); the prompt says if any of its
  containers still run.
- **Uncommitted changes**: an amber broom beside the dot, pushing the name right, while git has changes not
  committed in the project's folder: staged, not staged, or new files git doesn't track yet (ignored files don't count). Hover over it for
  how many files, and of which kind. A project in a subfolder of a repository counts only its own folder's
  changes; one that isn't in a repository never shows it. git is asked at most every 10 seconds, with
  `--no-optional-locks`, so it never holds the index lock while you work.
- **CPU and memory** are two gauges like the header's, summed over the project's running containers as
  `docker stats` reports them, and refresh every few seconds. A gauge's arc is the project's share of what all
  running LPCP projects use together: of three busy projects, the busiest has the longest arc, however much of
  the computer they use. Inside each gauge is the project's own figure, without its unit: CPU in whole percent of
  one core (so 112 is a little over one core), memory in GB to a tenth (whole GB from 100). Hover over a gauge
  for the same with units and its share. A project with nothing running shows empty gauges. A project's containers are the ones compose
  started from its folder (or a folder inside it), so a stopped project can still show usage (its test
  containers, for example).
- **Launchers**: round icons between the name and the CPU/memory gauges, one per launcher the project lists
  with `./dev config.launchers` (a JSON list of `{"app": ..., "title": ..., "class": ...}`, the default first;
  see the skill in `skills/lpcp-docker-projects`). The icon's color and glyph show what it opens, so you can
  tell them apart before reading the tooltip (the launcher's title):

  | class | icon | opens |
  |---|---|---|
  | `web` (default) | blue globe | the site itself in the browser |
  | `mail` | orange envelope | a mail catcher or webmail |
  | `db` | purple cylinder | a database or data browser |
  | `logs` | teal lines | logs, docs, anything you read |
  | `config` | amber gear | settings or an admin area |
  | `tool` | grey wrench | anything else, such as a shell or a dev tool |

  A class this version doesn't know is drawn as a tool. A click runs `./dev open <name> --app <app>`, which runs
  the project's `./dev launch --app=<app>` with the `LPCP_*` variables set. A project without launchers gets one
  `web` icon for its URL. The icons work while the project runs (dimmed otherwise) and are right-aligned, so
  every row's last icon sits against the CPU figure. The list is read again when the project's `./dev` changes; `./dev open <name> --list`
  shows each launcher's class.

  A launcher with `"type": "menu"` and `"items": [{"id": ..., "title": ...}]` is a menu button (a small
  triangle marks its icon): a click lists the items, and the chosen one runs `./dev open <name> --app <app>
  --item <id>`, which runs the project's `./dev launch --app=<app> --item=<id>`. Item ids are lowercase letters,
  digits, dots, dashes and underscores. A version without menus draws it as a plain button that runs
  `./dev launch --app=<app>`, so the project should open something sensible without `--item`.
- **Logs icon**: a project that lists log sources with `./dev config.logs` gets one more teal icon after its
  launchers, which opens the log viewer (below). It works while the project is stopped, since log files can
  still be read.
- The window has no status bar. The dot shows how a start or stop went (red if it failed), and a failed start,
  stop or launch is also sent as a desktop notification. A note appears under the list only when the panel
  can't read the projects at all (docker unreachable, a broken `projects.toml`), and goes away when it can. Each
  start/stop is logged to `.state/logs/<name>.log` (in this repo's folder, next to `projects.toml`; git-ignored).
- Edits to `projects.toml` show up without restarting the panel. Closing the window leaves every project as it is.
  Opening it again while it's open brings the existing window to the front, or minimizes it if it's already in
  front (hides it, in tray mode).
- **Launched from a panel**, the window opens (or moves, if it's already open) just beside the panel, centered
  under the launcher icon: the pointer is on the icon when you click it, and it's outside the screen's work area.
  Launched from a menu or a terminal, it stays where the window manager puts it. On a monitor whose work area GTK
  doesn't know (any but the primary one, on X11), a launch within 64 px of an edge counts as a panel click; top and
  bottom win in a corner.

### Stats window

`./dev stats <site>` (or a click on a project's name in the panel) opens one window for the project's stack:

- **CPU and Memory**, side by side: a line chart each of the last 5 minutes, sampled every second, with the latest value
  beside the title. They add up every running container of the project, in the panel's units (CPU in percent of
  one core, memory in GB of 10^9 bytes). Hover over a chart for the value at that second. A second with
  nothing running is a gap in the line, not a zero. The vertical scale starts at 10% and 100 MB, so idle noise
  doesn't rescale it.
- **Uptime**: how many of its containers run, and how long the stack has been up (since its longest-running
  container started).
- **Containers**: each one with its technology (for example "PHP 8.4.28 + Apache", "MySQL 8.4.13", read from its
  image and the versions the image records), its uptime (or how long ago it exited, and its exit code), and its
  CPU and memory. A container is the project's the way the panel counts it: compose started it from the
  project's folder, or a folder inside it. When two of them share a service name (two compose projects in one
  folder), each is listed by its container name.
- **Volumes and folders**, under the charts: one bar of the space they take in all, split into a coloured
  block per volume or folder (its share printed inside when it fits), and a key below it: each one's colour,
  where its containers mount it, its size, and its share when the bar has no room to print it. Hover over a
  block for its name, size and share. A volume keeps its colour while sizes change. Past eight, the smallest
  fold into one grey "Other" block. Volumes are measured with `docker system df -v` and folders with `du`, when
  the window opens and then every minute; one that's still being measured, or can't all be read (`?`), is in
  the key but not the bar.

The figures come from one streamed `docker stats`, which ends when the window closes. Each project has one
window: opening it again brings it forward. Esc or Ctrl+W closes it. `./dev stats <site> --print` samples for
3 seconds and prints the same figures as text.

### Log viewer

`./dev logview <site>` (or the logs icon) opens one window for a project's logs, whatever they are: a streaming
command such as `docker compose logs -f`, or a file. The project lists them with `./dev config.logs` (a JSON list
of `{"id": ..., "title": ..., "cmd": ...}` or `"file": ...`; see the skill in `skills/lpcp-docker-projects`).

- **Source**: pick between the project's logs. A file shows its last 500 lines then follows it (`tail -F`).
- **Filter**: show only lines matching a regular expression, and hide lines matching another (`grep -E` and
  `grep -v`). "Match case" applies to both and to find. A bad expression is flagged and the last good filter stays.
- **Find** (Ctrl+F): highlights every match in the lines shown; Enter or F3 next, Shift+F3 previous.
- **Pause** (Ctrl+P): freezes the display while the log keeps collecting; resuming shows what arrived.
- **Follow**: keeps the newest line in view. Scrolling up stops it; scrolling back to the end resumes it.
- Errors are red and warnings amber. **Wrap**, **Clear** (the window only), **Copy** and **Save…** (the lines
  shown) are in the toolbar.
- The window keeps the newest 20,000 lines. Closing it (or killing it) ends the source's processes. Each project
  has one window: opening it again brings it forward.

The same sources work on the command line: `./dev logs <site> --list`, and `./dev logs <site> --source ID -e
PATTERN -v PATTERN -i` prints one, filtered, until Ctrl-C.

### Tray icon (Linux Mint)

`./dev ui --tray` puts an LPCP icon in the panel's tray (the XApp Status Applet, on Mint's panels by default)
and keeps the window hidden until you need it:

- **Left click** shows the window dropping from the icon, like a menu, and hides it again when it's in front.
  The tray reports the icon's exact position and which side the panel is on, so this is exact on every monitor.
- **Right click**: Open, or Quit LPCP (quits the panel; projects keep running).
- **Panic: Ctrl+Alt+left click** kills the registered project using the most CPU, for when the machine suddenly
  struggles. It measures CPU fresh (about 2 seconds), then `docker kill`s that project's containers: no graceful
  stop, so it works under load. The containers are stopped, not removed, so `./dev up <name>` brings it back. It
  kills nothing if no project uses 5% CPU or more, and never touches containers outside the registry. The window
  stays as it is; the result appears as a desktop notification, and every panic
  is logged to `.state/logs/panic.log` (and the killed project's own log). Tray only.
- Closing the window hides it; the icon stays. While it's hidden the panel doesn't call docker at all.
- `./dev ui --tray --install` adds the menu launcher and starts the icon at login
  (`~/.config/autostart/lpcp.desktop`). A plain `./dev ui --install` removes that autostart entry again.
- With no XApp tray (another desktop, or the applet removed), `--tray` says so and opens the window instead.

### Launcher

To launch it from the desktop without the tray, run `./dev ui --install` once. It writes `~/.local/share/applications/lpcp.desktop`
(with this repo's path), which puts **LPCP** in the application menu under Programming. On MATE, right-click it
there and choose **Add this launcher to panel**. Run `--install` again if you move the repo.

`projects.toml` lives in the repo folder and is not committed (it holds this machine's paths).
`./dev add` writes it; you can also edit it. [`projects.example.toml`](../projects.example.toml) shows every option:

```toml
[settings]                                     # all optional, defaults shown
domain = "localhost"                           # proxied sites are <name>.localhost
https = true                                   # Caddy's local CA; false = plain http
http_port = 80
https_port = 443
bind = "127.0.0.1"                             # the proxy's own address
address_range = ["127.0.0.2", "127.0.0.99"]
wait = 60                                      # seconds to wait for a started project to answer

[projects.nan]
dir = "~/Projects/NaNPhone"
# bind  = "auto"                  # auto (assigned once, remembered in .state/), "lan", or an IP
# port  = 80                      # its web port on that address: what the proxy forwards to
# host  = "nan.localhost"
# proxy = true
# url   = "..."                   # shown by ls/open instead of the derived URL
# up    = "./dev up --bind={bind}"  # {bind} {host} {url} {name} are filled in
# down  = "./dev down"
# logs  = "./dev logs"
```

`bind = "lan"` uses this machine's LAN address (the source address of its default route), looked up each time,
so it follows DHCP changes. When it starts a project, `./dev` also sets `LPCP_PROJECT`, `LPCP_BIND`, `LPCP_HOST`
and `LPCP_URL` in the project's environment, so an app can build absolute URLs and CORS origins from `LPCP_URL`.

## New projects

`./dev new <name> <dir>` (or the panel's `+` button) creates a project that already follows the contract
below, and registers it as `<name>`, served at `https://<name>.localhost`:

```bash
./dev new shop ~/Projects/shop --php 7.4 --mysql 5.7     # PHP + Apache, MySQL, phpMyAdmin
./dev new site ~/Projects/site --no-mysql                # PHP + Apache only
./dev new blog ~/Projects/blog --snapshots               # and ./dev snapshot (Garage + restic)
./dev up shop
```

| Service | Versions | Ports |
|---|---|---|
| PHP + Apache (`web`, built from `php:<v>-apache`) | 7.4, 8.0 to 8.6 (default 8.4) | 80 on the project's address |
| MySQL (`db`) | 5.6, 5.7, 8.0, 8.4 (default 8.4), or none | 3306 on its private address |
| phpMyAdmin (`phpmyadmin`, logged in as root) | `phpmyadmin:5` | 8080 on its private address |
| Snapshots, off by default (`garage`, and `restic` run by `./dev snapshot`) | `dxflrs/garage:v2.4.1`, `restic/restic:0.20.0` | none |

It writes `compose.yaml`, a `docker/` folder (the web image's `Dockerfile`, `php.ini`, Apache's `vhost.conf`,
MySQL's `my.cnf`), a `./dev` (`up`, `down`, `restart`, `build`, `logs`, `shell`, `mysql`, `launch`, `config.launchers`,
`config.logs`) and, if the web root (`--docroot`, default `public`) doesn't exist, a start page that shows the
PHP and MySQL versions. Apache runs as your user, so files the app writes stay yours; it sets `HTTPS=on` behind the
proxy. The app gets `APP_URL` and `DB_HOST`, `DB_PORT`, `DB_DATABASE`, `DB_USERNAME`, `DB_PASSWORD` (development
defaults `app`, root password `root`; override any with `DB_*` in a `.env` beside `compose.yaml`). The panel
shows a site launcher, a phpMyAdmin launcher and log sources for the containers.

### Snapshots

With `--snapshots` (the form's "Snapshots" box), the project gets Garage (S3 storage, in its own volumes
`garage-meta` and `garage-data`, reachable only on the project's network) and restic, which saves snapshots
there:

```bash
./dev snapshot save "Before upgrade to v3.3"   # the project folder and the database (a mysqldump)
./dev snapshot list                            # ID, time, message, size
./dev snapshot restore 1fb12ac9                # or latest; asks first (--yes to skip), and saves the current state first
./dev snapshot delete 1fb12ac9 [ID...]         # and frees their space
```

A snapshot holds the project folder less `docker/restic/excludes` (`.git` by default), plus the app's database
when there is one. Restoring puts the folder back as it was, deleting files added since (but not what the
excludes leave out), and replaces the database with the snapshot's. Before it does, it saves the current state
as "Before restoring ID", so a restore can itself be undone. The first snapshot command sets up Garage's
layout, key and bucket and restic's repository; each command starts Garage (and, to save, MySQL) if they
aren't running. The keys and the restic password are made for each project in `docker/restic/env`.
Snapshots live in the project's docker volumes: `docker compose down -v` deletes them with the database.
Messages are restic tags; a comma is stored as `%2C` and shown as a comma.

It refuses, writing nothing, when the name is taken or the folder already has a compose file, `dev` or
`docker/`, and it never overwrites a file. The versions offered are in `lib/lpcp_new.py` (`PHP_VERSIONS`,
`MYSQL_VERSIONS`); more services (redis, node, ...) are new entries there. The
[`lpcp-new-project`](../skills/lpcp-new-project/SKILL.md) skill teaches a coding agent to use it.

## Removing a project

```bash
./dev rm shop --dry-run        # what it would remove
./dev rm shop                  # stop and remove its containers and networks, then unregister it
./dev rm shop --destroy        # and delete its volumes (databases, snapshots ...) and images; asks first
```

A project's containers are the ones compose started from its folder or a folder inside it (as the panel counts
them), except those of another registered project nested inside it. They work even when the folder is gone.
Running containers are stopped first (`docker stop`, so databases shut down cleanly), then removed with their
compose networks. Without `--destroy`, the volumes and images stay: `./dev add` and `./dev up` bring the
project back with its data.

`--destroy` also deletes:

- the volumes compose created for the project (labeled with its compose project). An `external` volume isn't
  one, and anonymous volumes go with their containers;
- its images: the containers' and the compose file's, built or pulled. Docker keeps an image another container
  still uses, and `rm` says so. One that no container uses is deleted even if another project's compose file
  names it, and is pulled again when that project starts.

It asks before deleting; `--yes` skips the question, and is needed when there's no terminal. The project's folder is
never touched. If a container can't be removed, the project stays registered so the command can be run again.
Afterwards the proxy drops its route.

## Making a project compatible

The contract is small, and a project that follows it still runs on its own without this tool:

1. **Plain `./dev up` publishes on 127.0.0.1**: this machine only, always. In compose, every published port is
   `"${BIND:-127.0.0.1}:<port>:<port>"`. Keep the port numbers; never publish a port without an address
   (`"80:80"` means every address).
2. `./dev up --bind=IP` (also `--bind IP`) publishes the same ports on IP instead. This is what lpcp calls.
3. `./dev up --lan` publishes on every address (0.0.0.0), for phones and tablets. It's the only way to get
   0.0.0.0. `--bind` and `--lan` together is an error.
4. `./dev up --host=NAME` (also `--host NAME`) makes the project answer to NAME: its web server's site name,
   base URL, allowed hosts and certificate. It combines with any of the above. `./dev up --host phuppi.loc` is
   reachable at `http://phuppi.loc` once `/etc/hosts` has `127.0.0.1 phuppi.loc` (or the `--bind` address).
   `*.localhost` names need no entry.
5. `./dev down` stops it (and `./dev logs` follows its logs, optionally). `./dev config.logs` lists its log
   files and streams for the log viewer, optionally.
6. Optional: read `LPCP_URL` as the app's public URL when it is set.
7. **The registered port is the front door.** lpcp's proxy sends `https://<name>.localhost` to the one port the
   project is registered with (`--port`, default 80), so that port must route every path the browser uses: the
   app, object storage (presigned URLs point at the site's own address), API paths, websockets. A port that
   serves only the app's container loses the routes a reverse proxy in front of it handles (uploads return 200
   but store nothing). If the project has a router (Caddy, nginx), it should own that port over plain HTTP, with
   the same routes as its HTTPS site, trusting the proxy's `X-Forwarded-Proto` and `X-Forwarded-Host` so URLs
   the app builds are `https://`. A project that can't do this registers with `--port 443 --no-proxy` instead
   and its own certificate must be trusted.

If a project published ports on every address before, plain `./dev up` becomes this-machine-only, and
`./dev up --lan` gives the old network access. If it accepts `--host`, register it with
`--up './dev up --bind={bind} --host={host}'`, so it answers to its `<name>.localhost` name behind the proxy.

[`examples/dev`](../examples/dev) and [`examples/compose.yaml`](../examples/compose.yaml) are a complete, runnable reference (a web server and a postgres).
A project with no `./dev` can be registered with a custom command:
`./dev add blog ~/blog --up 'BIND={bind} docker compose up -d --wait' --down 'docker compose stop'`.

A project bound to a network address (`bind = "lan"`) is reachable from the LAN. Keep its private ports
(database, internal API) on a loopback address rather than following `--bind`; ScriptureTips, for example, keeps
them on 127.0.0.1 or moves them with its own `--local-bind`.

### Agent skills

[`skills/lpcp-docker-projects/SKILL.md`](../skills/lpcp-docker-projects/SKILL.md) teaches a coding agent (Claude Code) how to make a project
compatible, step by step, and how to check it did not break standalone use.
[`skills/lpcp-new-project/SKILL.md`](../skills/lpcp-new-project/SKILL.md) teaches it to create a new project
with `./dev new`. Install them once per developer, after cloning:

```bash
# symlinks (stay current with the repo; the new-project skill finds lpcp through its link)
ln -s "$PWD/skills/lpcp-docker-projects" ~/.claude/skills/lpcp-docker-projects
ln -s "$PWD/skills/lpcp-new-project" ~/.claude/skills/lpcp-new-project
```

## HTTPS

Proxied sites use HTTPS with certificates from Caddy's own local CA, which your browser doesn't trust until you
tell it to. `./dev trust` exports the CA certificate (`.state/lpcp-root.crt`):

```bash
curl --cacert .state/lpcp-root.crt https://nan.localhost      # verified, no system changes
```

Trusting it in a browser or OS is a one-time import of that file, which differs by browser and OS (Firefox and
Chrome on Linux keep their own stores). Set `https = false` in `[settings]` for plain `http://` sites.
The CA persists in the `lpcp-caddy-data` Docker volume across restarts. Projects with `proxy = false` handle
their own TLS.

## Limits

- **Anything listening on 0.0.0.0 blocks everyone.** A service on every address (a project started with
  `--lan`, for example) holds that port on 127.0.0.2, 127.0.0.3 and the LAN address too. `./dev up` refuses and
  names it; `./dev doctor` lists them. Restart it with `--bind` instead.
- **The proxy needs 127.0.0.1:80 and :443.** If something holds them, `./dev up` says what, still starts your
  projects, and prints their direct addresses. Or set `http_port`/`https_port` in `[settings]` (then Caddy's
  plain-HTTP redirect points at the default HTTPS port; use the `https://` URL that `./dev ls` shows).
- **`*.localhost` only works on this machine.** Other devices can't resolve it. For phones and tablets, bind the
  project to the LAN address and give it real hostnames with public DNS, as ScriptureTips does.
- **Linux-first.** macOS has only 127.0.0.1 without admin rights.
- "Running" means something answers on the project's address and web port.
- The proxy container runs with host networking so it can reach every 127.0.0.N.

## Tests

```bash
python3 -m unittest discover -s tests
```

Covers the registry, address assignment, command templating, URLs, Caddyfile generation, the stats window's
figures (docker's streamed stats, timestamps, technology labels, volumes, uptimes, gaps), `./dev new` (the
files it writes and the generated `./dev`'s config keys, options and snapshot checks), `./dev rm` (which
containers, networks, volumes and images belong to a project, nesting, confirmation), and the control panel's logic (reading docker's output, project states, the launcher, log sources and streams). Docker, GTK and a
display are not needed. The log viewer window has its own tests (`tests/test_logview.py`), which need GTK and
a display and are skipped without them; on a virtual display:
`xvfb-run -a dbus-run-session -- python3 -m unittest tests.test_logview`.

Verified by hand on Docker 29 / Compose 5 (2026-11-17), alongside a running ScriptureTips stack:
- Two copies of `examples/` ran together on 127.0.0.2 and 127.0.0.3. Each published the same web port and
  5432, while ScriptureTips held 127.0.0.1:5432.
- Both answered through the proxy at `p1.localhost` and `p2.localhost` over HTTPS, verified against the exported
  CA, and both databases accepted connections.
- `./dev down p1` removed only p1's route. A restarted project kept its address. `./dev down` removed the proxy.
- With ScriptureTips started with `--lan` (0.0.0.0), `./dev up` refused and named its container.
- ScriptureTips' own `./dev up --bind=192.168.88.10` was verified in its repo (Let's Encrypt certificates, e2e
  tests).

- The control panel ran under MATE's window manager (marco) on a virtual display, started from its launcher's
  command line with no terminal. Real mouse clicks started and stopped two projects. A click while busy was
  ignored. A blocked start turned red with the reason, and clicking it again started the project once unblocked.
  Closing the window left the projects running, and a second launch raised the first window. The window is listed
  as a normal 450 px window with a title bar and close button. With a stand-in dock window as the panel, each
  launch put the window against a top or bottom panel, centered on the pointer and kept on screen.
- Tray mode ran natively on a private D-Bus session with a stand-in for Mint's tray applet, sending the
  applet's own ButtonPress/ButtonRelease calls. It started hidden, made no docker calls while hidden, and
  dropped from the icon's position (clamped at the screen edge). A second click hid it, the close button hid it
  without quitting, a menu launch handed over and toggled it, and Quit LPCP ended it. Without a tray host it
  fell back to the window.
- Panic: with one scratch project spinning a CPU core and one idle, Ctrl+Alt (held through the X server) plus a
  tray click killed only the busy one, kept the window hidden, sent the notification and logged it. A second
  panic killed nothing and said why. Marco passes Ctrl+Alt clicks through to a panel (tested with a dock window).

- `./dev new` (2026-12-05): PHP 7.4 + MySQL 5.6 started standalone with `--bind`, `--host` and `--lan` (the web
  port on 0.0.0.0, MySQL and phpMyAdmin still on 127.0.0.1), PHP 8.5 + MySQL 8.0 with plain `./dev up`, and
  PHP 8.6 + MySQL 8.4 through lpcp and its proxy. Every start page reached its database, phpMyAdmin answered on
  the private address, a file written by PHP belonged to the user, PHP saw `HTTPS=on` through the proxy, and
  `./dev mysql` ran SQL from `-e` and from a pipe. The panel's form, driven on a virtual display, refused a
  missing folder, wrote the chosen versions, left out MySQL and phpMyAdmin for "No database", registered the
  project, and started it when asked.

- Snapshots (2026-12-06): on a PHP 8.3 + MySQL 8.0 project, `./dev snapshot save` with a message holding a
  comma, then changed files, a changed row and a new table; `restore` brought back the files, deleted the new
  one, kept `.git`, and put the row back and the new table away, after saving the current state. `latest`
  resolved to the snapshot it named before that save. Without a terminal, `restore` refused without `--yes`.
  `delete` removed a snapshot. A project with no database saved and restored its files alone, and snapshot
  commands started Garage on a stopped project.

- `./dev rm` (2026-12-08): on a scratch registry, a running PHP + MySQL + phpMyAdmin + snapshots project with a
  second project nested in its folder. `--dry-run` listed the first one's 4 containers, its network, and with
  `--destroy`, its 3 volumes and 5 images, leaving out the nested project's container. Without a terminal,
  `--destroy` refused without `--yes`. With it, it stopped and removed the containers, the network and the
  volumes, deleted the built image and restic's, and kept MySQL's, phpMyAdmin's and Garage's (other projects'
  containers use them). Then it unregistered the project and left its folder. A plain `rm` of the nested project,
  after its folder was moved away, still found and removed its running container and network, and kept its image.

- Stats window (2026-12-05): a `./dev new` project on 127.0.0.93 with a PHP busy loop showed about 100% CPU;
  the stack's total equalled the sum of its containers, and both agreed with `docker stats --no-stream`. Through
  `./dev down` and `./dev up` with the window open it showed a gap, then the new containers. A never-started
  project showed no containers and empty charts. Closing the window left no `docker stats` behind. A click on a
  name in the panel opened it. On a 29-container stack (two compose projects in one folder), `--print` named
  every container's technology and measured 13 volumes and folders in about 7 seconds.

Not tested: browsers, phones, OSes other than Linux, trusting the CA system-wide, the panel on a real MATE
panel and window list.

## License

Copyright (C) 2026 AntzCode. Licensed under the
[GNU Affero General Public License v3.0](../LICENSE) (`AGPL-3.0-only`).
