---
name: lpcp-new-project
description: Create a new local docker project (a LAMP stack of PHP + Apache, MySQL and phpMyAdmin) with LanProjectsControlPanel's `./dev new` and register it with the control panel, so it runs at https://<name>.localhost next to the user's other projects. Use when asked to start, scaffold or set up a new PHP, LAMP, Apache, MySQL or phpMyAdmin project, a new docker compose stack for a website, or a new project for lpcp / the LAN projects control panel.
---

# Creating a new project with LanProjectsControlPanel (lpcp)

lpcp runs many docker projects at once, each on its own loopback address, behind one proxy that serves
`https://<name>.localhost`. `./dev new` (in the lpcp repo) creates a project that already follows lpcp's
contract, and registers it. Don't hand-write the files: run the command, then build on what it creates.

## Find lpcp

The command runs from the lpcp repo. This skill is usually a symlink into it, so:

```bash
LPCP="$(cd "$(dirname "$(readlink -f ~/.claude/skills/lpcp-new-project/SKILL.md)")/../.." && pwd)"
test -x "$LPCP/dev" && "$LPCP/dev" new --help
```

If that fails (the skill was copied, not linked), ask the user where the LanProjectsControlPanel repo is.

## Decide, then ask what's missing

| Choice | Option | Default |
|---|---|---|
| Subdomain: the project's name in lpcp, served at `<name>.localhost` | `name` (lowercase letters, digits, dashes) | none: ask, or derive from the folder name |
| Folder: created if missing | `dir` | none: ask |
| PHP version | `--php X.Y` | shown by `--help` |
| MySQL version, or none | `--mysql X.Y` / `--no-mysql` | shown by `--help` |
| phpMyAdmin | on with MySQL; `--no-phpmyadmin` | on |
| Snapshots (Garage + restic, `./dev snapshot`) | `--snapshots` | off: add only when asked for snapshots or backups |
| Web root inside the folder | `--docroot public` | `public` |
| Only write files, don't register | `--no-register` | registers |

The offered versions are the `choices` in `./dev new --help`; never pass another. If the user wants a version
that isn't offered, say so and offer the nearest one. Ask only for what the request doesn't say (usually the
folder and the subdomain). Check the subdomain isn't taken with `"$LPCP/dev" ls`.

## Run it

```bash
"$LPCP/dev" new shop ~/Projects/shop --php 8.3 --mysql 8.0
```

It refuses, writing nothing, if the folder already has a compose file, `dev` or `docker/`, or the name is
registered. Report the error to the user; don't delete or move their files to get past it. It never
overwrites a file: an existing web root keeps its `index.php`.

It writes:

| File | What it is |
|---|---|
| `compose.yaml` | `web` (built from `docker/php`), `db` (mysql), `phpmyadmin`. Compose project `name:` is the subdomain |
| `docker/php/Dockerfile` | `php:<v>-apache` + `pdo_mysql`, `mysqli`, `mod_rewrite`; Apache runs as the user's uid |
| `docker/php/php.ini` | development PHP settings, mounted |
| `docker/apache/vhost.conf` | the site: DocumentRoot is the web root; `HTTPS=on` behind lpcp's proxy |
| `docker/mysql/my.cnf` | utf8mb4 defaults, mounted |
| `docker/garage/garage.toml`, `docker/restic/env`, `docker/restic/excludes` | with `--snapshots`: Garage's config, restic's repository, password and keys (made per project), and what snapshots leave out (`.git`) |
| `dev` | `up [--bind=IP\|--lan] [--host=NAME]`, `down`, `restart`, `build`, `logs`, `shell`, `mysql`, `launch`, `config.launchers`, `config.logs`; with `--snapshots`, `snapshot list\|save\|delete\|restore` |
| `<docroot>/index.php` | a start page showing PHP and MySQL versions (only if the web root didn't exist) |

Ports: web `80` on the project's address; MySQL `3306` and phpMyAdmin `8080` on its private address
(127.0.0.1 standalone, the lpcp address under lpcp, never the LAN). The app gets `APP_URL`, `DB_HOST=db`,
`DB_PORT`, `DB_DATABASE`, `DB_USERNAME`, `DB_PASSWORD` (defaults `app`/`app`/`app`, root password `root`:
development only; override with `DB_*` variables in a `.env` next to `compose.yaml`).

## Start and check it

The first start builds the image and pulls MySQL (a minute or more).

```bash
"$LPCP/dev" up shop                                  # from lpcp: its own address, behind the proxy
curl -sk https://shop.localhost/ | grep -E 'PHP|MySQL'   # the start page: both versions, no "unreachable"
"$LPCP/dev" open shop --list                         # launchers: site, phpmyadmin
```

Starting it standalone also works: `cd ~/Projects/shop && ./dev up` (then `http://localhost/` and
`http://127.0.0.1:8080/`), but not while something else holds 127.0.0.1:80, 3306 or 8080: prefer lpcp.
Leave it running only if the user asked to start it; otherwise `"$LPCP/dev" down shop`.

## Building on it

- PHP extensions: add to `docker/php/Dockerfile` (`docker-php-ext-install`, or `apt-get` packages for those
  that need libraries; very old PHP images sit on archived Debian releases, where `apt-get` can fail). Then
  `./dev up` rebuilds.
- Laravel, Symfony and most frameworks serve from `public/`: install the framework into the project folder
  and keep `--docroot public`. Run composer and artisan with `./dev shell`.
- A new service (redis, mailpit, ...) goes in `compose.yaml` with its ports on `${PRIVATE_BIND:-127.0.0.1}`
  (or none). For the rest of lpcp's contract (launchers, log sources, the front door), use the
  `lpcp-docker-projects` skill.

## Snapshots

With `--snapshots`, the project folder (less `docker/restic/excludes`) and its database are saved to the
project's own Garage:

```bash
./dev snapshot save "Before upgrade to v3.3"   # quote the message: one argument
./dev snapshot list
./dev snapshot restore <ID|latest> --yes       # replaces files and database; saves the current state first
./dev snapshot delete <ID>...
```

Before risky work (an upgrade, a migration, a bulk edit) in such a project, offer to save a snapshot. Never
restore or delete a snapshot unless the user asked for that one: a restore deletes files added since. Without
a terminal, `restore` needs `--yes`. Snapshots live in the project's volumes, so `docker compose down -v`
deletes them too.

## Don't

- Don't write the files yourself when `./dev new` can, or edit lpcp's `projects.toml` by hand to register.
- Don't publish any port without an address or on `0.0.0.0`, or change port numbers.
- Don't overwrite or delete the user's existing files; don't run `docker compose down -v` (it deletes the
  database) unless asked. To take a project out of lpcp, see "Removing a project" in the `lpcp-docker-projects`
  skill (`./dev rm <name> [--destroy]`).
- Don't install this skill for the user; give them the command:
  `ln -s "<lpcp repo>/skills/lpcp-new-project" ~/.claude/skills/lpcp-new-project`.
- Don't stage or commit for the user.
