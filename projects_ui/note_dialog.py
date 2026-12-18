"""备注相关对话框：查看历史备注、查看大图。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap, QTextCursor
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
                               QScrollArea, QVBoxLayout, QWidget)

from projects_core.models import NoteItem
from .theme import C, FS, RAD, SP

_THUMB = 96


def _pretty_date(iso: str) -> str:
    """2026-12-11 → 12.11；跨年时带上年份。"""
    if len(iso) >= 10:
        y, m, d = iso[:4], iso[5:7], iso[8:10]
        return f"{m}.{d}" if y == str(__import__("datetime").date.today().year) else f"{y}.{m}.{d}"
    return iso or "—"


class ImageDialog(QDialog):
    """点缩略图看大图。"""

    def __init__(self, parent, path: Path):
        super().__init__(parent)
        self.setWindowTitle(path.name)
        self.setStyleSheet(f"QDialog {{ background: {C['bg']}; }}")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        pm = QPixmap(str(path))
        if pm.isNull():
            lab = QLabel("图片无法读取")
            lab.setStyleSheet(f"color: {C['text_sub']}; font-size: 13px;")
            lay.addWidget(lab)
        else:
            # 不超过屏幕的 70%，小图不放大
            cap_w, cap_h = int(self.screen().availableGeometry().width() * 0.7), \
                           int(self.screen().availableGeometry().height() * 0.7)
            if pm.width() > cap_w or pm.height() > cap_h:
                pm = pm.scaled(cap_w, cap_h, Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
            lab = QLabel()
            lab.setPixmap(pm)
            lay.addWidget(lab)
        btn = QPushButton("关闭")
        btn.clicked.connect(self.accept)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(btn)
        lay.addLayout(row)


class NoteViewDialog(QDialog):
    """查看一条历史备注：全文 + 图片，可修改文字、可删除。"""

    deleted = Signal(object)      # NoteItem
    edited = Signal(object)       # NoteItem（文字已改，调用方负责保存）

    def __init__(self, parent, item: NoteItem, root: Path):
        super().__init__(parent)
        self.item = item
        self.root = Path(root)
        self._decided = False        # 本次关闭已做出选择：避免 closeEvent 与 reject 重复询问
        self.setWindowTitle(f"{_pretty_date(item.date)} 备注")
        self.resize(560, 420)
        self.setStyleSheet(f"""
            QDialog {{ background: {C['bg']}; }}
            QLabel {{ border: none; }}
        """)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(SP["lg"], SP["lg"], SP["lg"], SP["lg"])
        lay.setSpacing(SP["md"])

        head = QHBoxLayout()
        title = QLabel(f"{_pretty_date(item.date)} 备注")
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setStyleSheet(f"font-size: {FS['title']}px; font-weight: 600; color: {C['text']};")
        head.addWidget(title)
        if item.updated_at:
            sub = QLabel(item.updated_at[-5:] if len(item.updated_at) >= 16 else "")
            sub.setTextFormat(Qt.TextFormat.PlainText)
            sub.setStyleSheet(f"font-size: {FS['caption']}px; color: {C['text_faint']};")
            head.addWidget(sub)
        head.addStretch(1)
        lay.addLayout(head)

        self.body = QPlainTextEdit()
        self.body.setPlainText(item.text or "")
        self.body.setReadOnly(True)
        self.body.setStyleSheet(f"""
            QPlainTextEdit {{
                font-size: {FS['body']}px; color: {C['text']}; background: {C['card']};
                border: 1px solid {C['border']}; border-radius: {RAD['card']}px; padding: 10px;
            }}
        """)
        lay.addWidget(self.body, 1)

        if item.images:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFixedHeight(_THUMB + 28)
            scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
            inner = QWidget()
            inner.setStyleSheet("background: transparent;")
            row = QHBoxLayout(inner)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(SP["sm"])
            for rel in item.images:
                p = self.root / rel
                thumb = QPushButton()
                thumb.setFixedSize(_THUMB, _THUMB)
                thumb.setCursor(Qt.CursorShape.PointingHandCursor)
                pm = QPixmap(str(p))
                if pm.isNull():
                    thumb.setText("失效")
                else:
                    thumb.setIcon(pm.scaled(_THUMB - 8, _THUMB - 8,
                                            Qt.AspectRatioMode.KeepAspectRatio,
                                            Qt.TransformationMode.SmoothTransformation))
                    thumb.setIconSize(thumb.iconSize().expandedTo(
                        pm.scaled(_THUMB - 8, _THUMB - 8, Qt.AspectRatioMode.KeepAspectRatio).size()))
                thumb.setStyleSheet(f"""
                    QPushButton {{
                        background: {C['card']}; border: 1px solid {C['border']};
                        border-radius: {RAD['control']}px;
                    }}
                    QPushButton:hover {{ border-color: {C['accent']}; }}
                """)
                thumb.clicked.connect(lambda _=False, path=p: ImageDialog(self, path).exec())
                row.addWidget(thumb)
            row.addStretch(1)
            scroll.setWidget(inner)
            lay.addWidget(scroll)

        foot = QHBoxLayout()
        btn_del = QPushButton("删除这条备注")
        btn_del.setObjectName("dangerText")
        btn_del.clicked.connect(self._on_delete)
        foot.addWidget(btn_del)
        foot.addStretch(1)
        self.btn_edit = QPushButton("修改文字")
        self.btn_edit.clicked.connect(self._toggle_edit)
        foot.addWidget(self.btn_edit)
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self._close)
        foot.addWidget(self.btn_close)
        lay.addLayout(foot)

    def _toggle_edit(self):
        editing = not self.body.isReadOnly()
        if editing:
            self._commit_text()
            self.body.setReadOnly(True)
        else:
            self.body.setReadOnly(False)
            self.body.setFocus()
            self.body.moveCursor(QTextCursor.MoveOperation.End)
        self._sync_edit_btn()

    def _commit_text(self):
        """把输入框里的文字写回备注并通知调用方保存。"""
        text = self.body.toPlainText()
        if text != (self.item.text or ""):
            self.item.text = text
            self.item.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
            self.edited.emit(self.item)

    def _dirty(self) -> bool:
        """还在修改中、且文字与原内容不一致（关窗前要询问）。"""
        return (not self.body.isReadOnly()
                and self.body.toPlainText() != (self.item.text or ""))

    def _sync_edit_btn(self):
        editing = not self.body.isReadOnly()
        self.btn_edit.setText("保存并结束修改" if editing else "修改文字")
        self.btn_close.setText("取消" if editing else "关闭")

    def _ask_unsaved(self) -> bool:
        """有未保存的改动时询问：保存 / 放弃 / 取消。

        返回 True 表示可以关闭；False 表示用户选了「取消」，窗口保持打开。
        """
        if self._decided:
            return True
        if not self._dirty():
            if not self.body.isReadOnly():
                # 修改中但内容没变：直接退出修改状态，不算丢内容
                self.body.setReadOnly(True)
                self._sync_edit_btn()
            return True
        from .msg import CardMessage
        box = CardMessage(
            self, "备注尚未保存",
            "备注内容已修改，尚未保存。关闭前请选择如何处理：",
            "ask", [("取消", 0), ("放弃", 2), ("保存", 1)], default=0)
        box.exec()
        if box.choice == 1:
            self._commit_text()
            self.body.setReadOnly(True)
            self._sync_edit_btn()
            self._decided = True
            return True
        if box.choice == 2:
            self.body.setPlainText(self.item.text or "")
            self.body.setReadOnly(True)
            self._sync_edit_btn()
            self._decided = True
            return True
        return False

    def _close(self):
        if self._ask_unsaved():
            self.accept()

    def reject(self):
        """Esc / 关闭窗口：有未保存改动时先询问，不能直接丢弃。"""
        if self._ask_unsaved():
            super().reject()

    def closeEvent(self, ev):      # noqa: N802 (Qt 命名)
        if self._ask_unsaved():
            ev.accept()
        else:
            ev.ignore()

    def _on_delete(self):
        from .msg import ask
        if ask(self, "删除备注",
               f"确定删除 {_pretty_date(self.item.date)} 这条备注吗？\n内容与配图会移入回收站，可以在「设置 → 回收站」中恢复。",
               yes="删除", danger=True):
            self.deleted.emit(self.item)
            self.accept()
