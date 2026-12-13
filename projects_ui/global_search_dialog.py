"""Ctrl+K 风格全局搜索对话框：项目、门户、模具、发货、报告与待办。

外壳负责创建对话框并接收 ``navigate(target, location)``；本模块不反向依赖外壳。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QCompleter, QDialog, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout, QWidget,
)

from projects_core.errtext import explain
from projects_core.global_search import GlobalSearchService, SearchResult
from .theme import C, FS, RAD, SP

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
        self.type_filter.currentIndexChanged.connect(lambda *_: self.refresh_results())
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
        self.search_edit.textChanged.connect(lambda *_: self._timer.start())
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

    def refresh_results(self) -> None:
        """执行一次只读查询并重建结果列表；空查询只显示使用提示。"""
        query = self.search_edit.text()
        try:
            found = self.service.search(query)
            errors = list(self.service.last_errors)
        except Exception as exc:  # noqa: BLE001  对话框自身兜底，不让搜索打断工作
            found = []
            errors = [f"搜索暂不可用：{explain(exc)}"]

        group = str(self.type_filter.currentData() or "")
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

        group = str(self.type_filter.currentData() or "")
        if not query.strip():
            message = "输入关键词开始搜索；多个关键词用空格分隔，零件号支持前缀匹配。"
        elif not self._results:
            message = ("当前类型下没有匹配结果，可在右侧切换为「全部类型」。"
                       if group else "未找到匹配结果，请尝试缩短关键词或更换零件号。")
        else:
            message = f"找到 {len(self._results)} 条结果"
            if group:
                message += f"（已按「{self.type_filter.currentText()}」筛选）"
        if errors:
            message += f"；{len(errors)} 个数据源暂不可用，其余结果仍可打开"
            self.status_label.setToolTip("\n".join(errors))
        else:
            self.status_label.setToolTip("")
        self.status_label.setText(message)
        self.result_list.setVisible(bool(self._results))
        if self._results:
            self.result_list.setCurrentRow(0)

    def current_result(self) -> SearchResult | None:
        item = self.result_list.currentItem()
        result = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return result if isinstance(result, SearchResult) else None

    def _activate_item(self, item: QListWidgetItem) -> None:
        result = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(result, SearchResult):
            self._remember_query(self.search_edit.text())
            self.navigate.emit(result.target, dict(result.location))
            self.accept()

    def _activate_current(self) -> None:
        result = self.current_result()
        if result is not None:
            self._remember_query(self.search_edit.text())
            self.navigate.emit(result.target, dict(result.location))
            self.accept()


__all__ = ["GlobalSearchDialog"]
