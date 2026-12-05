# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 AntzCode
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import lpcp  # noqa: E402
import lpcp_new as new  # noqa: E402

BASH = shutil.which("bash")


class Scratch(unittest.TestCase):
    """Each test gets its own LPCP_HOME (registry) and a folder to create projects in."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "home").mkdir()
        env = mock.patch.dict(os.environ, {"LPCP_HOME": str(self.root / "home")})
        env.start()
        self.addCleanup(env.stop)

    def dev(self, project: Path, *args, env=None) -> subprocess.CompletedProcess:
        return subprocess.run([str(project / "dev"), *args], capture_output=True, text=True, timeout=20,
                              env={**os.environ, **(env or {})})


class StackCheck(unittest.TestCase):
    def test_versions_and_combinations(self):
        new.Stack().check()
        new.Stack(php="7.4", mysql="5.6").check()
        new.Stack(mysql=None, phpmyadmin=False).check()
        for bad in (new.Stack(php="5.6"), new.Stack(mysql="9.9"), new.Stack(mysql=None, phpmyadmin=True)):
            with self.assertRaises(lpcp.LpcpError):
                bad.check()

    def test_docroot(self):
        for ok in ("public", "web/public", "."):
            new.Stack(docroot=ok).check()
        for bad in ("", "/var/www", "../up", "a b", "pub;lic"):
            with self.assertRaises(lpcp.LpcpError, msg=bad):
                new.Stack(docroot=bad).check()

    def test_default_name(self):
        self.assertEqual(new.default_name("/x/My Shop_2"), "my-shop-2")
        self.assertEqual(new.default_name("/x/--Blog--"), "blog")

    def test_render_refuses_unfilled(self):
        with self.assertRaises(AssertionError):
            new.render("@@A@@ @@B@@", a="1")


class Plan(unittest.TestCase):
    def test_full_stack(self):
        files = new.plan("shop", new.Stack(php="8.1", mysql="5.7"))
        compose = files["compose.yaml"]
        self.assertIn("name: shop\n", compose)
        self.assertIn('PHP_VERSION: "8.1"', compose)
        self.assertIn("image: mysql:5.7", compose)
        self.assertIn('"${BIND:-127.0.0.1}:80:80"', compose)
        self.assertIn('"${PRIVATE_BIND:-127.0.0.1}:3306:3306"', compose)
        self.assertIn(f'"${{PRIVATE_BIND:-127.0.0.1}}:{new.PHPMYADMIN_PORT}:80"', compose)
        self.assertIn("db-data:", compose)
        self.assertIn("docker/mysql/my.cnf", files)
        self.assertIn("FROM php:${PHP_VERSION}-apache", files["docker/php/Dockerfile"])
        self.assertIn("DocumentRoot /var/www/html/public", files["docker/apache/vhost.conf"])
        self.assertIn("X-Forwarded-Proto", files["docker/apache/vhost.conf"])

    def test_every_port_has_an_address(self):
        compose = new.plan("shop", new.Stack())["compose.yaml"]
        lines, ports = compose.splitlines(), []
        for n, line in enumerate(lines):
            if line.strip() == "ports:":
                indent = len(line) - len(line.lstrip())
                for entry in lines[n + 1:]:
                    if len(entry) - len(entry.lstrip()) <= indent:
                        break
                    ports.append(entry.strip())
        self.assertEqual(len(ports), 3)
        for entry in ports:
            self.assertRegex(entry, r'^- "\$\{(PRIVATE_)?BIND:-127\.0\.0\.1\}:\d+:\d+"$')
        self.assertIn('- "${BIND:-127.0.0.1}:80:80"', ports)           # only the web port follows --lan

    def test_without_database(self):
        files = new.plan("shop", new.Stack(mysql=None, phpmyadmin=False))
        self.assertNotIn("db:", files["compose.yaml"])
        self.assertNotIn("volumes:\n  db-data", files["compose.yaml"])
        self.assertNotIn("DB_HOST", files["compose.yaml"])
        self.assertNotIn("docker/mysql/my.cnf", files)
        self.assertNotIn("phpmyadmin", files["dev"])
        self.assertNotIn("mysql)", files["dev"])


class Create(Scratch):
    def test_writes_and_registers(self):
        target = self.root / "shop"
        made = new.create("shop", target, new.Stack())
        self.assertTrue(made.registered)
        self.assertEqual(made.url, "https://shop.localhost")
        for rel in ("compose.yaml", "dev", "docker/php/Dockerfile", "docker/php/php.ini",
                    "docker/apache/vhost.conf", "docker/mysql/my.cnf", "public/index.php"):
            self.assertTrue((target / rel).is_file(), rel)
        self.assertTrue(os.access(target / "dev", os.X_OK))
        reg = lpcp.load_registry()
        self.assertEqual(reg.projects["shop"].dir, target.resolve())
        self.assertEqual(reg.projects["shop"].up, "./dev up --bind={bind}")   # no --host: see the dev's guard

    def test_keeps_an_existing_web_root(self):
        target = self.root / "app"
        (target / "public").mkdir(parents=True)
        (target / "public" / "index.php").write_text("mine")
        made = new.create("app", target, new.Stack())
        self.assertNotIn("public/index.php", made.written)
        self.assertEqual((target / "public" / "index.php").read_text(), "mine")

    def test_no_register(self):
        made = new.create("shop", self.root / "shop", new.Stack(), register=False)
        self.assertFalse(made.registered)
        self.assertFalse(lpcp.registry_path().exists())

    def test_refuses_without_writing(self):
        taken = self.root / "taken"
        taken.mkdir()
        (taken / "compose.yaml").write_text("services: {}\n")
        with self.assertRaisesRegex(lpcp.LpcpError, "compose.yaml"):
            new.create("taken", taken, new.Stack())
        self.assertEqual(sorted(p.name for p in taken.iterdir()), ["compose.yaml"])

        new.create("shop", self.root / "shop", new.Stack())
        with self.assertRaisesRegex(lpcp.LpcpError, "already registered"):
            new.create("shop", self.root / "other", new.Stack())
        self.assertFalse((self.root / "other").exists())

        for name in ("Shop", "my.shop", "-x", ""):
            with self.assertRaises(lpcp.LpcpError, msg=name):
                new.create(name, self.root / "bad", new.Stack())
        self.assertFalse((self.root / "bad").exists())

    def test_cli(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = lpcp.main(["new", "blog", str(self.root / "blog"), "--php", "7.4", "--mysql", "5.6",
                              "--no-phpmyadmin"])
        self.assertEqual(code, 0)
        self.assertIn("registered blog: https://blog.localhost", out.getvalue())
        compose = (self.root / "blog" / "compose.yaml").read_text()
        self.assertIn('PHP_VERSION: "7.4"', compose)
        self.assertIn("image: mysql:5.6", compose)
        self.assertNotIn("phpmyadmin", compose)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(lpcp.main(["new", "blog", str(self.root / "blog2")]), 1)


@unittest.skipUnless(BASH, "needs bash")
class GeneratedDev(Scratch):
    def setUp(self):
        super().setUp()
        self.project = self.root / "shop"
        new.create("shop", self.project, new.Stack(), register=False)

    def test_syntax(self):
        self.assertEqual(subprocess.run([BASH, "-n", str(self.project / "dev")]).returncode, 0)

    def test_config_keys(self):
        r = self.dev(self.project, "config.launchers")
        self.assertEqual(r.returncode, 0, r.stderr)
        launchers = json.loads(r.stdout)
        self.assertEqual([l["app"] for l in launchers], ["site", "phpmyadmin"])
        self.assertTrue(all(l.get("class", "web") in lpcp.LAUNCHER_CLASSES for l in launchers))
        self.assertEqual(lpcp.parse_launchers(r.stdout)[1].kind, "db")
        r = self.dev(self.project, "config.logs")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([s["id"] for s in json.loads(r.stdout)], ["containers", "web", "db"])
        self.assertEqual(self.dev(self.project, "config.nope").returncode, 2)

    def test_launch_urls(self):
        r = self.dev(self.project, "launch", "--print", env={"LPCP_URL": "https://shop.localhost"})
        self.assertEqual(r.stdout.strip(), "https://shop.localhost/")
        env = {"LPCP_BIND": "127.0.0.7"}
        r = self.dev(self.project, "launch", "--print", "--app=phpmyadmin", env=env)
        self.assertEqual(r.stdout.strip(), f"http://127.0.0.7:{new.PHPMYADMIN_PORT}/")
        r = self.dev(self.project, "launch", "--print", "--app=phpmyadmin", env={"LPCP_BIND": "192.168.1.5"})
        self.assertEqual(r.stdout.strip(), f"http://127.0.0.1:{new.PHPMYADMIN_PORT}/")   # never the LAN address
        self.assertEqual(self.dev(self.project, "launch", "--print", "--app=nope").returncode, 2)

    def test_option_errors(self):
        self.assertEqual(self.dev(self.project, "up", "--bind=127.0.0.9", "--lan").returncode, 2)
        self.assertEqual(self.dev(self.project, "up", "--bind=127.0.0.9", "--host=x.localhost").returncode, 2)
        self.assertEqual(self.dev(self.project, "up", "--nope").returncode, 2)
        self.assertEqual(self.dev(self.project, "frobnicate").returncode, 2)


if __name__ == "__main__":
    unittest.main()
