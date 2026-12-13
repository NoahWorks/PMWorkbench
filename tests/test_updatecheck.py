"""updatecheck 的单元测试：仓库名解析、版本比较、资产选择、安装包校验。"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import unittest

from projects_core import updatecheck as U


class ParseRepoTest(unittest.TestCase):
    def test_owner_repo(self):
        self.assertEqual(U.parse_repo("acme/PMWorkbench"), "acme/PMWorkbench")

    def test_full_url(self):
        self.assertEqual(U.parse_repo("https://github.com/acme/PMWorkbench/"),
                         "acme/PMWorkbench")

    def test_ssh_url(self):
        self.assertEqual(U.parse_repo("git@github.com:acme/PMWorkbench.git"),
                         "acme/PMWorkbench")

    def test_bad(self):
        self.assertEqual(U.parse_repo("not a repo"), "")
        self.assertEqual(U.parse_repo(""), "")


class VersionTest(unittest.TestCase):
    def test_plain(self):
        self.assertTrue(U.is_newer("1.1.6", "1.1.5"))
        self.assertFalse(U.is_newer("1.1.5", "1.1.5"))

    def test_v_prefix(self):
        self.assertTrue(U.is_newer("v1.2.0", "1.1.9"))

    def test_date_style(self):
        self.assertTrue(U.is_newer("1214a", "1213g"))
        self.assertFalse(U.is_newer("1213g", "1213g"))

    def test_garbage(self):
        self.assertFalse(U.is_newer("", "1.0.0"))
        self.assertFalse(U.is_newer("几天后", "1.0.0"))


class AssetTest(unittest.TestCase):
    INFO = {
        "version": "1.1.6",
        "assets": [
            {"name": "checksums.txt", "url": "https://x/c"},
            {"name": "PMWorkbench_v1.1.6.zip", "url": "https://x/p"},
            {"name": "PMWorkbench_v1.1.5.zip", "url": "https://x/old"},
        ],
    }

    def test_prefers_version(self):
        a = U.pick_asset(self.INFO)
        self.assertEqual(a["name"], "PMWorkbench_v1.1.6.zip")

    def test_falls_back_to_any_zip(self):
        a = U.pick_asset({"version": "9.9.9", "assets": self.INFO["assets"]})
        self.assertEqual(a["name"], "PMWorkbench_v1.1.6.zip")

    def test_none(self):
        self.assertIsNone(U.pick_asset({"assets": [{"name": "a.txt", "url": "u"}]}))


class VerifyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(__file__).resolve().parent / "_upd_tmp"
        cls.tmp.mkdir(exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_ok(self):
        p = self.tmp / "a.zip"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("PMWorkbench_v1.1.6/main.py", "print(1)")
        U.verify_package(p)              # 不抛异常

    def test_missing_main(self):
        p = self.tmp / "b.zip"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("readme.txt", "x")
        with self.assertRaises(ValueError):
            U.verify_package(p)

    def test_not_zip(self):
        p = self.tmp / "c.zip"
        p.write_text("not a zip", encoding="utf-8")
        with self.assertRaises(ValueError):
            U.verify_package(p)


if __name__ == "__main__":
    unittest.main(verbosity=2)
