"""核心逻辑修复回归测试（unittest，无 PySide6/qrcode 依赖）。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from projects_core import notes, office, reminders, scanner, updatecheck
from projects_core.cpk import service as cpk_service
from projects_core.excel_style import guard_formula
from projects_core.jsonstore import dump_json, load_json
from projects_core.search import SearchService
from projects_core.settings import AppSettings
from projects_core.shipping import ShipStore
from projects_core.srm.client import _same_origin_url, process_signature
from projects_core.srm.export import _safe_cell


class TmpCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


class TestFormulaInjection(unittest.TestCase):
    def test_excel_style_guard(self):
        from openpyxl import Workbook
        wb = Workbook(); ws = wb.active
        for i, v in enumerate(["=cmd", " +cmd", "-cmd", "@cmd", -123, "正常"], 1):
            c = ws.cell(row=i, column=1, value=v)
            guard_formula(c)
            self.assertNotEqual(c.data_type, "f", v)

    def test_srm_safe_cell(self):
        self.assertEqual(_safe_cell("=2+2"), "'=2+2")
        self.assertEqual(_safe_cell("  @x"), "'  @x")
        self.assertEqual(_safe_cell("-123"), "-123")
        self.assertEqual(_safe_cell("+3.14"), "+3.14")
        self.assertEqual(_safe_cell(5), 5)


class TestNotes(TmpCase):
    def test_ext_traversal_rejected(self):
        with self.assertRaises(Exception):
            notes.save_image_bytes(self.root, 1, b"x", "../../evil.py")

    def test_project_id_traversal_rejected(self):
        with self.assertRaises(Exception):
            notes.save_image_bytes(self.root, "../x", b"x", ".png")

    def test_abs_path_outside_and_delete(self):
        outside = self.root.parent / "outside_keep.txt"
        with self.assertRaises(Exception):
            notes.abs_path(self.root, "../outside_keep.txt")
        notes.delete_image(self.root, "../outside_keep.txt")  # 静默不删、不抛

    def test_same_content_no_overwrite(self):
        a = notes.save_image_bytes(self.root, 1, b"same", ".png")
        b = notes.save_image_bytes(self.root, 1, b"same", ".png")
        self.assertNotEqual(a, b)


class TestSettingsJsonstore(TmpCase):
    def test_settings_type_and_unknown_keys(self):
        (self.root / "settings.json").write_text(json.dumps(
            {"reminder_enabled": "false", "update_check_hours": "6",
             "future_key": {"a": 1}}), encoding="utf-8")
        s = AppSettings(self.root)
        self.assertIs(s.get("reminder_enabled"), False)
        self.assertEqual(s.get("update_check_hours"), 6)
        s.set("reminder_days", 5); s.save()
        raw = json.loads((self.root / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["future_key"], {"a": 1})

    def test_settings_reload_resets(self):
        s = AppSettings(self.root)
        s.set("reminder_days", 9); s.save()
        (self.root / "settings.json").write_text("{}", encoding="utf-8")
        s.reload()
        self.assertEqual(s.get("reminder_days"), 3)

    def test_jsonstore_roundtrip_and_quarantine_self_heal(self):
        p = self.root / "x.json"
        dump_json(p, {"a": 1})
        self.assertEqual(load_json(p, {})[0], {"a": 1})
        p.write_text("{broken", encoding="utf-8")
        data, err = load_json(p, {"d": 1})
        self.assertEqual(data, {"d": 1}); self.assertTrue(err)
        dump_json(p, {"b": 2})  # 隔离后可自愈写入
        self.assertEqual(load_json(p, {})[0], {"b": 2})


class TestRemindersUpdateOffice(TmpCase):
    def test_parse_non_json_is_failure(self):
        for fn in (reminders._parse_bot, reminders._parse_pushplus,
                   reminders._parse_serverchan):
            self.assertFalse(fn("not json")[0])
            self.assertFalse(fn("{}")[0])
            self.assertFalse(fn("[1]")[0])
        self.assertTrue(reminders._parse_bot('{"errcode":0}')[0])

    def test_updatecheck_https_only(self):
        with self.assertRaises(Exception):
            updatecheck.fetch_manifest("http://example.com/m.json")
        with self.assertRaises(Exception):
            updatecheck.download("http://example.com/a.zip", self.root / "a.zip")

    def test_office_convert_failure_not_old_artifact(self):
        src = self.root / "a.docx"; src.write_bytes(b"x")
        out = self.root / "out"; out.mkdir()
        (out / "a.pdf").write_bytes(b"old")
        fake = mock.Mock(returncode=1)
        with mock.patch.object(office.subprocess, "run", return_value=fake):
            with self.assertRaises(Exception):
                office.convert("soffice", src, out, "pdf")
        self.assertEqual((out / "a.pdf").read_bytes(), b"old")


class TestScannerSearch(TmpCase):
    def test_scanner_unreadable_subdir(self):
        (self.root / "ok.txt").write_text("x")
        bad = self.root / "bad"; bad.mkdir(); (bad / "y.txt").write_text("y")
        real = scanner.os.scandir
        def flaky(path):
            if str(path).endswith("bad"):
                raise PermissionError("denied")
            return real(path)
        with mock.patch.object(scanner.os, "scandir", flaky):
            files = scanner.collect_files(self.root)
        self.assertTrue(any("ok.txt" in str(f) for f in files))

    def test_search_punctuation_only_empty(self):
        svc = SearchService(mock.Mock())
        self.assertEqual(svc.search_with_files("!!!???"), ([], {}))


class TestSrm(unittest.TestCase):
    def test_signature_unified_and_fields(self):
        a = process_signature({"part_desc": "x"}, {"IS": "1"})
        b = process_signature({"part_desc": "x"}, {"IS": 1, "OTS": None})
        self.assertEqual(a, b)
        c = process_signature({"part_desc": "y"}, {"IS": "1"})
        self.assertNotEqual(a, c)

    def test_login_action_same_origin(self):
        page = "https://suppliers.valeo.com/suppliers/"
        ok = _same_origin_url("/login.administrate", page, require_login_path=True)
        self.assertTrue(ok.startswith("https://suppliers.valeo.com/"))
        for bad in ("https://evil.example/login.administrate",
                    "http://suppliers.valeo.com/login.administrate",
                    "//evil.example/login.administrate"):
            with self.assertRaises(RuntimeError):
                _same_origin_url(bad, page, require_login_path=True)


class TestCpkValidate(unittest.TestCase):
    def test_decimals_and_diamond(self):
        base = {"char": "A", "usl": 10, "lsl": 0}
        self.assertIsNotNone(cpk_service.validate([dict(base, decimals=999)]))
        self.assertIsNotNone(cpk_service.validate([dict(base, decimals=-1)]))
        self.assertIsNotNone(cpk_service.validate([dict(base, diamond="red")]))
        self.assertIsNone(cpk_service.validate([dict(base, decimals=2, diamond="black")]))


class TestShippingUnknownFields(TmpCase):
    def test_upsert_keeps_unknown(self):
        store = ShipStore(self.root / "ship.json")
        item = {"project": "P", "customer": "C", "future_field": "keep-me",
                "items": [{"part_no": "PN1", "part_name": "件", "qty": 1,
                           "item_future": 42}]}
        saved = store.upsert(item)
        self.assertEqual(saved["future_field"], "keep-me")
        again = store.upsert({"id": saved["id"], "project": "P2", "customer": "C",
                              "items": [{"part_no": "PN1", "qty": 2}]})
        self.assertEqual(again["future_field"], "keep-me")


if __name__ == "__main__":
    unittest.main()
