"""GUI 回归测试公共设施：离屏渲染 + 临时数据目录 + 截图取证。

运行方式（在包目录下）：
    python -m unittest discover -s tests -v

说明：
- 全部用例在 Qt offscreen 平台运行，不需要显示器，可在服务器/CI 上跑；
- 每个用例用独立的临时数据根，结束后自动清理；
- 失败时把当前窗口截图写到 tests/_artifacts/，便于定位是哪个页面。
"""

from __future__ import annotations

import os
import sys
import shutil
import unittest
import uuid
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


def get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    app.setApplicationName("PMWorkbench")
    return app


def pump(ms: int = 30) -> None:
    """让事件循环跑一小会儿：布局、延迟回调、后台线程回调都会在这里落地。"""
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()
    QCoreApplication.processEvents()


ARTIFACTS = ROOT / "tests" / "_artifacts"


class UITestCase(unittest.TestCase):
    """带临时数据目录的 UI 用例基类。"""

    @classmethod
    def setUpClass(cls):
        cls.app = get_app()
        # 不用系统 %TEMP%：受限环境里那里可能禁止建目录。
        # 统一放到包内 tests/_tmp，用完即删，也不污染用户数据目录。
        base = ROOT / "tests" / "_tmp"
        base.mkdir(parents=True, exist_ok=True)
        cls.tmp = base / uuid.uuid4().hex[:8]
        cls.tmp.mkdir(parents=True, exist_ok=True)
        cls.root = cls.tmp / "data"
        cls.root.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        from projects_core.database import ProjectDatabase
        from projects_core.settings import AppSettings

        self.db = ProjectDatabase(self.root)
        self.settings = AppSettings(self.root)

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass

    def build_window(self):
        from projects_ui.shell import ShellWindow
        win = ShellWindow(self.db, self.root)
        win.resize(1440, 900)
        win.show()
        pump(60)
        return win

    def artifact(self, win, name: str) -> Path:
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        path = ARTIFACTS / f"{name}.png"
        win.grab().save(str(path))
        return path

    def assert_page_builds(self, win, page_id: str):
        """切到某页、刷新、断言不抛异常且有可见内容区。"""
        win.switch_to(page_id)
        pump(40)
        page = win.pages[page_id]
        self.assertIsNotNone(page)
        self.assertGreater(page.width(), 200, f"{page_id} 宽度异常")
        self.assertGreater(page.height(), 200, f"{page_id} 高度异常")
        return page
