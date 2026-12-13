"""从自动备份恢复：选一份快照，重启软件后覆盖回当时的数据。

运行中的软件不能直接覆盖 projects.db（Windows 会锁文件，硬盖还可能写坏正在用的库），
所以这里只把选择登记到数据目录的 `_待恢复.json`；下一次启动、数据库打开之前，
由 app.main 调 backup.apply_pending_restore 执行，执行前自动给当前状态留一份备份。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QPushButton, QVBoxLayout,
)

from projects_core import backup as Backup
from . import msg as Msg
from .msg import CardMessage
from .theme import C


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


class RestoreDialog(QDialog):
    def __init__(self, root: Path, parent=None):
        super().__init__(parent)
        self.root = Path(root)
        self.setWindowTitle("从备份恢复")
        self.resize(620, 460)
        self.setMinimumSize(520, 360)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self._snapshots: list[dict] = []
        self._build()
        self._load()

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 18, 24, 18)
        lay.setSpacing(10)

        tip = QLabel(
            "选择一份启动时自动生成的备份，点「恢复所选备份」后登记；"
            "下次启动软件时才会真正覆盖，覆盖前会自动把当前状态再备份一份，"
            "所以恢复后仍可退回。\n"
            "快照只包含项目库、发货台账、变更历史、待办、门户数据和设置，"
            "不含门户密码（恢复后如提示登录，重新填一次即可）。")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"color: {C['text_sub']}; font-size: 12px;")
        lay.addWidget(tip)

        self.list = QListWidget()
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list.setStyleSheet(
            f"QListWidget {{ background: {C['card']}; border: 1px solid {C['border']};"
            f" border-radius: 6px; padding: 4px; font-size: 13px; }}"
            f"QListWidget::item {{ padding: 7px 8px; border-radius: 4px; }}"
            f"QListWidget::item:selected {{ background: {C['accent_soft']};"
            f" color: {C['accent']}; }}")
        self.list.itemSelectionChanged.connect(self._on_select)
        lay.addWidget(self.list, 1)

        self.hint = QLabel("")
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet(f"color: {C['text_faint']}; font-size: 12px;")
        lay.addWidget(self.hint)

        row = QHBoxLayout()
        row.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        self.btn_ok = QPushButton("恢复所选备份")
        self.btn_ok.setObjectName("accent")
        self.btn_ok.setEnabled(False)
        self.btn_ok.clicked.connect(self._restore)
        row.addWidget(cancel)
        row.addWidget(self.btn_ok)
        lay.addLayout(row)

    def _load(self):
        self._snapshots = Backup.list_snapshots(self.root)
        self.list.clear()
        for snap in self._snapshots:
            try:
                when = datetime.strptime(snap["name"][:15], "%Y%m%d-%H%M%S")
                label = when.strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                label = snap["name"]
            flag = "" if snap["has_db"] else "　（不含项目库）"
            item = QListWidgetItem(f"{label}　·　{_human_size(snap['size'])}{flag}")
            item.setData(Qt.ItemDataRole.UserRole, snap["name"])
            self.list.addItem(item)
        if not self._snapshots:
            self.hint.setText("还没有可用的备份。软件每次启动会自动生成一份。")
        else:
            self.hint.setText("共 {} 份备份，按时间从新到旧排列。".format(len(self._snapshots)))

    def _on_select(self):
        self.btn_ok.setEnabled(bool(self.list.selectedItems()))

    def _restore(self):
        items = self.list.selectedItems()
        if not items:
            return
        name = str(items[0].data(Qt.ItemDataRole.UserRole))
        if not self._confirm(name):
            return
        try:
            Backup.stage_restore(self.root, name)
        except Exception as exc:      # noqa: BLE001  原因直接给用户
            Msg.error(self, "无法登记恢复", str(exc))
            return
        Msg.info(self, "恢复已登记",
                 f"下次启动 PMWorkbench 时会用备份「{name}」恢复数据。\n\n"
                 "启动时会先自动备份当前状态，恢复后仍可再退回。")
        self.accept()

    def _confirm(self, name: str) -> bool:
        box = CardMessage(
            self, "恢复备份",
            f"将使用备份「{name}」恢复数据。\n\n"
            "这次操作会登记一条恢复请求，下次启动软件时生效；覆盖前会自动把当前数据"
            "备份一份，恢复后仍可再退回。\n\n继续吗？",
            "ask", [("取消", 0), ("恢复", 1)], default=0, danger=True)
        box.exec()
        return box.choice == 1
