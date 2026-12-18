"""开发工具回归测试：tools/make_release.py、check_env 探活缓存、CI/.gitignore 静态约束。"""

import hashlib
import importlib.util
import os
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


make_release = _load("make_release", ROOT / "tools" / "make_release.py")
check_env = _load("check_env", ROOT / "check_env.py")


class MakeReleaseTest(unittest.TestCase):
    def test_read_version_without_import(self):
        version, build_date = make_release.read_version(ROOT)
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        self.assertRegex(build_date, r"^\d{4}-\d{2}-\d{2}$")

    def test_manifest_matches_update_ps1(self):
        make_release.check_manifest_sync(ROOT)   # 不抛错即清单未漂移

    def test_collect_excludes_dev_and_runtime(self):
        names = [p.as_posix() for p in make_release.collect_files(ROOT)]
        self.assertIn("main.py", names)
        self.assertIn("projects_ui/shell.py", names)
        for forbidden in ("tests/", "tools/", ".github/", ".git/", "_env/"):
            self.assertFalse(any(n.startswith(forbidden) for n in names), forbidden)
        self.assertFalse(any("__pycache__" in n or n.endswith(".pyc") for n in names))

    def test_build_zip_contents_and_deterministic(self):
        version, build_date = make_release.read_version(ROOT)
        files = make_release.collect_files(ROOT)
        with tempfile.TemporaryDirectory() as tmp:
            digests = []
            for i in range(2):
                out = Path(tmp) / f"pkg{i}.zip"
                digests.append(make_release.build_zip(ROOT, files, out, build_date))
                with zipfile.ZipFile(out) as zf:
                    self.assertIsNone(zf.testzip())
                    self.assertEqual(zf.namelist(), [p.as_posix() for p in files])
            self.assertEqual(digests[0], digests[1])   # 同代码重复打包 SHA256 一致
            self.assertEqual(
                digests[0],
                hashlib.sha256((Path(tmp) / "pkg0.zip").read_bytes()).hexdigest())

    def test_cli_check_and_refuse_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(make_release.main(["--check", "--root", str(ROOT)]), 0)
            self.assertEqual(
                make_release.main(["--root", str(ROOT), "--out", tmp]), 0)
            zips = list(Path(tmp).glob("PMWorkbench_v*.zip"))
            self.assertEqual(len(zips), 1)
            # 不加 --force 不覆盖；加了才覆盖
            self.assertEqual(
                make_release.main(["--root", str(ROOT), "--out", tmp]), 1)
            self.assertEqual(
                make_release.main(["--root", str(ROOT), "--out", tmp, "--force"]), 0)

    def test_validate_rejects_forbidden(self):
        with self.assertRaises(make_release.ReleaseError):
            make_release.validate(ROOT, [Path("tests/test_x.py")], "9.9.9")


class ProbeCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.req = Path(self.tmp.name) / "requirements.txt"
        self.req.write_text("PySide6==6.12.1\n")
        self.cache = Path(self.tmp.name) / "probe.cache"

    def test_cache_hit_skips_probe(self):
        with mock.patch.object(check_env, "probe", return_value=[]) as probe:
            self.assertEqual(check_env.probe_cached(self.req, self.cache), 0)
            self.assertEqual(probe.call_count, 1)
            # 第二次：签名未变且未过期，不再 import
            self.assertEqual(check_env.probe_cached(self.req, self.cache), 0)
            self.assertEqual(probe.call_count, 1)

    def test_req_change_forces_reprobe(self):
        with mock.patch.object(check_env, "probe", return_value=[]) as probe:
            self.assertEqual(check_env.probe_cached(self.req, self.cache), 0)
            self.req.write_text("PySide6==6.12.2\n")
            self.assertEqual(check_env.probe_cached(self.req, self.cache), 0)
            self.assertEqual(probe.call_count, 2)

    def test_expired_cache_forces_reprobe(self):
        with mock.patch.object(check_env, "probe", return_value=[]) as probe:
            now = time.time()
            self.assertEqual(check_env.probe_cached(self.req, self.cache, now=now), 0)
            later = now + check_env.PROBE_CACHE_TTL + 1
            self.assertEqual(check_env.probe_cached(self.req, self.cache, now=later), 0)
            self.assertEqual(probe.call_count, 2)

    def test_failure_not_cached_and_clears_old(self):
        with mock.patch.object(check_env, "probe", return_value=[]):
            self.assertEqual(check_env.probe_cached(self.req, self.cache), 0)
        self.assertTrue(self.cache.exists())
        self.req.write_text("changed\n")          # 签名变化触发复探
        with mock.patch.object(check_env, "probe",
                               return_value=["numpy（ImportError: boom）"]):
            self.assertEqual(check_env.probe_cached(self.req, self.cache), 1)
        self.assertFalse(self.cache.exists())     # 失败删缓存，下次还会复查

    def test_signature_stable_and_cheap_parts(self):
        sig1 = check_env.env_signature(self.req)
        sig2 = check_env.env_signature(self.req)
        self.assertEqual(sig1, sig2)
        self.req.write_text("other\n")
        self.assertNotEqual(sig1, check_env.env_signature(self.req))

    def test_probe_failure_message_clear(self):
        import io
        from contextlib import redirect_stderr
        err = io.StringIO()
        with redirect_stderr(err):
            check_env._report_probe_failure(["scipy（ModuleNotFoundError: No module）"])
        text = err.getvalue()
        self.assertIn("scipy", text)
        self.assertIn("_env", text)               # 告诉用户怎么办


class StaticFilesTest(unittest.TestCase):
    def test_start_bat_probe_cached_and_encoding(self):
        data = (ROOT / "Start.bat").read_bytes()
        self.assertFalse(data.startswith(b"\xef\xbb\xbf"))       # UTF-8 无 BOM
        self.assertIn(b"\r\n", data)
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))     # 纯 CRLF
        text = data.decode("utf-8")
        self.assertIn("--probe-cached", text)
        self.assertIn("probe.cache", text)

    def test_update_ps1_encoding_kept(self):
        data = (ROOT / "Update.ps1").read_bytes()
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))        # UTF-8 BOM
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))

    def test_workflow_covers_both_os(self):
        text = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        for needle in ("ubuntu-latest", "windows-latest", "3.12",
                       "QT_QPA_PLATFORM: offscreen", "libegl1",
                       "unittest discover", "make_release.py --check",
                       "Update.ps1", "cache: pip"):
            self.assertIn(needle, text)

    def test_gitignore(self):
        text = (ROOT / ".gitignore").read_text(encoding="utf-8")
        for needle in ("_env/", "__pycache__/", "*.zip", ".venv*/", "_备份/"):
            self.assertIn(needle, text)
        self.assertNotIn("assets", text)          # 不能误伤模板资源
        self.assertNotIn("docs", text)


if __name__ == "__main__":
    unittest.main()
