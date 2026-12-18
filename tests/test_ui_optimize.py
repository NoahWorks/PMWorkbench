"""UI 优化回归测试：懒构建、后台化、键盘可达与体验细节。

无 PySide6 时 Qt 用例自动 skip，静态用例仍可跑。
有 PySide6 时建议离屏运行：
    QT_QPA_PLATFORM=offscreen python -m unittest tests.test_ui_optimize
"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "projects_ui"

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QEventLoop, Qt, QTimer
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication, QPushButton
    _app = QApplication.instance() or QApplication([])
    HAS_QT = True
except Exception:  # noqa: BLE001
    HAS_QT = False


def _src(name: str) -> str:
    return (UI / name).read_text(encoding="utf-8")


def _wait_until(pred, timeout=5.0):
    """离屏测试里等后台 Worker 回调：转事件循环直到条件成立或超时。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _app.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    _app.processEvents()
    return pred()


class StaticOptimizeTest(unittest.TestCase):
    def test_mobile_card_stylesheet_no_extra_brace(self):
        # 非 f-string 段写 }} 会原样输出多余右花括号，Qt 报 parse 警告
        self.assertNotIn('border-radius: 10px; }}")',
                         _src("mobile_dashboard_dialog.py"))

    def test_shell_lazy_pages(self):
        src = _src("shell.py")
        self.assertIn("def _page(self, key", src)
        self.assertIn("QueuedConnection", src)          # 导出回调排队回主线程

    def test_background_workers_queued(self):
        for name in ("global_search_dialog.py", "health_dialog.py",
                     "shipping_import_dialog.py", "srm_page.py",
                     "settings_dialog.py", "widgets.py"):
            self.assertIn("QueuedConnection", _src(name), name)


@unittest.skipUnless(HAS_QT, "无 PySide6，跳过 Qt 用例")
class QtOptimizeTest(unittest.TestCase):
    def test_shell_builds_pages_lazily(self):
        from projects_core.database import ProjectDatabase
        from projects_ui.shell import ShellWindow
        with tempfile.TemporaryDirectory() as tmp:
            db = ProjectDatabase(Path(tmp))
            win = ShellWindow(db, Path(tmp))
            try:
                win.show()
                _app.processEvents()
                # 启动只构建当前页（门户启用时另加 srm），不是全部六页
                self.assertLess(len(win.pages), 6)
                self.assertEqual(win.stack.count(), 6)
                win.set_portal_enabled(True)   # 门户隐藏时 switch_to 会改到时间线
                for key in ("dashboard", "projects", "molds",
                            "shipping", "cpk", "srm"):
                    win.switch_to(key)
                    _app.processEvents()
                    self.assertEqual(win.current_key(), key)
                self.assertEqual(len(win.pages), 6)
                # 菜单齐全
                titles = [a.text() for a in win.menubar.actions()]
                self.assertEqual(len(titles), 4)
            finally:
                win.close()
                _app.processEvents()
                db.conn.close()

    def test_global_search_filter_no_requery(self):
        from projects_ui.global_search_dialog import GlobalSearchDialog
        calls = []

        class FakeService:
            last_errors = []

            def search(self, query):
                calls.append(query)
                return []

        dlg = GlobalSearchDialog(FakeService())
        try:
            dlg.search_edit.setText("abc")
            dlg.refresh_results()
            self.assertTrue(_wait_until(lambda: calls == ["abc"]))
            self.assertTrue(_wait_until(
                lambda: "未找到" in dlg.status_label.text()))
            dlg.type_filter.setCurrentIndex(1)      # 切筛选只过滤缓存
            _app.processEvents()
            self.assertEqual(calls, ["abc"])
        finally:
            dlg.close()

    def test_health_check_runs_in_background(self):
        from projects_ui.health_dialog import HealthDialog
        with tempfile.TemporaryDirectory() as tmp:
            dlg = HealthDialog(Path(tmp))
            try:
                dlg.run_check()
                self.assertTrue(dlg._busy)          # 立即返回，不阻塞
                self.assertFalse(dlg.btn_check.isEnabled())
                self.assertTrue(_wait_until(lambda: not dlg._busy))
                self.assertIsNotNone(dlg.report)
                self.assertTrue(dlg.btn_export.isEnabled())
            finally:
                dlg.close()

    def test_kpi_card_keyboard(self):
        from projects_ui.dashboard_page import KpiCard
        card = KpiCard("待办")
        hits = []
        card.clicked.connect(lambda: hits.append(1))
        card.make_clickable()
        self.assertEqual(card.focusPolicy(), Qt.FocusPolicy.StrongFocus)
        self.assertEqual(card.accessibleName(), "待办")
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Space):
            card.keyPressEvent(QKeyEvent(
                QKeyEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier))
        self.assertEqual(len(hits), 2)

    def test_day_dialog_stays_open_after_done(self):
        from projects_core.todos import TodoStore
        from projects_ui import dashboard_page as dp
        with tempfile.TemporaryDirectory() as tmp:
            todos = TodoStore(Path(tmp))
            t1 = todos.add("第一条", due=date.today().isoformat())
            t2 = todos.add("第二条", due=date.today().isoformat())
            evs = [SimpleNamespace(tid=t.id, text=t.text, raw=[t])
                   for t in (t1, t2)]
            orig = dp.Msg.ask
            dp.Msg.ask = staticmethod(lambda *a, **k: True)
            try:
                dlg = dp.DayDialog("测试", date.today(), evs, todos)
                dlg.show()
                _app.processEvents()
                btns = [b for b in dlg.findChildren(QPushButton)
                        if b.text() == "标记完成"]
                self.assertEqual(len(btns), 2)
                btns[0].click()
                _app.processEvents()
                self.assertTrue(dlg.isVisible())    # 不强制关闭
                self.assertTrue(dlg.changed)
                self.assertFalse(btns[0].isEnabled())
                self.assertTrue(btns[1].isEnabled())   # 还能继续处理
                dlg.close()
            finally:
                dp.Msg.ask = orig

    def test_mold_search_debounced(self):
        from projects_ui.mold_page import MoldPage
        with tempfile.TemporaryDirectory() as tmp:
            page = MoldPage(Path(tmp), None)
            try:
                page.show()
                _app.processEvents()
                rows_before = page.table.rowCount()
                page.search.setText("不存在的模具xyz")
                # 防抖期内不立即刷新
                self.assertEqual(page.table.rowCount(), rows_before)
                self.assertTrue(_wait_until(
                    lambda: page.empty_hint.isVisible(), timeout=2))
            finally:
                page.close()

    def test_mobile_dialog_card_stylesheet_valid(self):
        from PySide6.QtWidgets import QFrame
        from projects_ui.mobile_dashboard_dialog import MobileDashboardDialog
        dlg = MobileDashboardDialog(
            lambda ids=None: {"generated_at": "x", "projects": []},
            None, projects=[(1, "甲")])
        try:
            cards = [f for f in dlg.findChildren(QFrame)
                     if f.objectName() == "card"]
            self.assertTrue(cards)
            for card in cards:
                self.assertNotIn("}}", card.styleSheet())
        finally:
            dlg.close()


if __name__ == "__main__":
    unittest.main()
