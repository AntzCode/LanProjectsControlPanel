# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 AntzCode
import io
import contextlib
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import lpcp  # noqa: E402
import lpcp_remove as rm  # noqa: E402


def project(name, folder):
    return lpcp.Project(name, Path(folder), f"{name}.localhost")


PROJECTS = {p.name: p for p in (project("shop", "/srv/shop"), project("docs", "/srv/shop/docs"),
                                 project("blog", "/srv/blog"))}

PS = "\n".join([
    "a" * 64 + "\tshop-web-1\trunning\tshop-web\t/srv/shop\tshop",
    "b" * 64 + "\tshop-db-1\texited\tmysql:8.4\t/srv/shop/docker\tshop",         # a compose file in a subfolder
    "c" * 64 + "\tdocs-web-1\trunning\tnginx\t/srv/shop/docs\tdocs",            # a project nested in shop's
    "d" * 64 + "\tblog-web-1\trunning\tblog-web\t/srv/blog\tblog",
    "e" * 64 + "\tshopping-1\trunning\tx\t/srv/shopping\tshopping",              # a name that only starts alike
    "f" * 64 + "\tloose\trunning\ty\t\t",                                        # not from compose
])


class Finding(unittest.TestCase):
    def test_owner_is_the_deepest_project(self):
        self.assertEqual(rm.owner("/srv/shop/docs/site", PROJECTS), "docs")
        self.assertEqual(rm.owner("/srv/shop/docker", PROJECTS), "shop")
        self.assertIsNone(rm.owner("/srv/shopping", PROJECTS))
        self.assertIsNone(rm.owner("", PROJECTS))

    def test_parse_ps(self):
        found = rm.parse_ps(PS, "shop", PROJECTS)
        self.assertEqual([(c.id, c.name, c.running, c.image, c.compose_project) for c in found],
                         [("a" * 12, "shop-web-1", True, "shop-web", "shop"),
                          ("b" * 12, "shop-db-1", False, "mysql:8.4", "shop")])

    def test_config_images(self):
        config = {"name": "shop", "services": {"web": {"build": {"context": "."}}, "db": {"image": "mysql:8.4"},
                                               "worker": {"build": {}, "image": "acme/worker:1"},
                                               "db2": {"image": "mysql:8.4"}}}
        self.assertEqual(rm.config_images(config), ["shop-web", "mysql:8.4", "acme/worker:1"])
        self.assertEqual(rm.config_images({}), [])

    def test_plan(self):
        calls = []

        def docker(args, check=True):
            calls.append(args)
            if args[0] == "ps":
                return PS
            if args[:2] == ["network", "ls"]:
                return "shop_default\n"
            if args[:2] == ["volume", "ls"]:
                return "shop_db-data\nshop_garage-data\n"
            raise AssertionError(args)

        config = {"name": "shop", "services": {"restic": {"image": "restic/restic:0.20.0"}}}
        with mock.patch.object(rm, "docker", docker), mock.patch.object(rm, "compose_config", return_value=config):
            kept = rm.plan(PROJECTS["shop"], PROJECTS, destroy=False)
            self.assertFalse(any(a[0] == "volume" for a in calls))         # nothing about volumes without --destroy
            gone = rm.plan(PROJECTS["shop"], PROJECTS, destroy=True)
        self.assertEqual((kept.networks, kept.volumes, kept.images), (["shop_default"], [], []))
        self.assertEqual(gone.volumes, ["shop_db-data", "shop_garage-data"])
        self.assertEqual(gone.images, ["shop-web", "mysql:8.4", "restic/restic:0.20.0"])
        self.assertIn(["volume", "ls", "-q", "--filter", "label=com.docker.compose.project=shop"], calls)
        self.assertEqual(gone.lines(True)[0], "containers: shop-web-1, shop-db-1 (1 running: stopped first)")


class Running(unittest.TestCase):
    def test_destroy_asks(self):
        self.assertTrue(rm.confirm("shop", destroy=False, yes=False))
        self.assertTrue(rm.confirm("shop", destroy=True, yes=True))
        with mock.patch.object(sys.stdin, "isatty", return_value=False):
            with self.assertRaisesRegex(lpcp.LpcpError, "--yes"):
                rm.confirm("shop", destroy=True, yes=False)
        with mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch("builtins.input", return_value="n"):
            self.assertFalse(rm.confirm("shop", destroy=True, yes=False))

    def test_stays_registered_when_a_container_stays(self):
        found = rm.Plan("shop", containers=[rm.Found("a" * 12, "shop-web-1", False, "shop-web", "shop")])
        reg = lpcp.Registry(projects=dict(PROJECTS))
        failed = mock.Mock(returncode=1, stderr="permission denied", stdout="")
        with mock.patch.object(rm, "plan", return_value=found), mock.patch.object(rm.lpcp, "sh", return_value=failed), \
                mock.patch.object(rm.lpcp, "unregister") as unregister, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(rm.run(reg, "shop", destroy=False, yes=False, dry_run=False), 1)
        unregister.assert_not_called()
        self.assertIn("still registered", err.getvalue())

    def test_dry_run_changes_nothing(self):
        reg = lpcp.Registry(projects=dict(PROJECTS))
        with mock.patch.object(rm, "plan", return_value=rm.Plan("shop")), \
                mock.patch.object(rm.lpcp, "sh") as sh, mock.patch.object(rm.lpcp, "unregister") as unregister, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(rm.run(reg, "shop", destroy=True, yes=False, dry_run=True), 0)
        sh.assert_not_called()
        unregister.assert_not_called()
        self.assertIn("dry run", out.getvalue())
        with self.assertRaisesRegex(lpcp.LpcpError, "no project"):
            rm.run(reg, "nope", destroy=False, yes=False, dry_run=True)


if __name__ == "__main__":
    unittest.main()
