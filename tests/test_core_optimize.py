"""核心优化回归测试：跨进程锁、性能等价性、延迟加载、更新校验、手机快照。"""
from __future__ import annotations

import json
import multiprocessing as mp
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from projects_core.jsonstore import dump_json, file_lock, load_json


class TmpCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


def _hold_lock(path, ready, hold):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from projects_core.jsonstore import file_lock as fl
    with fl(path):
        ready.set()
        time.sleep(hold)


class TestFileLock(TmpCase):
    def test_reentrant_and_dump(self):
        p = self.root / "data.json"
        with file_lock(p):
            with file_lock(p):            # 同线程嵌套不能自死锁
                dump_json(p, {"a": 1})
        self.assertEqual(load_json(p, None)[0], {"a": 1})
        self.assertTrue((self.root / ".data.json.lock").exists())

    def test_cross_process_waits(self):
        p = self.root / "data.json"
        ready = mp.Event()
        proc = mp.Process(target=_hold_lock, args=(str(p), ready, 1.0))
        proc.start()
        try:
            self.assertTrue(ready.wait(10))
            t0 = time.monotonic()
            with file_lock(p, timeout=10):
                pass
            self.assertGreaterEqual(time.monotonic() - t0, 0.8)
        finally:
            proc.join(10)

    def test_timeout_degrades_not_hangs(self):
        p = self.root / "data.json"
        ready = mp.Event()
        proc = mp.Process(target=_hold_lock, args=(str(p), ready, 2.0))
        proc.start()
        try:
            self.assertTrue(ready.wait(10))
            t0 = time.monotonic()
            with file_lock(p, timeout=0.3):   # 超时降级继续，不死等
                dump_json(p, {"b": 2})
            self.assertLess(time.monotonic() - t0, 1.5)
        finally:
            proc.join(10)

    def test_two_instances_todos_no_lost_update(self):
        # 两个 TodoStore 实例交替添加：后写不能覆盖先写
        from projects_core.todos import TodoStore
        a, b = TodoStore(self.root), TodoStore(self.root)
        a.add("甲")
        b.add("乙")
        a.add("丙")
        texts = sorted(t.text for t in TodoStore(self.root).items)
        self.assertEqual(texts, ["丙", "乙", "甲"])


class TestUpdateSha256(TmpCase):
    def _mock_download(self, payload: bytes):
        import io
        from unittest import mock
        from projects_core import updatecheck

        class Resp(io.BytesIO):
            headers = {"Content-Length": str(len(payload))}
            def geturl(self):
                return "https://example.com/PMWorkbench_v9.9.9.zip"
            def __enter__(self):
                return self
            def __exit__(self, *a):
                self.close()
        return mock.patch.object(updatecheck.urllib.request, "urlopen",
                                 return_value=Resp(payload))

    def test_download_hash_mismatch_rejected(self):
        import hashlib
        from projects_core import updatecheck
        payload = b"fake-zip-bytes"
        dest = self.root / "PMWorkbench_v9.9.9.zip"
        dest.write_bytes(b"old")
        wrong = "0" * 64
        with self._mock_download(payload):
            with self.assertRaises(ValueError):
                updatecheck.download("https://example.com/x.zip", dest, sha256=wrong)
        self.assertEqual(dest.read_bytes(), b"old")          # 不覆盖已有文件
        self.assertFalse(list(self.root.glob("*.part")))     # 临时文件已清理
        good = hashlib.sha256(payload).hexdigest()
        with self._mock_download(payload):
            out = updatecheck.download("https://example.com/x.zip", dest,
                                       sha256=f"sha256:{good.upper()}")
        self.assertEqual(out.read_bytes(), payload)

    def test_download_no_hash_compatible_and_bad_hash_param(self):
        from projects_core import updatecheck
        dest = self.root / "PMWorkbench_v9.9.9.zip"
        with self._mock_download(b"abc"):
            updatecheck.download("https://example.com/x.zip", dest)   # 无哈希旧行为
        self.assertEqual(dest.read_bytes(), b"abc")
        with self.assertRaises(ValueError):
            updatecheck.download("https://example.com/x.zip", dest, sha256="not-a-hash")

    def test_verify_package_hash(self):
        import hashlib, zipfile
        from projects_core import updatecheck
        p = self.root / "pkg.zip"
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("main.py", "# x")
        good = hashlib.sha256(p.read_bytes()).hexdigest()
        updatecheck.verify_package(p, sha256=good)
        with self.assertRaises(ValueError):
            updatecheck.verify_package(p, sha256="f" * 64)

    def test_github_asset_digest_normalized(self):
        from projects_core.updatecheck import _normalize_sha256
        h = "a" * 64
        self.assertEqual(_normalize_sha256(f"sha256:{h.upper()}"), h)
        self.assertEqual(_normalize_sha256(h), h)
        self.assertEqual(_normalize_sha256("sha512:" + h), "")
        self.assertEqual(_normalize_sha256("xyz"), "")


class TestMobileNoDue(TmpCase):
    def test_no_due_manual_todos_in_snapshot(self):
        from datetime import date
        from types import SimpleNamespace
        from projects_core.mobile_dashboard import build_snapshot

        def todo(text, due, pid=1):
            return SimpleNamespace(text=text, due=due, project_id=pid,
                                   project_name="项目甲", part_no="P1")
        store = SimpleNamespace(open_items=lambda: [
            todo("无日期事项", ""), todo("写不清的日期", "下周再说"),
            todo("今天到期", "2026-12-18"), todo("远期事项", "2027-02-01"),
            todo("范围外无日期", "", pid=99)])
        snap = build_snapshot(None, None, None, store, today=date(2026, 12, 18),
                              only_project_ids={1})
        no_due = snap["todos"]["no_due"]
        self.assertEqual(sorted(r["text"] for r in no_due), sorted(["无日期事项", "写不清的日期"]))
        for r in no_due:
            self.assertEqual(r["due"], "")
            self.assertIsNone(r["days_left"])
            self.assertEqual(set(r), {"source", "kind", "text", "project",
                                      "part_no", "due", "days_left"})
        self.assertEqual([r["text"] for r in snap["todos"]["today"]], ["今天到期"])
        json.dumps(snap, ensure_ascii=False)      # 可 JSON 序列化（days_left: null）


class TestLazyImports(unittest.TestCase):
    def _check(self, code: str):
        import subprocess
        root = str(Path(__file__).resolve().parent.parent)
        r = subprocess.run([sys.executable, "-c", code], cwd=root,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_srm_store_no_requests(self):
        self._check(
            "import sys; from projects_core.srm import Store; "
            "import projects_core.srm.store; "
            "assert 'requests' not in sys.modules, 'requests 被提前加载'")

    def test_cpk_form_no_openpyxl(self):
        self._check(
            "import sys; from projects_core.cpk import form; "
            "assert form.HEADERS; "
            "assert 'openpyxl' not in sys.modules and 'numpy' not in sys.modules")

    def test_excel_report_no_openpyxl(self):
        self._check(
            "import sys; import projects_core.excel_report; "
            "import projects_core.excel_style; "
            "assert 'openpyxl' not in sys.modules and 'numpy' not in sys.modules")


class TestParseDateEquivalence(unittest.TestCase):
    def test_parse_date_shapes(self):
        from datetime import date, datetime
        from projects_core.shipping import parse_date
        self.assertEqual(parse_date("2026-12-18"), date(2026, 12, 18))
        self.assertEqual(parse_date("2026/12/18"), date(2026, 12, 18))
        self.assertEqual(parse_date("2026.12.18 09:30"), date(2026, 12, 18))
        self.assertEqual(parse_date("20261218"), date(2026, 12, 18))
        self.assertEqual(parse_date(20261218), date(2026, 12, 18))
        self.assertIsNone(parse_date("2026-02-30"))       # 非法日期
        self.assertIsNone(parse_date("2026-13-01"))
        self.assertIsNone(parse_date("12/18"))            # 缺年不猜
        self.assertIsNone(parse_date("2026-12"))          # 缺日不猜
        self.assertIsNone(parse_date(""))
        self.assertIsNone(parse_date(None))
        self.assertIsNone(parse_date("2026-12-18 09:30:00"))  # 带秒仍非法（旧语义）
        self.assertIsNone(parse_date(datetime(2026, 12, 18, 9, 30)))  # str 带秒，旧语义亦非法


class TestGlobalSearchMemo(unittest.TestCase):
    def test_datasources_read_once_per_search(self):
        from types import SimpleNamespace
        from projects_core.global_search import GlobalSearchService
        calls = {"projects": 0, "ships": 0}

        def list_projects():
            calls["projects"] += 1
            return []
        def ship_list():
            calls["ships"] += 1
            return {"items": []}
        gs = GlobalSearchService(SimpleNamespace(list_projects=list_projects),
                                 ship_store=SimpleNamespace(list=ship_list))
        gs.search("支架")
        self.assertEqual(calls, {"projects": 1, "ships": 1})


class TestExcelStyleCache(unittest.TestCase):
    def test_style_objects_shared_and_table_ok(self):
        from openpyxl import Workbook
        from projects_core import excel_style as S
        self.assertIs(S.font(9.5), S.font(9.5))
        self.assertIs(S.fill(S.ZEBRA), S.fill(S.ZEBRA))
        wb = Workbook(); ws = wb.active
        S.table(ws, 1, ["名称", "状态"], [["=cmd", "已逾期"], ["正常", "已完成"]],
                status_col=2)
        self.assertNotEqual(ws.cell(row=2, column=1).data_type, "f")  # 公式注入防护仍在
        self.assertEqual(ws.cell(row=2, column=2).font.color.rgb[-6:], S.BAD)


if __name__ == "__main__":
    unittest.main()
