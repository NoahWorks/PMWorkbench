"""回收站：查看、恢复、彻底删除被删掉的发货记录 / 项目 / 备注 / 待办。

数据目录下的 `_回收站/`，由 projects_core/trash.py 维护。恢复成功后条目自动消失。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from projects_core import trash
from . import msg as Msg
from .theme import C
from .widgets import style_table, table_empty_hint, text_width


class TrashDialog(QDialog):
    def __init__(self, root: Path, parent=None, on_changed=None):
        super().__init__(parent)
        self.root = Path(root)
        self.on_changed = on_changed          # 恢复成功后通知外界刷新（数据变了）
        self._metas: list[dict] = []
        self.setWindowTitle("回收站")
        self.resize(760, 460)
        self.setMinimumSize(560, 320)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self._build()
        self._load()

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 18, 24, 18)
        lay.setSpacing(10)

        tip = QLabel("删除的发货记录、项目、备注和待办会先放在这里。选中一条后可以恢复到原位置；"
                     "「彻底删除」后无法找回。")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"color: {C['text_sub']}; font-size: 12px;")
        lay.addWidget(tip)

        self.tb = QTableWidget(0, 3)
        self.tb.itemSelectionChanged.connect(self._sync_buttons)
        self.tb.setHorizontalHeaderLabels(["删除时间", "类型", "内容"])
        self.tb.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        # 统一表格样式（行高、表头高、无网格线、隔行底色、整行选中、只读）
        style_table(self.tb, {0: 150, 1: 90})
        h = self.tb.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        h.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        h.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        lay.addWidget(self.tb, 1)
        # 空态提示交给公共组件（跟随视口重排、随行数自动显隐）
        self.hint = table_empty_hint(self.tb, "回收站是空的")

        row = QHBoxLayout()
        self.btn_open = QPushButton("打开回收站文件夹")
        self.btn_open.clicked.connect(self._open_folder)
        row.addWidget(self.btn_open)
        row.addStretch()
        self.btn_restore = QPushButton("恢复所选")
        self.btn_restore.setObjectName("accent")
        self.btn_restore.clicked.connect(self._restore)
        self.btn_purge = QPushButton("彻底删除所选")
        self.btn_purge.setObjectName("danger")
        self.btn_purge.clicked.connect(self._purge)
        close = QPushButton("关闭")
        close.clicked.connect(self.reject)
        for b in (self.btn_open, self.btn_restore, self.btn_purge, close):
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        row.addWidget(self.btn_restore)
        row.addWidget(self.btn_purge)
        row.addWidget(close)
        lay.addLayout(row)

    def _load(self):
        self._metas = trash.entries(self.root)
        self.tb.setRowCount(len(self._metas))
        for r, m in enumerate(self._metas):
            files = len(m.get("files") or [])
            title = m.get("title") or ""
            if files:
                title = f"{title}（含 {files} 个文件）" if title else f"含 {files} 个文件"
            cells = [m.get("deleted_at", "").replace("T", " "),
                     trash.KIND_LABELS.get(m.get("kind"), m.get("kind")),
                     title]
            for c, text in enumerate(cells):
                item = QTableWidgetItem(str(text))
                # 长内容被列宽裁掉后看不全，悬停给出全文（时间、类型短，不必重复弹）
                if c == 2 or text_width(str(text)) > 18:
                    item.setToolTip(str(text))
                self.tb.setItem(r, c, item)
        table_empty_hint(self.tb, "回收站是空的")     # 按行数刷新显隐与位置
        # 默认选中第一条，按钮状态随选中同步；空列表不选中、按钮保持禁用
        if self._metas:
            self.tb.selectRow(0)
        else:
            self.tb.clearSelection()
            self.tb.setCurrentCell(-1, -1)
        self._sync_buttons()

    def _sync_buttons(self):
        has = self._selected() is not None
        for button in (getattr(self, "btn_restore", None),
                       getattr(self, "btn_purge", None)):
            if button is not None:
                button.setEnabled(has)

    def _selected(self) -> dict | None:
        # 以实际选中行为准：currentRow 在取消选中后仍停在旧行
        model = self.tb.selectionModel()
        rows = model.selectedRows() if model else []
        r = rows[0].row() if rows else -1
        return self._metas[r] if 0 <= r < len(self._metas) else None

    def _restore(self):
        meta = self._selected()
        if meta is None:
            return
        try:
            trash.restore(self.root, meta)
        except Exception as exc:  # noqa: BLE001  原因要给用户看
            Msg.warn(self, "无法恢复", f"这条内容没能恢复：\n{exc}\n\n它仍保留在回收站中。")
            return
        if self.on_changed:
            self.on_changed()
        Msg.success(self, "已恢复", f"「{meta.get('title') or trash.KIND_LABELS.get(meta.get('kind'), '')}」已恢复到原位置。")
        self._load()

    def _purge(self):
        meta = self._selected()
        if meta is None:
            return
        what = meta.get("title") or trash.KIND_LABELS.get(meta.get("kind"), "这条内容")
        if not Msg.ask(self, "彻底删除", f"确定彻底删除「{what}」？\n\n彻底删除后无法找回。",
                       yes="彻底删除", no="取消", danger=True):
            return
        try:
            trash.purge(self.root, meta)
        except Exception as exc:  # noqa: BLE001  失败要提示，不能崩；列表照常刷新
            Msg.warn(self, "无法彻底删除",
                     f"这条内容没能彻底删除：\n{exc}\n\n它仍保留在回收站中。")
        finally:
            self._load()

    def _open_folder(self):
        folder = self.root / trash.TRASH_DIR
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
