"""流程级回归：造一份真实数据后，走“项目 → 明细 → 发货 → 设置”主路径。"""

from __future__ import annotations

import unittest
from datetime import date, timedelta

from ui_support import UITestCase, pump


def make_project(db):
    from projects_core.models import Milestone, Part, Project

    p = Project(name="回归测试项目", customer="测试客户", status="在研")
    part = Part(part_no="P-001", part_name="上盖")
    p.milestones.append(Milestone(name="T1 设计冻结",
                                  date=(date.today() + timedelta(days=30)).isoformat(),
                                  note="回归", deliverables="2D 图"))
    p.parts.append(part)
    db.upsert_project(p)
    return p


class TestFlows(UITestCase):
    def test_project_list_shows_created_project(self):
        win = self.build_window()
        try:
            make_project(self.db)
            win.switch_to("projects")
            pump(60)
            page = win.pages["projects"]
            page.refresh()
            pump(60)
            # 列表项是自定义卡片（setItemWidget），item.text() 为空，按卡片断言
            self.assertGreaterEqual(page.project_list.count(), 1)
            card = page.project_list.itemWidget(page.project_list.item(0))
            self.assertIsNotNone(card)
            self.assertEqual(card.project.name, "回归测试项目")
            self.assertIn("1", page.list_title.text())
        finally:
            win.close()
            pump(20)

    def test_settings_dialog_has_push_channels(self):
        from projects_ui.settings_dialog import SettingsDialog

        dlg = SettingsDialog(self.settings, None, parent=None)
        try:
            kinds = [dlg.kind_combo.itemData(i) for i in range(dlg.kind_combo.count())]
            self.assertEqual(kinds, ["wecom", "dingtalk", "pushplus", "serverchan"])
            # 操作人（单人使用）已按用户要求移除：设置里不应再出现该输入框
            self.assertFalse(hasattr(dlg, "operator_edit"))
            self.assertTrue(dlg.btn_help_remind.isEnabled())
        finally:
            dlg.deleteLater()
            pump(20)

    def test_ship_dialog_builds(self):
        from projects_core.shipping import ShipStore
        from projects_core.history import History
        from projects_ui.shipping_page import ShipDialog

        store = ShipStore(self.root / "发货台账.json",
                          History(self.root / "history.json"))
        dlg = ShipDialog(store, self.db, parent=None)
        try:
            self.assertTrue(dlg.windowTitle())
        finally:
            dlg.deleteLater()
            pump(20)

    def test_ship_delete_goes_to_trash(self):
        """删发货记录走回收站（C26 统一删除策略），删错了能恢复。"""
        from projects_core.shipping import ShipStore
        from projects_core.history import History
        from projects_core import trash
        from projects_ui.shipping_page import ShippingPage

        store = ShipStore(self.root / "发货台账.json",
                          History(self.root / "history.json"))
        d = store.load()
        d["items"].append({"id": "SHP-1", "project": "回归项目", "customer": "客户"})
        store.save(d)

        page = ShippingPage(store, self.db)
        page.current = {"id": "SHP-1", "project": "回归项目", "customer": "客户"}

        import unittest.mock as mock
        with mock.patch("projects_ui.shipping_page.Msg.ask", return_value=True):
            page._delete()
        pump(60)

        remaining = [r["id"] for r in store.load().get("items", [])]
        self.assertNotIn("SHP-1", remaining)
        kinds = [e.get("kind") for e in trash.entries(self.root)]
        self.assertIn("ship", kinds)
        page.deleteLater()
        pump(20)
