"""应用外壳：左侧导航栏 + 页面栈。窗口边框/拖拽缩放沿用 FramelessWindow。

共享对象只建一份：发货台账、变更历史、设置、模板与归档服务。
"""

from __future__ import annotations

import inspect
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QActionGroup, QDesktopServices, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QMenuBar, QProgressBar,
    QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from projects_core import office
from projects_core.archiver import Archiver
from projects_core.database import ProjectDatabase
from projects_core import history as HistoryFile
from projects_core.history import History
from projects_core.reports import ReportArchiver
from projects_core.settings import AppSettings
from projects_core import shipping as ShipFile
from projects_core.shipping import ShipStore
from projects_core.version import DataVersion
from .cpk_page import CpkPage
from projects_core.todos import TodoStore
from .dashboard_page import DashboardPage
from .lanshare_dialog import LanShareDialog
from .main_window import MainWindow
from .mold_page import MoldPage
from .settings_dialog import SettingsDialog
from .shipping_page import ShippingPage
from projects_core.srm import Store as SrmStore
from projects_core.srm.settings import SrmConfig
from .srm_page import SrmPage
from . import msg as Msg
from . import theme as Theme
from .theme import C, build_qss
from .worker import Worker
from .titlebar import FramelessWindow
from .worker import Worker, running as _running_threads, request_stop, wait_threads

NAV_ITEMS = [("srm", "门户"), ("dashboard", "时间线"), ("projects", "项目库"),
             ("molds", "模具开发"), ("shipping", "发货管理"), ("cpk", "CPK / PPK")]

#: 侧栏收起后只显示一个字（汉字宽度稳定，不用图标资源）
NAV_COMPACT = {"srm": "门", "dashboard": "线", "projects": "项",
               "molds": "模", "shipping": "发", "cpk": "C"}

NAV_WIDE, NAV_NARROW = 184, 56


class StoreOpenError(RuntimeError):
    """数据文件打不开。path 是出错的文件，original 是原始异常。

    由界面层捕获后统一处理：留底原文件、给出可读的中文提示，而不是让软件直接崩溃退出。
    """

    def __init__(self, path, original: BaseException):
        super().__init__(f"{path}：{original}")
        self.path = Path(path)
        self.original = original


class _OfficeProbe(QObject):
    """一次后台查找的回调载体。

    信号接到 lambda 时没有接收者对象，连接类型由发送方决定，回调可能在子线程里
    直接改界面；接到 QObject 的绑定方法才会排队到主线程，而且接收者销毁后连接
    自动断开，不会碰已删的控件。
    """

    def __init__(self, win, quick: bool):
        super().__init__(win)
        self._win, self._quick = win, quick
        self.thread_ref = None

    def on_done(self, exe, err):
        self._win._office_found(exe, self._quick)

    def on_finished(self):
        self._win._drop_finished_office_threads()


class ShellWindow(FramelessWindow):
    """PMWorkbench 主窗口：左导航 + 右侧页面栈。

    发货台账（ShipStore）、变更历史（History）、设置、模板与归档服务在此只建一份，各页共用。
    """

    #: 用户在外观菜单里选了另一套配色。色板要改就得重建整个界面
    #: （各页创建时把颜色写进了局部 setStyleSheet），由 app 层接手重建。
    scheme_change_requested = Signal(str)

    def __init__(self, db: ProjectDatabase, root: Path):
        """外壳：左侧导航 + 页面栈 + 标题栏，各页共享同一份数据版本号。"""
        super().__init__("PMWorkbench")
        self.setWindowTitle("PMWorkbench 项目模块")
        self.db, self.root = db, Path(root)
        self.settings = AppSettings(self.root)
        self.archiver = ReportArchiver(db, Archiver(db, self.root), self.root)
        self.soffice: str | None = None
        self._soffice_known = False    # set_soffice 是否已下发过（懒构建的页要补下发）
        self._soffice_pending = False  # 是否还在后台查找 LibreOffice
        self._exporting = False        # 周报/月报导出防重入（后台 Worker 期间禁用按钮）
        self._export_worker = None
        self._export_ctx: tuple[str, str] = ("周报", "")
        self._office_threads: list = []
        self._update_checking = False   # 检查更新防重入：同时只跑一个
        self._office_probes: list = []
        self._nav_collapsed = False
        self._nav_auto = False        # 当前折叠是否由窗口变窄自动触发
        self._nav_pref_collapsed = False   # 用户手动选过的侧栏状态（持久化用）
        self.setStyleSheet(build_qss())
        self.resize(1400, 860)
        self._notice_bar = NoticeBar(self)
        self.installEventFilter(self._notice_bar)

        # 标题栏下面一条菜单栏，再下面是「侧栏 + 页面栈」
        outer = QVBoxLayout(self.body)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.menubar = QMenuBar()
        self.menubar.setNativeMenuBar(False)
        outer.addWidget(self.menubar)

        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        outer.addWidget(row, 1)

        # ---------- 导航栏 ----------
        nav = QWidget()
        nav.setObjectName("nav")
        nav.setFixedWidth(NAV_WIDE)
        self.nav = nav
        nav_layout = QVBoxLayout(nav)
        nav_layout.setContentsMargins(8, 14, 8, 12)
        nav_layout.setSpacing(4)
        self.nav_buttons: dict[str, QPushButton] = {}
        for key, label in NAV_ITEMS:
            btn = QPushButton(label)
            btn.setObjectName("navBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, k=key: self.switch_to(k))
            nav_layout.addWidget(btn)
            self.nav_buttons[key] = btn

        # 门户页面默认隐藏；已配置过门户账号的老用户自动保持可见（迁移逻辑在 _portal_enabled）
        self._portal_shown = self._portal_enabled()
        self.nav_buttons["srm"].setVisible(self._portal_shown)
        nav_layout.addStretch()
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C['border']}; max-height: 1px; margin: 4px 10px;")
        nav_layout.addWidget(sep)
        self.btn_share = QPushButton("文件互传")
        self.btn_share.setObjectName("navBtn")
        self.btn_share.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_share.setToolTip("手机与电脑在同一局域网时，扫码互传文件")
        self.btn_share.clicked.connect(self._open_share)
        nav_layout.addWidget(self.btn_share)

        self.btn_mobile = QPushButton("手机看板")
        self.btn_mobile.setObjectName("navBtn")
        self.btn_mobile.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_mobile.setToolTip("同一局域网内用手机浏览器查看只读项目快照")
        self.btn_mobile.clicked.connect(self._open_mobile_dashboard)
        nav_layout.addWidget(self.btn_mobile)

        self.btn_weekly = QPushButton("导出周报")
        self.btn_weekly.setObjectName("navBtn")
        self.btn_weekly.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_weekly.setToolTip("导出带设计的 Excel 周报/月报（也可导出 Markdown）")
        self.btn_weekly.clicked.connect(self._export_weekly)
        nav_layout.addWidget(self.btn_weekly)

        self.btn_settings = QPushButton("设置")
        self.btn_settings.setObjectName("navBtn")
        self.btn_settings.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_settings.clicked.connect(self._open_settings)
        nav_layout.addWidget(self.btn_settings)
        layout.addWidget(nav)

        # ---------- 页面栈 ----------
        history = History(self.root / HistoryFile.FILENAME)
        self.ship_store = ShipStore(self.root / ShipFile.FILENAME, history)
        # 数据版本号：各页刷新前先比一下，数据没变就不重建控件
        self.version = DataVersion(db)
        # 门户数据与项目库共用一个连接：项目详情要按零件号显示门户进度，
        # 发货 / CPK 的零件号也从这里取候选
        srm_path = self.root / "valeo_srm.sqlite"
        try:
            self.srm_store = SrmStore(str(srm_path))
        except Exception as exc:      # noqa: BLE001  交给 app 层留底并提示，不直接崩溃
            raise StoreOpenError(srm_path, exc) from exc
        self.todo_store = TodoStore(self.root)
        # 页面懒构建：启动时只放占位控件进页面栈（顺序与 NAV_ITEMS 一致），
        # 首次切到某页才真正构建（见 _page），没打开过的页不占启动时间。
        # self.pages 只含已构建的页；纯刷新/比较类逻辑只处理已构建页，
        # 不要为了刷新把没打开过的页构建出来。
        self.pages: dict[str, QWidget] = {}
        self._placeholders: dict[str, QWidget] = {}
        self.stack = QStackedWidget()
        for key, _ in NAV_ITEMS:
            placeholder = QWidget()
            self._placeholders[key] = placeholder
            self.stack.addWidget(placeholder)
        layout.addWidget(self.stack, 1)

        self._build_menu()
        if self._portal_shown:
            # 例外：门户启用时急切构建门户页——它构造时就启动自动同步定时器，
            # 哪怕上次停在别的页，启动后也要照常自动同步，行为不能变。
            self._page("srm")
        self.switch_to("srm")       # 门户隐藏时 switch_to 会自动改到时间线页
        self._restore_window_state()   # 恢复上次的窗口大小与所在页面（会覆盖上面的默认页）
        self.resolve_office()       # 后台找 LibreOffice，不拖慢启动

    # 槽一律用绑定方法：lambda 没有接收者，跨线程信号会在工作线程里直接改界面。
    def _on_project_deleted(self, _pid) -> None:
        self._data_changed_elsewhere()

    def _go_srm(self) -> None:
        self.switch_to("srm")

    def _refresh_projects_page(self) -> None:
        # 纯刷新：项目库没构建过就不构建（它下次打开时会自己读最新数据）
        refresh = getattr(self.pages.get("projects"), "refresh", None)
        if callable(refresh):
            refresh()

    # ---------- 页面懒构建 ----------
    def _page(self, key: str) -> QWidget:
        """取页面，首次调用才构建：替换同索引的占位控件、挂版本号、连信号。

        用户动作/跳转类入口走这里（切页、菜单命令、搜索跳转）；
        纯刷新/比较类逻辑不要走这里，直接查 self.pages.get(key)。
        """
        page = self.pages.get(key)
        if page is not None:
            return page
        page = self._build_page(key)
        page.version = self.version
        self.pages[key] = page
        index = next(i for i, (k, _) in enumerate(NAV_ITEMS) if k == key)
        placeholder = self._placeholders.pop(key, None)
        was_current = placeholder is not None and self.stack.currentWidget() is placeholder
        if placeholder is not None:
            self.stack.removeWidget(placeholder)
            placeholder.deleteLater()
        self.stack.insertWidget(index, page)   # 保持与 NAV_ITEMS 相同的栈索引
        if was_current:
            self.stack.setCurrentWidget(page)
        self._connect_page(key, page)
        if key in ("cpk", "shipping") and self._soffice_known:
            # LibreOffice 已查到（或正在查）：补下发给刚构建的页
            page.set_soffice(self.soffice, self._soffice_pending)
        return page

    def _build_page(self, key: str) -> QWidget:
        """按原构造参数建一页（共享的 store/服务只在外壳建一份，各页共用）。"""
        if key == "srm":
            return SrmPage(self.db, self.root, srm_store=self.srm_store)
        if key == "dashboard":
            page = DashboardPage(self.db, self.root, todo_store=self.todo_store)
            page.set_ship_store(self.ship_store)
            page.set_srm_store(self.srm_store)
            return page
        if key == "projects":
            return MainWindow(self.db, self.root, srm_store=self.srm_store)
        if key == "molds":
            return MoldPage(self.root, self.db)
        if key == "shipping":
            page = ShippingPage(self.ship_store, self.db)
            page.set_services(self.archiver, self.settings)
            page.set_srm_store(self.srm_store)
            return page
        if key == "cpk":
            return CpkPage(self.db, self.archiver, srm_store=self.srm_store)
        raise KeyError(key)

    def _connect_page(self, key: str, page: QWidget) -> None:
        """页面构建时才连它自己的信号（原来在 __init__ 里一次性全连）。"""
        if key == "dashboard":
            # 在待办弹窗里新建了项目：项目库跟着刷新，否则看不到新项目
            page.projects_changed.connect(self._on_project_created_elsewhere)
            page.open_project_requested.connect(self._jump_to_project)
            page.open_shipping_requested.connect(self._jump_to_ship)
            page.open_part_requested.connect(self._show_part_in_srm)
            page.k_srm.clicked.connect(self._go_srm)
        elif key == "projects":
            page.project_deleted.connect(self._on_project_deleted)
            page.synced.connect(self._refresh_current)
        elif key == "srm":
            page.open_project_requested.connect(self._jump_to_part)
            # 门户同步完成后，项目库详情里的门户进度要跟着更新
            page.synced.connect(self._refresh_projects_page)
        elif key in ("cpk", "shipping"):
            # 生成的报告归档进项目后：项目库与时间线跟着刷新
            page.archived.connect(self._on_archived)

    # ---------- 菜单栏 ----------
    def _build_menu(self):
        """菜单是命令的第二入口。工具栏上看得见的东西这里都有，
        工具栏上不显眼的（切页、刷新、侧栏、外观）只有这里有。"""
        mb = self.menubar

        # ---- 文件 ----
        m = mb.addMenu("文件(&F)")
        self._add_action(m, "新建项目", "Ctrl+N", self._menu_new_project)
        self._add_action(m, "从门户导入…", "Ctrl+I", self._menu_import_srm)
        self._add_action(m, "从 Excel 批量导入项目…", None, self._menu_import_excel)
        m.addSeparator()
        self._add_action(m, "打开数据目录", "Ctrl+O", self._menu_open_root)
        m.addSeparator()
        self._add_action(m, "退出", "Ctrl+Q", self.close)

        # ---- 视图 ----
        m = mb.addMenu("视图(&V)")
        for i, (key, label) in enumerate(NAV_ITEMS, start=1):
            self._add_action(m, label, f"Ctrl+{i}",
                             lambda _c=False, k=key: self.switch_to(k))
        m.addSeparator()
        self.act_sidebar = self._add_action(m, "显示侧栏", "Ctrl+B",
                                            self._toggle_nav, checkable=True)
        self.act_sidebar.setChecked(True)
        self._add_action(m, "刷新当前页", "F5", self._menu_refresh)
        m.addSeparator()
        sub = m.addMenu("外观")
        grp = QActionGroup(self)
        grp.setExclusive(True)
        cur = Theme.current_scheme()
        self._scheme_actions: dict[str, QAction] = {}
        for name, label in (("auto", "跟随系统"), ("light", "浅色"), ("dark", "深色")):
            act = QAction(label, self, checkable=True)
            act.setChecked(cur == name)
            act.triggered.connect(lambda _c=False, n=name: self.scheme_change_requested.emit(n))
            grp.addAction(act)
            sub.addAction(act)
            self._scheme_actions[name] = act
        self.appearance_group = grp

        # ---- 工具 ----
        m = mb.addMenu("工具(&T)")
        self._add_action(m, "全局搜索…", "Ctrl+K", self._open_global_search)
        self._add_action(m, "数据健康中心…", "", self._open_health)
        self._add_action(m, "手机只读看板…", "", self._open_mobile_dashboard)
        self._add_action(m, "设置…", "Ctrl+,", self._open_settings)
        self._add_action(m, "文件互传", None, self._open_share)

        # ---- 帮助 ----
        m = mb.addMenu("帮助(&H)")
        self._add_action(m, "快捷键与操作说明", "F1", self._menu_shortcuts)
        self._add_action(m, "检查更新…", None, self._check_update)
        self._add_action(m, "关于 PMWorkbench", None, self._menu_about)

    def _add_action(self, menu, text, shortcut, slot, checkable=False) -> QAction:
        act = QAction(text, self)
        if checkable:
            act.setCheckable(True)
        if shortcut:
            act.setShortcut(QKeySequence(shortcut))
        act.triggered.connect(lambda _checked=False, fn=slot: fn())
        menu.addAction(act)
        return act

    def _menu_new_project(self):
        self.switch_to("projects")
        self._page("projects")._new_project()

    def _menu_import_srm(self):
        self.switch_to("projects")
        self._page("projects")._import_from_srm()

    def _menu_import_excel(self):
        """从 Excel 汇总表批量建项目：表头见 帮助 -> 导入模板说明。"""
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(
            self, "选择项目计划表", str(self.root), "Excel 工作簿 (*.xlsx *.xlsm)")
        if not path:
            return
        from projects_core import excel_import
        # 保持同步、不丢后台：import_excel 用的是主线程的 db 连接（sqlite 连接
        # 不能跨线程用），且读表、按现有项目去重、逐行写入是交织的。子线程另开
        # ProjectDatabase 虽能靠 WAL 并发写，但数据版本号取自主连接的
        # total_changes，后台写完版本号不变、其它页会按「没变化」跳过刷新；
        # 导入期间用户再改项目还可能与去重快照竞态重复建档。导入表通常不大，
        # 宁可保守同步。
        try:
            count, skipped = excel_import.import_excel(self.db, path)
        except ImportError:
            Msg.warn(self, "无法读取 Excel",
                     "当前运行环境缺少 openpyxl，无法读取 .xlsx。\n\n"
                     "请重新运行 Start.bat 让软件自动补齐依赖，或让维护人员处理。")
            return
        except ValueError as exc:
            Msg.error(self, "表格格式不对", str(exc))
            return
        except Exception as exc:      # noqa: BLE001  文件损坏/占用等
            Msg.error(self, "导入失败", f"读取「{Path(path).name}」时出错：\n{exc}")
            return
        if count:
            self.switch_to("projects")   # 切页已刷新一次
            self._page("projects").refresh()
        text = f"导入 {count} 个项目。"
        if skipped:
            text += f"\n\n以下 {len(skipped)} 行被跳过：\n" + "\n".join(skipped[:10])
            if len(skipped) > 10:
                text += "\n……"
        Msg.info(self, "批量导入完成", text)

    def _menu_open_root(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.root)))

    def _menu_refresh(self):
        """F5：当前页真的重读一次数据。

        多数页面的 refresh() 带版本号短路（数据没变就直接返回），F5 必须绕开它：
        带 force 参数的页面直接传 force=True；没有的页面把数据版本号加一，
        页面的版本号比对自然失效，同样会重读。
        """
        page = self.stack.currentWidget()
        refresh = getattr(page, "refresh", None)
        if not callable(refresh):
            return
        try:
            params = inspect.signature(refresh).parameters
        except (TypeError, ValueError):
            params = {}
        if "force" in params:
            refresh(force=True)
            return
        self.version.extra += 1
        refresh()

    def _open_health(self):
        from projects_ui.health_dialog import HealthDialog
        HealthDialog(self.root, self).exec()

    def _open_global_search(self):
        """跨项目、门户、模具、发货、报告与待办的统一搜索入口。"""
        from projects_core.global_search import GlobalSearchService
        from projects_core.molds import MoldStore
        from projects_ui.global_search_dialog import GlobalSearchDialog
        service = GlobalSearchService(
            self.db, srm_store=self.srm_store, ship_store=self.ship_store,
            report_archiver=self.archiver, todo_store=self.todo_store,
            # 只为搜索读模具数据：直接建 MoldStore，不要顺带构建整个模具页
            mold_store=MoldStore(self.root))
        dialog = GlobalSearchDialog(service, self)
        dialog.navigate.connect(self._navigate_search_result)
        dialog.exec()

    def _navigate_search_result(self, target: str, location: dict):
        if target == "projects" and location.get("project_id") is not None:
            self._jump_to_project(location["project_id"])
            return
        if target == "srm":
            self.switch_to("srm")
            self._page("srm").focus_item(location)
            return
        if target == "molds" and location.get("mold_id"):
            self.switch_to("molds")
            self._page("molds").select_mold(location["mold_id"])
            return
        if target == "shipping" and location.get("ship_id"):
            self._jump_to_ship(location["ship_id"])
            return
        if target == "cpk":
            self.switch_to("cpk")
            raw = str(location.get("path") or "")
            path = Path(raw) if raw else None
            if path is not None and not path.is_absolute():
                path = self.root / path
            if path is not None and path.is_file():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
            elif raw:
                self.show_notice("报告文件未找到，可能已被移动或清理")
            return
        if target == "timeline":
            self.switch_to("dashboard")

    def _on_project_created_elsewhere(self):
        """待办弹窗里新建了项目：项目库重读一次。

        项目库的 refresh() 不接受 force 参数（早先传了 force=True 必然报 TypeError），
        改为先把数据版本号加一，页面的版本号短路自然失效。
        """
        self.version.extra += 1
        page = self.pages.get("projects")   # 没构建过就不为刷新构建，打开时自会读新数据
        if page is not None:
            page.refresh()

    def _check_update(self, silent: bool = False, auto: bool = False):
        """从开发者仓库检查更新（后台线程，不卡界面）。

        silent=True 是启动自动检查：失败和新版本提示都走对话框，没新版本就不打扰；
        auto=True 会把「下载并升级」交给 UpdateDialog 倒计时自动执行。
        """
        if getattr(self, "_update_checking", False):
            # 已有一次在跑：不再叠线程。手动点击撞上静默自动检查时，
            # 把这次结果升级为可见（否则用户点了没任何反馈）；auto 语义保持原样
            if not silent and getattr(self, "_checking", None):
                self._checking["silent"] = False
            return
        from projects_core import updatecheck
        source = updatecheck.DEFAULT_REPO       # 固定开发者仓库，用户不可改
        self._update_checking = True
        self._checking = {"silent": silent, "auto": auto}
        self._update_worker = Worker(updatecheck.check, self.root, source)
        self._update_worker.done.connect(self._on_update_checked)
        self._update_worker.start()

    def auto_check_update(self):
        """启动后与定时器调用：按设置的间隔静默检查一次。"""
        import datetime as _dt
        if not self.settings.get("update_auto_check", True):
            return
        try:
            hours = max(1, int(self.settings.get("update_check_hours", 6) or 6))
        except (TypeError, ValueError):
            hours = 6
        last = str(self.settings.get("update_last_check", "") or "")
        try:
            prev = _dt.datetime.fromisoformat(last)
        except ValueError:
            prev = None
        if prev is not None and (_dt.datetime.now() - prev).total_seconds() < hours * 3600:
            return
        try:
            self.settings.set("update_last_check", _dt.datetime.now().isoformat(timespec="seconds"))
        except OSError:
            pass
        self._check_update(silent=True,
                           auto=bool(self.settings.get("update_auto_install", True)))

    def _on_update_checked(self, info, error):
        try:
            self._on_update_checked_inner(info, error)
        finally:
            self._update_checking = False

    def _on_update_checked_inner(self, info, error):
        from projects_core import app_version
        from projects_core import updatecheck
        from projects_core.errtext import explain
        from projects_ui.update_dialog import UpdateDialog
        silent = bool((getattr(self, "_checking", {}) or {}).get("silent"))
        auto = bool((getattr(self, "_checking", {}) or {}).get("auto"))
        if error is not None:
            if not silent:
                Msg.error(self, "检查更新失败", explain(error))
            return
        remote = str((info or {}).get("version", "")).strip()
        current = app_version.__version__
        if not remote or not updatecheck.is_newer(remote, current):
            if not silent:
                Msg.info(self, "已是最新版本",
                         f"当前版本 v{current}" + (f"，更新源最新 v{remote}。" if remote else "。"))
            return
        UpdateDialog(self, self.root, info, auto=auto).exec()

    def _menu_about(self):
        from projects_core.app_version import version_text
        Msg.info(self, "关于", f"PMWorkbench 项目模块\n版本 {version_text()}\n\n"
                             f"数据目录：{self.root}")

    def _menu_shortcuts(self):
        Msg.info(self, "快捷键与操作说明",
                 "全局快捷键\n"
                 "  Ctrl+N      新建项目\n"
                 "  Ctrl+I      从门户导入项目\n"
                 "  Ctrl+O      打开数据目录\n"
                 "  Ctrl+K      全局搜索\n"
                 "  F5          刷新当前页（强制重读数据）\n"
                 "  F1          本说明\n\n"
                 "列表与对话框\n"
                 "  Enter       在结果列表里打开选中项\n"
                 "  Esc         关闭对话框 / 取消当前操作\n"
                 "  Delete      删除选中的发货记录或 CPK 行（均有二次确认）\n\n"
                 "Excel 批量导入项目（文件菜单）\n"
                 "  第一行表头：项目名称*、零件号、客户、阶段、计划完成日期、节点名称、节点日期、备注\n"
                 "  带 * 的列必填；同名项目会自动跳过，不会重复建档。\n\n"
                 "提示条\n"
                 "  红色错误提示不会自动消失，点击即可关闭。\n\n"
                 "自检与验收命令（在软件根目录的命令行里执行）\n"
                 "  python check_env.py                 检查 Python / 依赖是否齐全\n"
                 "  python -m compileall projects_core projects_ui main.py   语法自检\n"
                 "  详细验收步骤见「Windows实机验收.md」与「安装测试说明.txt」。")

    # ---------- 侧栏折叠 ----------
    def _toggle_nav(self):
        self.set_nav_collapsed(not self._nav_collapsed)

    def set_nav_collapsed(self, collapsed: bool, auto: bool = False):
        """auto=True 表示是窗口变窄触发的，用户手动切过之后不再自动改回来。"""
        self._nav_collapsed = bool(collapsed)
        if auto:
            self._nav_auto = bool(collapsed)
        else:
            # 只有用户亲手切的那次才记为持久化偏好：窗口变窄自动收起的不算，
            # 否则下次启动会按「小窗口」的状态把侧栏锁成收起的
            self._nav_auto = False
            self._nav_pref_collapsed = bool(collapsed)
        self.nav.setFixedWidth(NAV_NARROW if collapsed else NAV_WIDE)
        for key, label in NAV_ITEMS:
            btn = self.nav_buttons[key]
            btn.setText(NAV_COMPACT[key] if collapsed else label)
            btn.setToolTip(label if collapsed else "")
            self._repolish(btn, collapsed)
        for btn, label, short in ((self.btn_share, "文件互传", "传"),
                                  (self.btn_mobile, "手机看板", "看"),
                                  (self.btn_weekly, "导出周报", "报"),
                                  (self.btn_settings, "设置", "设")):
            if not (btn is self.btn_weekly and getattr(self, "_exporting", False)):
                btn.setText(short if collapsed else label)   # 导出中保持「生成中…」
            self._repolish(btn, collapsed)
        if hasattr(self, "act_sidebar"):
            self.act_sidebar.setChecked(not collapsed)

    @staticmethod
    def _repolish(btn, compact: bool):
        btn.setProperty("compact", "true" if compact else "false")
        btn.style().unpolish(btn)
        btn.style().polish(btn)

    # ---------- 供外部使用 ----------
    def current_key(self) -> str:
        """当前页面的 key，重建窗口时用来回到原页。按栈索引算，占位页也算当前页。"""
        index = self.stack.currentIndex()
        if 0 <= index < len(NAV_ITEMS):
            return NAV_ITEMS[index][0]
        return "srm"

    def resizeEvent(self, e):
        super().resizeEvent(e)
        # HIG sidebars.md：容器窗口缩小时自动收起侧栏，把宽度让给内容。
        # 只在自动态来回切，用户手动点过之后就不再插手
        w = self.width()
        if w < 1080 and not self._nav_collapsed:
            self.set_nav_collapsed(True, auto=True)
        elif w > 1240 and self._nav_collapsed and self._nav_auto:
            self.set_nav_collapsed(False, auto=True)

    # ---------- 窗口状态 ----------
    def _qsettings(self):
        from PySide6.QtCore import QSettings
        return QSettings("PMWorkbench", "ProjectsModule")

    def _restore_window_state(self) -> None:
        """恢复上次的窗口大小、位置与所在页面；首次启动用默认值。"""
        st = self._qsettings()
        geo = st.value("win/geometry")
        if geo is not None:
            try:
                self.restoreGeometry(geo)
            except (TypeError, RuntimeError):
                pass
        page = st.value("win/page", "", type=str)
        # 合法性按 NAV_ITEMS 判断：上次的页可能还没构建，switch_to 会触发构建
        if page and any(page == key for key, _ in NAV_ITEMS):
            self.switch_to(page)
        # 侧栏收起状态：上次手动收起过就保持收起（窗口变窄自动收起的不会存到这里）
        saved_collapsed = str(st.value("win/nav_collapsed", "false")).lower()
        if saved_collapsed in ("true", "1"):
            self.set_nav_collapsed(True)

    def _save_window_state(self) -> None:
        st = self._qsettings()
        try:
            st.setValue("win/geometry", self.saveGeometry())
        except RuntimeError:
            return
        index = self.stack.currentIndex()   # 按栈索引存，占位页也存得下
        if 0 <= index < len(NAV_ITEMS):
            st.setValue("win/page", NAV_ITEMS[index][0])
        # 侧栏收起状态同样要记住：之前只有切外观时才带过去，关软件重开就丢了
        st.setValue("win/nav_collapsed", bool(getattr(self, "_nav_pref_collapsed", False)))
        st.sync()

    def sync_scheme_check(self):
        """外观切换被取消时，把菜单里的勾选状态改回当前实际生效的配色。"""
        cur = Theme.current_scheme()
        for name, act in getattr(self, "_scheme_actions", {}).items():
            act.setChecked(name == cur)

    def closeEvent(self, event):  # noqa: N802  Qt 接口名
        self._save_window_state()
        # 后台线程必须先结束：窗口销毁后它们所属的界面对象已被回收，继续运行会直接终止程序；
        # 各页的收尾（保存输入到一半的内容、清理临时目录）也要排在后面，否则会拆掉线程正在用的东西
        if not self._await_threads(8000):
            event.ignore()
            return
        self._release_pages()
        # 关窗也要关门户库连接（dispose 只覆盖重建窗口路径）：Windows 上
        # 连接不关文件就被占用，备份/恢复/删除数据目录都会失败。
        try:
            self.srm_store.close()
        except Exception:      # noqa: BLE001  清理失败不该影响关窗
            pass
        super().closeEvent(event)

    def show_notice(self, text: str, level: str = "error"):
        """在窗口底部显示一条几秒后自动消失的提示（数据读取失败等）。

        level：error（默认，红）/ warn（黄）/ ok（绿）。成功类提示不要用红底。
        """
        bar = getattr(self, "_notice_bar", None)
        if bar is not None:
            bar.show_text(text, level=level)

    def _release_pages(self):
        """各页收尾：保存输入到一半的内容、释放自己占的资源。"""
        mobile = getattr(self, "_mobile_dashboard_dlg", None)
        if mobile is not None:
            mobile.close()
        for page in getattr(self, "pages", {}).values():   # 只含已构建页，没打开过的不用收尾
            fn = getattr(page, "dispose", None)
            if callable(fn):
                try:
                    fn()
                except Exception:      # noqa: BLE001  清理失败不该影响关窗
                    pass

    def dispose(self) -> bool:
        """重建窗口前释放自己占的资源（门户数据库连接、后台线程）。

        返回 False 表示后台任务未结束且用户选择继续等待：调用方应放弃本次重建，
        旧窗口保持原样。
        """
        self._save_window_state()
        for t in list(self._office_threads):
            try:
                t.cancel.set()
                t.wait(3000)
            except RuntimeError:
                pass
        self._office_threads.clear()
        # 门户同步 / CPK 生成 / 收货单生成 / 测试登录等后台线程：先取消再等待，全部结束后才拆窗口
        if not self._await_threads(8000):
            return False
        self._release_pages()
        try:
            self.srm_store.close()
        except Exception:
            pass
        return True

    # ---------- 后台线程收尾 ----------
    def _busy_dialog(self) -> QDialog:
        """等待后台任务期间显示的可见提示（不模态，不抢焦点）。"""
        dlg = QDialog(self)
        dlg.setWindowTitle("正在完成后台任务")
        dlg.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
        dlg.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        dlg.setModal(False)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(24, 20, 24, 18)     # 对话框标准边距
        lay.setSpacing(10)
        lab = QLabel("正在完成后台任务，请稍候…")
        lab.setStyleSheet(f"font-size: 13px; color: {C['text']}; border: none;")
        lay.addWidget(lab)
        bar = QProgressBar()
        bar.setRange(0, 0)                 # 未知总量：滚动
        bar.setFixedHeight(6)
        bar.setTextVisible(False)
        lay.addWidget(bar)
        dlg.setFixedWidth(320)
        host = self.frameGeometry().center()
        dlg.move(host.x() - 160, host.y() - 50)
        return dlg

    def _await_threads(self, wait_ms: int = 8000) -> bool:
        """等后台线程全部结束。返回 True 表示可以安全销毁窗口。

        等待期间显示「正在完成后台任务…」；超时后不静默销毁，改为明确询问用户
        「继续等待 / 仍要关闭」。仍有线程在跑时线程对象由 worker 模块持有，
        窗口销毁不会连带销毁它们。
        """
        if not _running_threads():
            return True
        if getattr(self, "_awaiting_threads", False):
            return False                       # 等待期间重入（例如又点了关闭）：先不销毁
        self._awaiting_threads = True
        try:
            request_stop()
            while True:
                if self._pump_until_idle(wait_ms):
                    return True
                box = Msg.CardMessage(
                    self, "仍有后台任务未完成",
                    "仍有后台任务没有结束。强制关闭可能丢失正在生成的结果，"
                    "例如正在生成的报告、正在同步的门户数据或正在转换的收货单。\n\n"
                    "选择「继续等待」会再等一轮；选择「仍要关闭」将立即关闭，"
                    "未完成的结果不会保留。",
                    "warn", [("继续等待", 0), ("仍要关闭", 1)], default=0, danger=True)
                box.exec()
                if box.choice == 1:
                    return True
                wait_ms = 15000
        finally:
            self._awaiting_threads = False

    def _pump_until_idle(self, wait_ms: int) -> bool:
        """分段等待并处理事件（保持提示可见）。返回 True 表示线程已全部结束。"""
        busy = self._busy_dialog()
        busy.show()
        try:
            deadline = time.monotonic() + max(0, wait_ms) / 1000.0
            while True:
                still = wait_threads(120)
                QApplication.processEvents()
                if not still:
                    return True
                if time.monotonic() >= deadline:
                    return False
        finally:
            busy.close()
            busy.deleteLater()

    # ---------- LibreOffice ----------
    def resolve_office(self):
        """先快速找（不扫盘）；找不到再后台扫各盘符。结果通过 set_soffice 下发给各页。"""
        self._run_office(office.find_soffice, self.settings.get("soffice_path", ""),
                         scan_drives=False, quick=True)

    def _run_office(self, *args, quick=False, **kw):
        thread = Worker(office.find_soffice, *args, **kw)
        # 完成回调必须接到 QObject 的绑定方法：接到 lambda 时连接类型由发送方决定，
        # 回调可能在子线程里直接改界面；绑定方法会排队到主线程，且接收者销毁后自动断开
        probe = _OfficeProbe(self, quick)
        probe.thread_ref = thread
        thread.done.connect(probe.on_done)
        thread.finished.connect(probe.on_finished)
        self._office_threads.append(thread)
        self._office_probes.append(probe)
        thread.start()

    def _drop_finished_office_threads(self):
        """查找线程结束后清理登记（已结束的线程与回调载体一起释放）。"""
        for t in list(self._office_threads):
            try:
                running = t.isRunning()
            except RuntimeError:
                running = False
            if not running:
                try:
                    self._office_threads.remove(t)
                except ValueError:
                    pass
        keep = []
        for probe in list(self._office_probes):
            thread = probe.thread_ref
            try:
                alive = thread is not None and thread.isRunning()
            except RuntimeError:
                alive = False
            if alive:
                keep.append(probe)
            else:
                probe.deleteLater()
        self._office_probes = keep

    def _office_found(self, exe, quick=False):
        from .widgets import alive
        if not alive(self):
            return
        if exe is None and quick:           # 快速查找落空 → 后台全盘扫描，期间显示「正在查找」
            self._run_office(self.settings.get("soffice_path", ""))
            self.set_soffice(None, pending=True)
            return
        self.set_soffice(exe)

    def set_soffice(self, exe: str | None, pending=False):
        self.soffice = exe
        self._soffice_known = True
        self._soffice_pending = bool(pending)
        # 只转发给已构建的页；没构建的在 _page 构建时按上面记的状态补下发
        for key in ("cpk", "shipping"):
            page = self.pages.get(key)
            if page is not None:
                page.set_soffice(exe, pending)

    def _open_mobile_dashboard(self):
        """打开手机只读快照；每次重新打开都会启动新服务并更换访问码。"""
        from projects_core.mobile_dashboard import build_snapshot
        from projects_ui.mobile_dashboard_dialog import MobileDashboardDialog
        old = getattr(self, "_mobile_dashboard_dlg", None)
        if old is not None and old.isVisible():
            old.raise_()
            old.activateWindow()
            return
        if old is not None:
            old.deleteLater()
        provider = lambda ids=None: build_snapshot(
            self.db, self.srm_store, self.ship_store, self.todo_store,
            only_project_ids=ids)
        try:
            projects = [(p.id, p.name) for p in self.db.list_projects() if p.id]
        except Exception:      # noqa: BLE001  项目列表取不到时仍可发布全部数据
            projects = []
        self._mobile_dashboard_dlg = MobileDashboardDialog(provider, self, projects)
        self._mobile_dashboard_dlg.show()

    def _export_weekly(self):
        """导出报表：默认 Excel 周报，可切换月报或 Markdown。"""
        if self._exporting:
            return                      # 已有一次导出在后台跑（按钮此时也是禁用状态）
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        act_week = menu.addAction("导出周报（Excel，带设计）")
        act_month = menu.addAction("导出月报（Excel，带设计）")
        menu.addSeparator()
        act_md = menu.addAction("导出 Markdown 周报（发群/邮件用）")
        chosen = menu.exec(self.btn_weekly.mapToGlobal(
            self.btn_weekly.rect().bottomLeft()))
        if chosen is act_week:
            self._export_report("周报")
        elif chosen is act_month:
            self._export_report("月报")
        elif chosen is act_md:
            self._export_weekly_md()

    def _srm_items_for_report(self) -> list[dict] | None:
        """门户事项；没配置或没数据时返回 None，报表就不出这一页。"""
        store = getattr(self, "srm_store", None)
        if store is None:
            return None
        try:
            from projects_core.srm import export as srm_export
            items = srm_export.summarize_items(store)
            return items or None
        except Exception:  # noqa: BLE001  报表不能因为门户库异常而失败
            return None

    def _export_report(self, period: str):
        """生成带视觉设计的 Excel 报表并打开（后台生成，不卡界面）。"""
        if self._exporting:
            return
        from projects_core.excel_report import write_report
        try:
            # 数据快照在主线程取：db / srm_store 是主线程的 sqlite 连接，
            # 不能拿到子线程里用；快照是纯数据对象，子线程只负责排版写文件
            projects = self.db.list_projects()
            ships = self.ship_store.list().get("items", [])
            srm_items = self._srm_items_for_report()
        except Exception as exc:      # noqa: BLE001  生成失败原因给用户看
            from projects_core.errtext import explain
            Msg.error(self, f"{period}生成失败", explain(exc))
            return
        self._start_export(
            write_report, (projects, ships, self.root),
            {"period": period, "srm_items": srm_items}, period,
            "Excel 已按汇报格式排版：KPI 卡片、图表、状态色、打印按页宽缩放，"
            "可直接发给客户或打印。")

    def _export_weekly_md(self):
        """导出 Markdown 周报（兼容旧用法），并打开所在文件夹（后台生成）。"""
        if self._exporting:
            return
        from projects_core.weekly import write_weekly
        try:
            projects = self.db.list_projects()          # 主线程取快照，同上
            ships = self.ship_store.list().get("items", [])
        except Exception as exc:      # noqa: BLE001  生成失败原因给用户看
            from projects_core.errtext import explain
            Msg.error(self, "周报生成失败", explain(exc))
            return
        self._start_export(write_weekly, (projects, ships, self.root), {},
                           "周报", "可以直接打开、复制内容或发到群里。")

    def _start_export(self, fn, args, kwargs, period: str, detail: str):
        """把写文件丢到后台 Worker；期间禁用导出按钮防重复点击。"""
        self._exporting = True
        self._export_ctx = (period, detail)
        self.btn_weekly.setEnabled(False)
        self.btn_weekly.setText("生成中…")
        self.show_notice(f"正在生成{period}，请稍候…", level="ok")
        worker = Worker(fn, *args, **kwargs)
        self._export_worker = worker
        # 回调接绑定方法并排队到主线程（lambda 没有接收者，可能在子线程改界面）
        worker.done.connect(self._export_done, Qt.ConnectionType.QueuedConnection)
        worker.start()

    def _export_done(self, path, error):
        """导出完成（主线程）：恢复按钮，成功弹窗并打开文件，失败给可读原因。"""
        from .widgets import alive
        if not alive(self):
            return
        period, detail = self._export_ctx
        self._exporting = False
        self._export_worker = None
        self.btn_weekly.setEnabled(True)
        self.btn_weekly.setText("报" if self._nav_collapsed else "导出周报")
        if error is not None:
            from projects_core.errtext import explain
            Msg.error(self, f"{period}生成失败", explain(error))
            return
        Msg.info(self, f"{period}已生成", f"文件已保存到：\n{path}\n\n{detail}")
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _open_share(self):
        """打开互传窗口；已经开着就提到前面。"""
        dlg = getattr(self, "_share_dlg", None)
        if dlg is not None and dlg.isVisible():
            dlg.raise_()
            dlg.activateWindow()
            return
        self._share_dlg = LanShareDialog(self.root, self.db,
                                        getattr(self.archiver, "archiver", None), self)
        self._share_dlg.show()

    def _open_settings(self):
        dlg = SettingsDialog(self.settings, known=self.soffice, parent=self,
                             on_changed=self._data_changed_elsewhere)
        if dlg.exec() == SettingsDialog.DialogCode.Accepted:
            self.resolve_office()
            reload_cfg = getattr(self.pages.get("cpk"), "reload_engine_settings", None)
            if callable(reload_cfg):
                reload_cfg()

    def _data_changed_elsewhere(self):
        """数据在别处被改动（回收站恢复等）：版本号加一，各页下次显示时按新数据重建。"""
        self.version.extra += 1
        self._refresh_current()

    def _refresh_current(self):
        """数据在别处变了（后台同步、报告归档）：当前正显示的页面立即刷新；其它页面下次切过去时按版本号自动刷新。"""
        current = self.stack.currentWidget()
        if current is self.pages.get("projects"):
            return                      # 项目页自己已经刷新过
        refresh = getattr(current, "refresh", None)
        if callable(refresh):
            refresh()

    def _on_archived(self):
        """报告归档进项目后：项目库和时间线都读一次新数据（数据没变化的页面会被版本号跳过，代价很小）。"""
        for key in ("projects", "dashboard"):
            # 只刷已构建的页，不要为了刷新把没打开过的页构建出来
            refresh = getattr(self.pages.get(key), "refresh", None)
            if callable(refresh):
                refresh()

    def _portal_enabled(self) -> bool:
        """门户页面是否显示。设置项缺失时按「已配置门户账号」迁移，老用户不受影响。"""
        value = self.settings.get("portal_visible", None)
        if value is None:
            try:
                value = SrmConfig(self.root).configured
            except Exception:      # noqa: BLE001  配置读不出来按未启用
                value = False
            self.settings.set("portal_visible", bool(value))
            try:
                self.settings.save()
            except OSError:
                pass
        return bool(value)

    def set_portal_enabled(self, enabled: bool) -> None:
        """设置页验证通过后调用：立即显示 / 隐藏门户入口。"""
        self._portal_shown = bool(enabled)
        btn = self.nav_buttons.get("srm")
        if btn is not None:
            btn.setVisible(self._portal_shown)
        if not self._portal_shown and self.stack.currentWidget() is self.pages.get("srm"):
            self.switch_to("dashboard")

    def switch_to(self, key: str):
        if key == "srm" and not self._portal_shown:
            key = "dashboard"
        page = self._page(key)          # 首次切到才构建（占位控件被替换）
        self.stack.setCurrentWidget(page)
        for k, btn in self.nav_buttons.items():
            btn.setChecked(k == key)
        refresh = getattr(page, "refresh", None)
        if callable(refresh):
            refresh()

    def _jump_to_project(self, project_id: int):
        self.switch_to("projects")
        self._page("projects").select_project_by_id(project_id, rescan=False)

    def _show_part_in_srm(self, part_no: str):
        """时间线点零件：切到门户页并选中该零件。"""
        self.switch_to("srm")
        self._page("srm").select_part(part_no)

    def _jump_to_part(self, part_no: str):
        """SRM 里双击零件：项目库有该零件则跳过去，没有则用 SRM 信息新建项目。"""
        for p in self.db.list_projects():
            if part_no in p.part_nos:
                self._jump_to_project(p.id)
                return
        self._create_project_from_srm(part_no)

    def _create_project_from_srm(self, part_no: str):
        from projects_core.models import Part, Project
        srm = self._page("srm")
        a = next((x for x in srm._summary if x["part_no"] == part_no), None)
        if not a:
            Msg.info(self, "新建项目", f"未找到零件 {part_no} 的门户数据。")
            return
        draft = Project(name=a["project"], customer="Valeo", status="在研",
                        parts=[Part(part_no=part_no, part_name=a["part_name"])])
        self.switch_to("projects")
        self._page("projects").new_project_from_draft(draft)

    def _jump_to_ship(self, ship_id: str):
        self.switch_to("shipping")
        self._page("shipping").focus_ship(ship_id)


class NoticeBar(QLabel):
    """主窗口底部的轻提示：显示几秒后自动消失，不挡操作。

    用于「数据文件读取失败」「门户数据暂不可用」这类需要让用户知道、
    但不值得弹窗打断输入的情况。
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("noticeBar")
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setWordWrap(True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self.hide()

    def eventFilter(self, obj, event):  # noqa: N802  Qt 接口名
        if event.type() == QEvent.Type.Resize:
            self._place()
        return super().eventFilter(obj, event)

    def _place(self):
        width = min(720, max(360, self.parentWidget().width() - 48))
        self.setFixedWidth(width)
        self.adjustSize()
        x = (self.parentWidget().width() - width) // 2
        self.move(x, max(8, self.parentWidget().height() - self.height() - 28))

    def show_text(self, text: str, seconds: int = 8, level: str = "error"):
        """level：error（默认）/ warn / ok。红底只用于真正的失败，成功提示用绿底。"""
        key = {"error": "danger", "warn": "warn", "ok": "success"}.get(level, "danger")
        self.setText(text)
        self.setStyleSheet(
            f"QLabel#noticeBar {{ background: {C[key + '_soft']}; color: {C[key]};"
            f" border: 1px solid {C[key]}; border-radius: 6px; padding: 6px 14px;"
            f" font-size: 13px; }}")
        self._place()
        self.show()
        self.raise_()
        # 错误提示不自动消失：一闪而过的红条等于没提示。改成常驻，点一下关掉。
        if level == "error":
            self._timer.stop()
            self.setToolTip("点击关闭")
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self._timer.start(seconds * 1000)

    def mousePressEvent(self, ev):  # noqa: N802  Qt 接口名
        if ev.button() == Qt.MouseButton.LeftButton:
            self.hide()
            self._timer.stop()
            return
        super().mousePressEvent(ev)
