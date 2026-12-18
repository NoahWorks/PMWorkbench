"""Ctrl+K 风格全局搜索对话框：项目、门户、模具、发货、报告与待办。

外壳负责创建对话框并接收 ``navigate(target, location)``；本模块不反向依赖外壳。
"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

from PySide6.QtCore import QEvent, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QCompleter, QDialog, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout, QWidget,
)

from projects_core.archiver import Archiver
from projects_core.database import ProjectDatabase
from projects_core.errtext import explain
from projects_core.global_search import GlobalSearchService, SearchResult
from projects_core.molds import MoldStore
from projects_core.reports import ReportArchiver
from projects_core.shipping import ShipStore
from projects_core.srm import Store as SrmStore
from projects_core.todos import TodoStore
from .theme import C, FS, RAD, SP
from .widgets import alive
from .worker import Worker

# O14：按类型筛选（下拉里显示中文，data 存分组键）
_TYPE_FILTERS = [
    ("全部类型", ""),
    ("项目", "project"),
    ("零件", "part"),
    ("门户 SRM", "srm"),
    ("模具", "mold"),
    ("发货", "shipping"),
    ("CPK 报告", "cpk"),
    ("待办", "todo"),
]
_KIND_GROUP = {
    "project": "project",
    "part": "part",
    "srm_part": "srm",
    "srm_item": "srm",
    "mold": "mold",
    "shipping": "shipping",
    "cpk": "cpk",
    "todo_manual": "todo",
    "todo_auto": "todo",
}
_HISTORY_LIMIT = 8


def _path_of(obj, attr: str) -> Path | None:
    value = getattr(obj, attr, None)
    if isinstance(value, (str, os.PathLike)) and str(value).strip():
        return Path(value)
    return None


def _service_paths(service) -> tuple | None:
    """主线程提取各数据源路径；任一缺失/类型不对返回 None，走替身回退路径。"""
    db_root = _path_of(getattr(service, "db", None), "root")
    srm_path = _path_of(getattr(service, "srm_store", None), "path")
    ship_path = _path_of(getattr(service, "ship_store", None), "path")
    mold_root = _path_of(getattr(service, "mold_store", None), "root")
    todo_path = _path_of(getattr(service, "todo_store", None), "path")
    report_root = _path_of(getattr(service, "report_archiver", None), "root")
    if None in (db_root, srm_path, ship_path, mold_root, todo_path, report_root):
        return None
    today = getattr(service, "today", None)
    if not isinstance(today, date):
        today = None
    return (db_root, srm_path, ship_path, mold_root, todo_path.parent,
            report_root, today)


def _search_in_background(paths, query: str, service):
    """子线程执行搜索，返回 (结果, 数据源错误列表)。

    主线程的 db/srm_store 是 check_same_thread 的 sqlite 连接，不能跨线程用，
    所以按路径新建独立 store 构造新服务再查、关连接；paths 为 None
    （测试替身等拿不到路径）时才直接调原 service.search。
    """
    if paths is None:
        found = service.search(query)
        return found, list(getattr(service, "last_errors", []) or [])
    db_root, srm_path, ship_path, mold_root, todo_root, report_root, today = paths
    db = ProjectDatabase(db_root)
    srm_store = None
    try:
        srm_store = SrmStore(str(srm_path))
        service2 = GlobalSearchService(
            db, srm_store=srm_store, ship_store=ShipStore(ship_path),
            report_archiver=ReportArchiver(
                db, Archiver(db, report_root), report_root),
            todo_store=TodoStore(todo_root), mold_store=MoldStore(mold_root),
            today=today)
        found = service2.search(query)
        return found, list(service2.last_errors)
    finally:
        for store in (srm_store, db):
            if store is not None:
                try:
                    store.close()
                except Exception:  # noqa: BLE001  关连接失败不掩盖搜索结果
                    pass


class _ResultRow(QWidget):
    """类型徽章 + 主标题 + 来源摘要；鼠标事件留给 QListWidget 处理。"""

    def __init__(self, result: SearchResult, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 7, 12, 7)
        layout.setSpacing(10)

        badge = QLabel(result.type_label)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setFixedWidth(76)
        badge.setStyleSheet(
            f"background: {C['accent_soft']}; color: {C['accent']}; border: none;"
            f"border-radius: {RAD['control']}px; padding: 3px 5px;"
            f"font-size: {FS['caption']}px; font-weight: 600;")
        badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)

        text = QWidget()
        text.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        column = QVBoxLayout(text)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(3)
        title = QLabel(result.title)
        title.setStyleSheet(
            f"color: {C['text']}; background: transparent; border: none;"
            f"font-size: {FS['body']}px; font-weight: 600;")
        title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        title.setToolTip(result.title)
        column.addWidget(title)
        subtitle = QLabel(result.subtitle or "—")
        subtitle.setStyleSheet(
            f"color: {C['text_sub']}; background: transparent; border: none;"
            f"font-size: {FS['caption']}px;")
        subtitle.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        subtitle.setToolTip(result.subtitle)
        column.addWidget(subtitle)
        layout.addWidget(text, 1)


class GlobalSearchDialog(QDialog):
    """跨模块搜索与快捷跳转。

    ``navigate`` 的 target 只会是 projects / srm / shipping / cpk / timeline。
    选择结果时先发出信号，再关闭对话框；外壳可在同一次调用中完成页面定位。
    """

    navigate = Signal(str, dict)

    def __init__(self, service: GlobalSearchService, parent=None):
        super().__init__(parent)
        self.service = service
        self._results: list[SearchResult] = []
        self._found: list[SearchResult] = []   # 上次查询未筛选结果，类型筛选只过滤它
        self._found_query = ""
        self._errors: list[str] = []
        self._generation = 0                   # 每次新查询递增，过期结果丢弃
        self._searching = False                # 单飞：同时只跑一个后台搜索
        self._pending: tuple[int, str] | None = None  # 搜索中又来的最新查询
        self._inflight: tuple[int, str] = (0, "")
        self._worker: Worker | None = None
        self.setWindowTitle("全局搜索")
        self.setModal(True)
        self.resize(720, 540)
        self.setMinimumSize(560, 380)
        self.setStyleSheet(f"QDialog {{ background: {C['bg']}; }}")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(SP["lg"], SP["lg"], SP["lg"], SP["md"])
        outer.setSpacing(SP["sm"])

        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("globalSearchInput")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setPlaceholderText("搜索项目、零件号、门户事项、模具、发货、CPK 报告或待办")
        self.search_edit.setMinimumHeight(46)
        self.search_edit.setStyleSheet(f"""
            QLineEdit#globalSearchInput {{
                background: {C['card']}; color: {C['text']};
                border: 1px solid {C['border_strong']}; border-radius: {RAD['card']}px;
                padding: 8px 14px; font-size: {FS['title']}px;
            }}
            QLineEdit#globalSearchInput:focus {{ border: 2px solid {C['accent']}; }}
        """)
        self.search_edit.installEventFilter(self)
        search_row = QHBoxLayout()
        search_row.setSpacing(SP["sm"])
        search_row.addWidget(self.search_edit, 1)
        self.type_filter = QComboBox()
        self.type_filter.setToolTip("只显示某一类结果；筛选不会重新查询数据源")
        for label, key in _TYPE_FILTERS:
            self.type_filter.addItem(label, key)
        self.type_filter.setMinimumHeight(40)
        self.type_filter.setMinimumWidth(132)
        self.type_filter.currentIndexChanged.connect(self._on_filter_changed)
        search_row.addWidget(self.type_filter)
        outer.addLayout(search_row)

        self._history = self._load_history()
        completer = QCompleter(self._history, self)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.search_edit.setCompleter(completer)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(
            f"color: {C['text_sub']}; background: transparent; border: none;"
            f"font-size: {FS['caption']}px; padding: 2px 4px;")
        outer.addWidget(self.status_label)

        self.result_list = QListWidget()
        self.result_list.setObjectName("globalSearchResults")
        self.result_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.result_list.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.result_list.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.result_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.result_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.result_list.setStyleSheet(f"""
            QListWidget#globalSearchResults {{
                background: {C['card']}; border: 1px solid {C['border']};
                border-radius: {RAD['card']}px; outline: none; padding: 4px;
            }}
            QListWidget#globalSearchResults::item {{
                background: transparent; border: none; border-radius: {RAD['control']}px;
                margin: 2px 0;
            }}
            QListWidget#globalSearchResults::item:hover {{ background: {C['card_alt']}; }}
            QListWidget#globalSearchResults::item:selected {{
                background: {C['accent_soft']}; border: none;
            }}
        """)
        self.result_list.itemActivated.connect(self._activate_item)
        outer.addWidget(self.result_list, 1)

        footer = QLabel("↑↓ 选择　Enter 打开　Esc 关闭")
        footer.setAlignment(Qt.AlignmentFlag.AlignRight)
        footer.setStyleSheet(
            f"color: {C['text_faint']}; background: transparent; border: none;"
            f"font-size: {FS['caption']}px; padding: 0 4px;")
        outer.addWidget(footer)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(140)
        self._timer.timeout.connect(self.refresh_results)
        self.search_edit.textChanged.connect(self._on_text_changed)
        self._focus_shortcut = QShortcut(QKeySequence("Ctrl+K"), self)
        self._focus_shortcut.activated.connect(self._focus_search)
        self.refresh_results()

    def _focus_search(self) -> None:
        self.search_edit.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.search_edit.selectAll()

    def showEvent(self, event) -> None:  # noqa: N802  Qt 接口名
        super().showEvent(event)
        QTimer.singleShot(0, self._focus_search)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802  Qt 接口名
        if obj is self.search_edit and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                self._move_selection(-1 if key == Qt.Key.Key_Up else 1)
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if self._timer.isActive():
                    self._timer.stop()
                    self.refresh_results()
                if self._searching or self._pending is not None:
                    # 最新结果还没回来，不激活旧列表，避免跳到过期结果
                    self.status_label.setText("搜索中…请等结果刷新后再按 Enter 打开")
                    return True
                self._activate_current()
                return True
        return super().eventFilter(obj, event)

    def _move_selection(self, delta: int) -> None:
        if not self._results:
            return
        row = self.result_list.currentRow()
        row = 0 if row < 0 and delta > 0 else len(self._results) - 1 if row < 0 else row + delta
        row = max(0, min(len(self._results) - 1, row))
        self.result_list.setCurrentRow(row)
        self.result_list.scrollToItem(self.result_list.item(row))

    def _load_history(self) -> list[str]:
        try:
            raw = QSettings("PMWorkbench", "PMWorkbench").value(
                "search/history", [], type=list) or []
        except Exception:  # noqa: BLE001  历史记录失败不影响搜索
            raw = []
        return [str(x) for x in raw if str(x).strip()][:_HISTORY_LIMIT]

    def _remember_query(self, query: str) -> None:
        """把用过的关键词存进本机历史（最近在前，去重，最多 8 条）。"""
        text = query.strip()
        if len(text) < 2:
            return
        history = [x for x in self._history if x != text]
        history.insert(0, text)
        self._history = history[:_HISTORY_LIMIT]
        try:
            QSettings("PMWorkbench", "PMWorkbench").setValue(
                "search/history", self._history)
        except Exception:  # noqa: BLE001
            pass
        completer = self.search_edit.completer()
        if completer is not None:
            completer.model().setStringList(self._history)

    def _on_text_changed(self, _text: str) -> None:
        self._timer.start()

    def _on_filter_changed(self, _index: int) -> None:
        # 类型筛选只过滤已有结果，不重新查询数据源
        self._apply_filter()

    def refresh_results(self) -> None:
        """触发一次后台查询（单飞）；空查询不启动搜索，只显示使用提示。"""
        query = self.search_edit.text()
        self._generation += 1
        if not query.strip():
            self._pending = None
            self._found = []
            self._found_query = query
            self._errors = []
            self._apply_filter()
            return
        if self._searching:
            # 单飞：只记最新待查，当前搜索完成后立刻跑它，中间结果丢弃
            self._pending = (self._generation, query)
            self.status_label.setText("搜索中…")
            return
        self._start_search(self._generation, query)

    def _start_search(self, generation: int, query: str) -> None:
        self._searching = True
        self._inflight = (generation, query)
        self.status_label.setText("搜索中…")
        # 路径在主线程提取，子线程只拿路径新建独立连接，不碰主线程 sqlite
        worker = Worker(_search_in_background, _service_paths(self.service),
                        query, self.service)
        self._worker = worker
        worker.done.connect(self._on_search_done,
                            Qt.ConnectionType.QueuedConnection)
        worker.start()

    def _on_search_done(self, result, error) -> None:
        self._searching = False
        if not alive(self):
            return
        generation, query = self._inflight
        if self._pending is not None:
            pending, self._pending = self._pending, None
            self._start_search(*pending)   # 本次结果已过期，直接跑最新查询
            return
        if generation != self._generation:
            return  # 已被空查询等新状态取代，丢弃过期结果
        if error is not None:
            self._found = []
            self._errors = [f"搜索暂不可用：{explain(error)}"]
        else:
            found, errors = result
            self._found = list(found)
            self._errors = list(errors)
        self._found_query = query
        self._apply_filter()

    def _apply_filter(self) -> None:
        """按类型筛选过滤上次查询的缓存结果并重建列表，不重新查询。"""
        group = str(self.type_filter.currentData() or "")
        found = self._found
        if group:
            found = [r for r in found if _KIND_GROUP.get(r.kind, r.kind) == group]
        self._results = found

        self.result_list.clear()
        for result in self._results:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, result)
            item.setToolTip(f"{result.type_label} · {result.title}\n{result.subtitle}")
            item.setSizeHint(QSize(0, 66))
            self.result_list.addItem(item)
            row = _ResultRow(result)
            self.result_list.setItemWidget(item, row)
            item.setSizeHint(row.sizeHint().expandedTo(QSize(0, 62)))

        if not self._found_query.strip():
            message = "输入关键词开始搜索；多个关键词用空格分隔，零件号支持前缀匹配。"
        elif not self._results:
            message = ("当前类型下没有匹配结果，可在右侧切换为「全部类型」。"
                       if group else "未找到匹配结果，请尝试缩短关键词或更换零件号。")
        else:
            message = f"找到 {len(self._results)} 条结果"
            if group:
                message += f"（已按「{self.type_filter.currentText()}」筛选）"
        errors = self._errors
        if errors:
            message += f"；{len(errors)} 个数据源暂不可用，其余结果仍可打开"
            self.status_label.setToolTip("\n".join(errors))
        else:
            self.status_label.setToolTip("")
        if self._searching and self.search_edit.text().strip():
            message = "搜索中…"   # 搜索中切换筛选：旧计数已过期，只提示进行中
        self.status_label.setText(message)
        self.result_list.setVisible(bool(self._results))
        if self._results:
            self.result_list.setCurrentRow(0)

    def current_result(self) -> SearchResult | None:
        item = self.result_list.currentItem()
        result = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return result if isinstance(result, SearchResult) else None

    def _activate_item(self, item: QListWidgetItem) -> None:
        if self._searching or self._pending is not None:
            self.status_label.setText("搜索中…请等结果刷新后再打开")
            return
        result = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(result, SearchResult):
            self._remember_query(self.search_edit.text())
            self.navigate.emit(result.target, dict(result.location))
            self.accept()

    def _activate_current(self) -> None:
        if self._searching or self._pending is not None:
            self.status_label.setText("搜索中…请等结果刷新后再打开")
            return
        result = self.current_result()
        if result is not None:
            self._remember_query(self.search_edit.text())
            self.navigate.emit(result.target, dict(result.location))
            self.accept()


__all__ = ["GlobalSearchDialog"]
