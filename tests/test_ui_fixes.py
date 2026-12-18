"""UI/交互修复回归测试。

无 PySide6 时 Qt 相关用例自动 skip，静态用例仍可跑：
    python -m unittest tests.test_ui_fixes
有 PySide6 时建议离屏运行：
    QT_QPA_PLATFORM=offscreen python -m unittest tests.test_ui_fixes
"""
from __future__ import annotations

import ast
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "projects_ui"

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtWidgets import QApplication, QLabel, QListWidget, QPushButton
    _app = QApplication.instance() or QApplication([])
    HAS_QT = True
except Exception:  # noqa: BLE001  无 PySide6 / 缺系统库时整组 skip
    HAS_QT = False


def _src(name: str) -> str:
    return (UI / name).read_text(encoding="utf-8")


class StaticFixesTest(unittest.TestCase):
    """不依赖 Qt 的源码级回归（缩进、错键、跨线程连接等）。"""

    def test_shell_init_builds_menu(self):
        tree = ast.parse(_src("shell.py"))
        shell = next(n for n in tree.body
                     if isinstance(n, ast.ClassDef) and n.name == "ShellWindow")
        methods = {n.name: n for n in shell.body if isinstance(n, ast.FunctionDef)}

        def calls(fn):
            return {n.func.attr for n in ast.walk(fn)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}

        self.assertIn("_build_menu", calls(methods["__init__"]))
        self.assertIn("resolve_office", calls(methods["__init__"]))
        self.assertNotIn("_build_menu", calls(methods["_refresh_projects_page"]))

    def test_no_unknown_theme_key_ok(self):
        for path in UI.glob("*.py"):
            self.assertNotIn('C["ok"]', path.read_text(encoding="utf-8"), path.name)
            self.assertNotIn("C['ok']", path.read_text(encoding="utf-8"), path.name)

    def test_cpk_cancel_not_event_set_directly(self):
        src = _src("cpk_page.py")
        self.assertNotIn("clicked.connect(self._cancel.set)", src)
        self.assertIn("_request_cancel", src)
        # 负规格：校验器下限不能写死 0
        self.assertIn("QDoubleValidator(-1e9, 1e9", src)

    def test_worker_callbacks_queued(self):
        # done/progress 闭包跨线程改界面：相关文件应显式排队连接
        self.assertIn("dlg.on_done, Qt.ConnectionType.QueuedConnection",
                      _src("srm_import.py"))
        self.assertIn("self._on_diag_done", _src("settings_dialog.py"))
        self.assertIn("bind_progress()", _src("update_dialog.py"))
        self.assertNotIn("progress=self._on_progress", _src("update_dialog.py"))

    def test_update_dialog_passes_source_and_cleans_zip(self):
        src = _src("update_dialog.py")
        self.assertIn('"-Source", str(target.resolve())', src)
        self.assertIn("_cleanup_copied", src)
        self.assertIn("def closeEvent", src)

    def test_settings_test_send_does_not_persist(self):
        src = _src("settings_dialog.py")
        self.assertNotIn('settings.set("update_auto_check", True)', src)
        self.assertIn("_TestSettings", src)

    def test_mobile_scope_empty_is_not_all(self):
        src = _src("mobile_dashboard_dialog.py")
        self.assertIn("self._scope_ids = set()", src)
        self.assertNotIn("or not checked", src)

    def test_shipping_batch_pdf_no_missing_method(self):
        # 批量 PDF 成功后曾调用不存在的 _set_stat，导出成功反而 AttributeError
        self.assertNotIn("_set_stat", _src("shipping_page.py"))

    def test_sidebar_weekly_abbreviation(self):
        self.assertIn('self.btn_weekly, "导出周报", "报"', _src("shell.py"))


@unittest.skipUnless(HAS_QT, "无 PySide6，跳过 Qt 用例")
class QtFixesTest(unittest.TestCase):
    def test_msg_plain_text(self):
        from projects_ui.msg import CardMessage
        dlg = CardMessage(None, "标题<b>x</b>", "正文 <b>不是粗体</b> & <i>斜</i>",
                          "info", [("确定", 1)])
        labels = [w for w in dlg.findChildren(QLabel) if "<b>" in w.text()]
        self.assertTrue(labels)
        for lab in labels:
            self.assertEqual(lab.textFormat(), Qt.TextFormat.PlainText)
        dlg.close()

    def test_date_input_clear_stays_empty(self):
        from projects_ui.widgets import DateInput
        edit = DateInput()
        edit.setText("2026-12-18")
        edit.show()

        def click_clear():
            modal = QApplication.activeModalWidget()
            self.assertIsNotNone(modal)
            btn = next(b for b in modal.findChildren(QPushButton)
                       if b.text() == "清空")
            btn.click()

        QTimer.singleShot(50, click_clear)
        edit._pick()
        self.assertEqual(edit.text(), "")
        edit.close()

    def test_qr_fixed_white_black(self):
        from projects_ui.lanshare_dialog import QrView
        qr = QrView()
        qr.set_text("http://127.0.0.1/test")
        if not qr._matrix:
            self.skipTest("无 qrcode 组件")
        qr.show()
        _app.processEvents()
        img = qr.grab().toImage()
        # 角落应为白底（静区），且画面里有纯黑模块
        self.assertEqual(img.pixelColor(1, 1).name(), "#ffffff")
        colors = {img.pixelColor(x, y).name()
                  for x in range(0, img.width(), 3)
                  for y in range(0, img.height(), 3)}
        self.assertIn("#000000", colors)
        qr.close()

    def test_timeline_clamps_to_30_days(self):
        from projects_ui.timeline_view import TimelineCanvas
        canvas = TimelineCanvas()
        start = date(2026, 12, 1)
        canvas.set_data([], start, start + timedelta(days=90), start)
        self.assertLessEqual((canvas.end - canvas.start).days, 30)
        canvas.close()

    def test_mobile_scope_uncheck_all_publishes_nothing(self):
        from projects_ui.mobile_dashboard_dialog import MobileDashboardDialog
        seen = []

        def provider(ids=None):
            seen.append(ids)
            return {"generated_at": "2026-12-18T10:00:00", "projects": []}

        dlg = MobileDashboardDialog(provider, None,
                                    projects=[(1, "甲"), (2, "乙")])
        try:
            def uncheck_all():
                modal = QApplication.activeModalWidget()
                self.assertIsNotNone(modal)
                lst = modal.findChild(QListWidget)
                for i in range(lst.count()):
                    lst.item(i).setCheckState(Qt.CheckState.Unchecked)
                ok = next(b for b in modal.findChildren(QPushButton)
                          if b.text() in ("OK", "确定"))
                ok.click()

            QTimer.singleShot(50, uncheck_all)
            dlg._choose_scope()
            self.assertEqual(dlg._scope_ids, set())       # 空集，不是 None（全部）
            self.assertEqual(seen[-1], set())
        finally:
            dlg.close()

    def test_settings_diag_button_and_portal_rollback(self):
        from projects_core.settings import AppSettings
        from projects_ui.settings_dialog import SettingsDialog
        with tempfile.TemporaryDirectory() as tmp:
            settings = AppSettings(Path(tmp))
            settings.set("portal_visible", True)
            dlg = SettingsDialog(settings, known="/bin/true")
            dlg.show()
            _app.processEvents()
            self.assertTrue(dlg.btn_diag.isVisible())     # 诊断包按钮已入布局
            # 关掉门户后取消：不落盘、勾选恢复
            dlg.chk_portal.setChecked(False)
            self.assertTrue(settings.get("portal_visible"))
            dlg.reject()
            self.assertTrue(dlg.chk_portal.isChecked())
            self.assertTrue(settings.get("portal_visible"))

    def test_settings_test_send_not_saved(self):
        from projects_core import reminders
        from projects_core.settings import AppSettings
        from projects_ui.settings_dialog import SettingsDialog
        with tempfile.TemporaryDirectory() as tmp:
            settings = AppSettings(Path(tmp))
            settings.set("update_auto_check", False)
            dlg = SettingsDialog(settings, known="/bin/true")
            dlg.remind_edit.setText("https://example.invalid/hook")
            sent = []
            orig = reminders.send_test
            reminders.send_test = lambda s: (sent.append(s), (True, ""))[1]
            try:
                dlg._test_reminder()
                worker = dlg._test_worker
                self.assertIsNotNone(worker)
                self.assertTrue(worker.wait(5000))
                _app.processEvents()
            finally:
                reminders.send_test = orig
                dlg.close()
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0].get("reminder_webhook"),
                             "https://example.invalid/hook")
            # 未点保存：webhook 不落盘，update_auto_check 不被写死 True
            fresh = AppSettings(Path(tmp))
            self.assertNotEqual(fresh.get("reminder_webhook"),
                                "https://example.invalid/hook")
            self.assertFalse(fresh.get("update_auto_check"))

    def test_trash_default_selection_and_purge_failure(self):
        from projects_core import trash as trash_core
        from projects_ui import trash_dialog as td
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trash_core.put(root, "ship", "记录甲", {"id": "S1"})
            dlg = td.TrashDialog(root)
            try:
                self.assertIsNotNone(dlg._selected())     # 默认选中第一条
                self.assertTrue(dlg.btn_purge.isEnabled())
                # purge 抛错时不崩、仍刷新列表
                orig_purge, orig_ask = td.trash.purge, td.Msg.ask
                td.trash.purge = lambda *a: (_ for _ in ()).throw(OSError("占用"))
                td.Msg.ask = staticmethod(lambda *a, **k: True)
                warned = []
                orig_warn = td.Msg.warn
                td.Msg.warn = staticmethod(lambda *a, **k: warned.append(a))
                try:
                    dlg._purge()
                finally:
                    td.trash.purge, td.Msg.ask, td.Msg.warn = \
                        orig_purge, orig_ask, orig_warn
                self.assertTrue(warned)
            finally:
                dlg.close()

    def test_detail_panel_clear_no_residue(self):
        from projects_core.models import Project
        from projects_ui.widgets import DetailPanel
        panel = DetailPanel()
        panel.show_project(Project(id=1, name="项目甲<b>x</b>"), Path("."))
        self.assertIn("项目甲", panel.name_label.text())
        panel.clear_project()
        self.assertEqual(panel.name_label.text(), "请在左侧选择项目")
        self.assertEqual(panel.notes.toPlainText(), "")
        self.assertIsNone(panel.project)
        panel.close()
        panel.deleteLater()
        _app.processEvents()

    def test_update_dialog_close_intercept_and_restore(self):
        from projects_ui import update_dialog as ud
        with tempfile.TemporaryDirectory() as tmp:
            info = {"version": "9.9.9", "notes": "",
                    "assets": [{"name": "PMWorkbench_v9.9.9.zip",
                                "url": "https://example.invalid/x.zip"}]}
            dlg = ud.UpdateDialog(None, Path(tmp), info)
            try:
                dlg._busy = True
                orig_ask = ud.Msg.ask
                ud.Msg.ask = staticmethod(lambda *a, **k: False)
                try:
                    dlg.reject()                          # 忙时关闭被拦截
                    self.assertTrue(dlg._busy)
                finally:
                    ud.Msg.ask = orig_ask
                dlg._restore_idle("已取消")
                self.assertFalse(dlg._busy)
                self.assertTrue(dlg.btn_install.isEnabled())
                self.assertEqual(dlg.btn_later.text(), "稍后")
                # 只清理自己复制的 zip
                copied = Path(tmp) / "copied.zip"
                copied.write_bytes(b"x")
                dlg._copied_zip = copied
                dlg._cleanup_copied()
                self.assertFalse(copied.exists())
            finally:
                dlg._busy = False
                dlg.close()


if __name__ == "__main__":
    unittest.main()
