"""页面级回归：每个主导航页都能空态构建、切换、刷新，不抛异常。"""

from __future__ import annotations

import unittest

from ui_support import UITestCase, pump


class TestPages(UITestCase):
    PAGE_IDS = ("dashboard", "projects", "srm", "molds", "shipping", "cpk")

    def test_all_pages_build(self):
        win = self.build_window()
        try:
            for pid in self.PAGE_IDS:
                with self.subTest(page=pid):
                    try:
                        page = self.assert_page_builds(win, pid)
                        self.assertTrue(page.isVisible() or page.isEnabled())
                    except Exception:
                        self.artifact(win, f"fail_page_{pid}")
                        raise
        finally:
            win.close()
            pump(20)

    def test_pages_survive_resize(self):
        """窄窗口/大窗口各切一遍：布局重排不能崩（U14/U19/U30 回归点）。"""
        win = self.build_window()
        try:
            for w, h in ((1100, 760), (1920, 1080)):
                win.resize(w, h)
                pump(30)
                for pid in self.PAGE_IDS:
                    with self.subTest(size=(w, h), page=pid):
                        win.switch_to(pid)
                        pump(30)
        finally:
            win.close()
            pump(20)
