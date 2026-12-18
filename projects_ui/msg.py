"""统一消息框：无系统标题栏的圆角卡片，配色与软件整体一致。

Windows 上 QMessageBox 用的是系统原生白底方框（带系统标题栏和系统按钮），
和软件的设计语言不搭，所以这里自绘一个：圆角卡片 + 类型色点 + 蓝色主按钮。

用法（与 QMessageBox 一一对应）：
    Msg.info(self, "导出完成", f"已导出到：\\n{path}")
    Msg.warn(self, "导出失败", "文件被占用，请关闭 Excel 后重新导出。")
    if Msg.ask(self, "删除发货记录", "确定删除这条记录吗？"):
        ...
"""

from __future__ import annotations

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QVBoxLayout, QWidget,
)

from .theme import C

# 类型 → 色点颜色
# 按种类取色必须现取（C 在切换外观时原地更新）：写成模块级字典会在导入时把浅色值定死，
# 切到深色后色点仍是浅色配色
_KIND_KEY = {
    "info": "accent",
    "success": "success",
    "warn": "warn",
    "error": "danger",
    "ask": "accent",
}

MAX_TEXT_W = 400          # 正文最大宽度，超出自动换行


class CardMessage(QDialog):
    """圆角卡片式消息框。choice 保存被点按钮的值（0 = 取消 / 关闭）。

    default 指定默认按钮的返回值（不是下标）：找不到对应按钮时取第一个。
    danger=True 时调用方应把 default 指向安全选项（取消 / 否）。
    """

    def __init__(self, parent, title: str, text: str, kind: str = "info",
                 buttons: list[tuple[str, int]] | None = None, default: int = 0,
                 danger: bool = False):
        super().__init__(parent)
        self.choice = 0
        self._drag: QPoint | None = None
        self._centered = False

        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setModal(True)
        self.setWindowTitle(title)       # 任务栏 / 辅助功能仍能读到

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        card = QFrame()
        card.setObjectName("msgCard")
        card.setStyleSheet(
            f"QFrame#msgCard {{ background: {C['card']};"
            f" border: 1px solid {C['border_strong']}; border-radius: 10px; }}")
        outer.addWidget(card)

        body = QVBoxLayout(card)
        body.setContentsMargins(24, 20, 24, 18)
        body.setSpacing(0)

        # 标题行：类型色点 + 标题
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(9)
        dot = QLabel()
        dot.setFixedSize(8, 8)
        dot_color = C["danger"] if danger else C[_KIND_KEY.get(kind, "accent")]
        dot.setStyleSheet(f"background: {dot_color};"
                          f" border-radius: 4px; border: none;")
        head.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self._title_label(title), 1)
        body.addLayout(head)

        # 正文：放在滚动区里。原来固定 380 宽、不限高，长文本（报错堆栈、批量失败明细）
        # 会把对话框撑出屏幕，底部按钮点不到。
        lab = QLabel(text)
        # 正文常带用户文本/路径/报错：按纯文本显示，含 <...> 时不能被当 HTML 吞掉或排版
        lab.setTextFormat(Qt.TextFormat.PlainText)
        lab.setWordWrap(True)
        lab.setMaximumWidth(MAX_TEXT_W)
        lab.setStyleSheet(f"font-size: 13px; color: {C['text']}; border: none;")
        lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        inner = QWidget()
        inner_layout = QVBoxLayout(inner)
        inner_layout.setContentsMargins(0, 0, 0, 0)
        inner_layout.addWidget(lab)
        inner_layout.addStretch(1)
        holder = QScrollArea()
        holder.setWidgetResizable(True)
        holder.setFrameShape(QFrame.Shape.NoFrame)
        holder.setWidget(inner)
        holder.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        holder.setStyleSheet("background: transparent; border: none;")
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            holder.setMaximumHeight(int(screen.availableGeometry().height() * 0.55))
        body.addSpacing(10)
        body.addWidget(holder)

        # 按钮行：右对齐，最后一个为主按钮
        btns = buttons if buttons is not None else [("好", 1)]
        #: default 形参此前从未被使用，永远是最后一个按钮拿到 setDefault(True)：
        #: 删除、彻底删除、更换存储位置这类确认框里，回车或空格直接执行破坏性操作。
        #: 现在按 default 指定的返回值找按钮；找不到时多按钮取第一个（安全选项）。
        default_idx = next((i for i, (_t, v) in enumerate(btns) if v == default), 0)
        self._default_btn: QPushButton | None = None
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addStretch(1)
        for i, (text_, value) in enumerate(btns):
            b = QPushButton(text_)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setMinimumWidth(76)
            b.setMinimumHeight(30)
            # 关掉自动默认：否则对话框显示时 Qt 会按焦点重新指派默认按钮，
            # 危险操作又变回回车即可执行
            b.setAutoDefault(False)
            if i == len(btns) - 1:
                b.setObjectName("danger" if danger else "accent")   # 主按钮
            if i == default_idx:
                b.setDefault(True)
                self._default_btn = b
            b.clicked.connect(lambda _=False, v=value: self._pick(v))
            row.addWidget(b)
        body.addSpacing(20)
        body.addLayout(row)

        self.setMinimumWidth(380)

    # ---------- 内部 ----------

    def _title_label(self, text: str) -> QLabel:
        lab = QLabel(text)
        lab.setTextFormat(Qt.TextFormat.PlainText)
        lab.setStyleSheet(f"font-size: 14px; font-weight: 600; color: {C['text']};"
                          f" border: none;")
        return lab

    def _pick(self, value: int):
        self.choice = value
        self.accept() if value else self.reject()

    def showEvent(self, ev):
        """居中到父窗口：无边框对话框在某些平台上不会自动居中。"""
        super().showEvent(ev)
        if self._default_btn is not None:
            # 键盘焦点也落在默认按钮上：危险确认框里空格 / 回车触发的必须是安全选项
            self._default_btn.setFocus(Qt.FocusReason.TabFocusReason)
        if not self._centered:
            self._centered = True
            host = self.parentWidget()
            if host is not None:
                host = host.window()
                pg = host.frameGeometry()
                self.move(pg.center().x() - self.width() // 2,
                          pg.center().y() - self.height() // 2)

    # ---------- 无标题栏：仅标题区可拖动 ----------
    #: 拖动热区高度：只覆盖标题行。整卡可拖时，想选中正文里的报错文字会变成拖窗口。
    DRAG_ZONE = 56

    def mousePressEvent(self, ev):
        if (ev.button() == Qt.MouseButton.LeftButton
                and ev.position().y() <= self.DRAG_ZONE):
            self._drag = ev.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev):
        if self._drag is not None and ev.buttons() & Qt.MouseButton.LeftButton:
            self.move(ev.globalPosition().toPoint() - self._drag)
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        self._drag = None
        super().mouseReleaseEvent(ev)

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key.Key_Escape:
            self.choice = 0
            self.reject()
            return
        super().keyPressEvent(ev)


# ---------- 便捷入口（与 QMessageBox 静态方法同名对应） ----------

def info(parent, title: str, text: str) -> None:
    CardMessage(parent, title, text, "info", [("好", 1)]).exec()


def success(parent, title: str, text: str) -> None:
    CardMessage(parent, title, text, "success", [("好", 1)]).exec()


def warn(parent, title: str, text: str) -> None:
    CardMessage(parent, title, text, "warn", [("好", 1)]).exec()


def error(parent, title: str, text: str) -> None:
    CardMessage(parent, title, text, "error", [("好", 1)]).exec()


def ask(parent, title: str, text: str, yes: str = "确定", no: str = "取消",
        danger: bool = False) -> bool:
    """返回 True 表示用户点了确认。danger=True 用于删除等不可逆操作（红色主按钮）。

    danger=True 时默认按钮与键盘焦点都落在「取消」上：回车或空格不会直接执行破坏性操作。
    """
    d = CardMessage(parent, title, text, "ask", [(no, 0), (yes, 1)],
                    default=0 if danger else 1, danger=danger)
    d.exec()
    return d.choice == 1
