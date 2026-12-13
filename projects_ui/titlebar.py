"""无边框窗口：自定义标题栏 + 边缘自由缩放（Win11 风格）。

- Windows：通过 nativeEvent WM_NCHITTEST 返回系统命中测试码，
  享受原生丝滑拖拽/缩放/贴边分屏。
- 其他平台（Linux/沙箱 offscreen）：事件过滤器模拟边缘缩放。
"""

from __future__ import annotations

import sys

from PySide6.QtCore import QLineF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication, QHBoxLayout, QLabel, QMainWindow, QPushButton, QVBoxLayout,
    QWidget,
)

from .theme import C

#: Qt 6 的 nativeEvent 传入的是 windows_generic_MSG，Qt 5 是 windows_dispatcher_MSG。
#: 早先这里写成了 Qt 5 之前的旧值（拼成 b"bsp"），命中测试分支在 Windows 上从未执行过。
WIN_MSG_TYPES = (b"windows_generic_MSG", b"windows_dispatcher_MSG")

#: WM_NCHITTEST 的命中测试码（Windows 常量）
_HT = {
    "left": 10, "right": 11, "top": 12, "topleft": 13,
    "topright": 14, "bottom": 15, "bottomleft": 16, "bottomright": 17,
    "caption": 2, "client": 1,
}
_MARGIN = 8          # 逻辑像素：可拖拽缩放的边宽


def is_windows_msg(event_type) -> bool:
    """nativeEvent 的事件类型是不是 Windows 原生消息（Qt 5 / Qt 6 两种写法都认）。"""
    if event_type is None:
        return False
    try:
        raw = bytes(event_type)
    except (TypeError, ValueError):
        try:
            raw = str(event_type).encode("utf-8", "ignore")
        except Exception:      # noqa: BLE001  认不出来就按「不是」处理
            return False
    return raw in WIN_MSG_TYPES


def unpack_lparam(lparam: int) -> tuple[int, int]:
    """WM_NCHITTEST 的 lParam：低 16 位是 X、高 16 位是 Y。

    按有符号 16 位取值：副屏在主屏左侧或上方时坐标是负数，直接按无符号取会得到
    65535 附近的巨大值，命中判断全错。
    """
    lparam = int(lparam)
    x = lparam & 0xFFFF
    y = (lparam >> 16) & 0xFFFF
    if x >= 0x8000:
        x -= 0x10000
    if y >= 0x8000:
        y -= 0x10000
    return x, y


def edge_at(x: int, y: int, left: int, top: int, right: int, bottom: int,
            margin: int) -> str:
    """命中测试纯函数：返回 left / right / top / bottom / 四个角 / 空串。

    x、y 与矩形必须是同一套像素（Windows 原生消息给的是物理像素，Qt 事件给的是逻辑像素），
    margin 也要换算到同一套像素。空串表示不在任何可缩放的边上。
    """
    edge = ""
    if x < left + margin:
        edge += "left"
    elif x >= right - margin:
        edge += "right"
    if y < top + margin:
        edge = "top" + edge
    elif y >= bottom - margin:
        edge = "bottom" + edge
    return edge


class WinButton(QPushButton):
    """窗口控制按钮：符号用线条画出来，不依赖字体里有没有那个字符。"""

    def __init__(self, kind: str, win, parent: QWidget | None = None):
        super().__init__(parent)
        assert kind in ("min", "max", "close")
        self._kind, self._win = kind, win
        self.setObjectName("winBtnClose" if kind == "close" else "winBtn")
        self.setFixedSize(46, 32)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setToolTip({"min": "最小化", "max": "最大化 / 还原", "close": "关闭"}[kind])
        if kind == "min":
            self.clicked.connect(win.showMinimized)
        elif kind == "max":
            self.clicked.connect(self._toggle_max)
        else:
            self.clicked.connect(win.close)

    def _toggle_max(self):
        if self._win.isMaximized():
            self._win.showNormal()
        else:
            self._win.showMaximized()

    def enterEvent(self, e):
        self.update(); super().enterEvent(e)

    def leaveEvent(self, e):
        self.update(); super().leaveEvent(e)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        hovering = self.underMouse()
        if self._kind == "close" and hovering:
            color = QColor("white")
        else:
            color = QColor(C["text_sub"] if not hovering else C["text"])
        pen = QPen(color, 1.25)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        cx, cy = self.width() / 2, self.height() / 2
        if self._kind == "min":
            p.drawLine(QLineF(cx - 4.5, cy, cx + 4.5, cy))
        elif self._kind == "max":
            if self._win.isMaximized():        # 还原：两个错开的方框
                back, front = QRectF(cx - 4.5, cy - 2.5, 7, 7), QRectF(cx - 2.5, cy - 4.5, 7, 7)
                p.drawRect(back)
                p.setPen(QPen(QColor(C["hover"] if hovering else C["bg"]), 1.6))   # 擦掉后框压住前框的那一段
                p.drawLine(QLineF(back.left(), back.top() + 0.5, back.right(), back.top() + 0.5))
                p.setPen(pen)
                p.drawRect(front)
            else:
                p.drawRect(QRectF(cx - 4.5, cy - 4.5, 9, 9))
        else:
            p.drawLine(QLineF(cx - 4.5, cy - 4.5, cx + 4.5, cy + 4.5))
            p.drawLine(QLineF(cx + 4.5, cy - 4.5, cx - 4.5, cy + 4.5))
        p.end()


class TitleBar(QWidget):
    """自定义标题栏：左侧标题，右侧 最小化/最大化/关闭。"""

    def __init__(self, parent: QWidget, title: str):
        super().__init__(parent)
        self.setObjectName("titleBar")
        self.setFixedHeight(40)
        self._win = parent
        self.setStyleSheet(f"""
            #titleBar {{ background: {C['bg']}; }}
            QLabel {{ font-size: 12px; color: {C['text_sub']}; }}
        """)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 0, 0, 0)
        layout.setSpacing(8)

        self.title_label = QLabel(title)        # 不放图标：emoji 字形在部分字体里缺失，会显示空白
        layout.addWidget(self.title_label)
        layout.addStretch()

        self.btn_min = WinButton("min", self._win)
        self.btn_max = WinButton("max", self._win)
        self.btn_close = WinButton("close", self._win)
        for b in (self.btn_min, self.btn_max, self.btn_close):
            layout.addWidget(b)

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._win.windowHandle().startSystemMove()
        super().mousePressEvent(e)

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._toggle_max()
        super().mouseDoubleClickEvent(e)

    def _toggle_max(self):
        """双击标题栏最大化 / 还原。

        注意：这个方法原来只写在 WinButton 里，TitleBar 双击时调 self._toggle_max()
        直接 AttributeError，双击标题栏必然报错。
        """
        win = self._win
        if win.isMaximized():
            win.showNormal()
        else:
            win.showMaximized()


class FramelessWindow(QMainWindow):
    """无边框主窗口基类。"""

    def __init__(self, title: str):
        super().__init__()
        self.setWindowTitle(title)        # 任务栏 / Alt+Tab 上显示的名字
        # 显式再设一次：只靠 app.setWindowIcon 时，Windows 任务栏偶发沿用上一次的
        # 空白/默认图标，需要关掉重开才正常
        icon = QApplication.windowIcon()
        if not icon.isNull():
            self.setWindowIcon(icon)
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint)
        self.setMinimumSize(960, 600)

        self.title_bar = TitleBar(self, title)

        central = QWidget()
        central.setObjectName("central")
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self.title_bar)

        self.body = QWidget()
        outer.addWidget(self.body, 1)

    # ---------- Windows 原生命中测试 ----------

    def nativeEvent(self, event_type, message):
        """Windows 原生命中测试：只在四条边与四个角上接管，其余一律交回 Qt。

        坐标直接取窗口的物理像素矩形（GetWindowRect）与 lParam 比较，全程不经过
        Qt 的全局坐标换算：屏幕缩放、副屏负坐标都不会算错。
        标题栏区域**不**返回 HTCAPTION：标题栏的拖动与双击最大化已经由 TitleBar
        自己的 startSystemMove / mouseDoubleClickEvent 实现，返回 HTCAPTION 反而会
        抢走最小化 / 最大化 / 关闭三个按钮的点击。
        """
        if sys.platform == "win32" and is_windows_msg(event_type):
            import ctypes
            import ctypes.wintypes
            msg = ctypes.wintypes.MSG.from_address(int(message))
            if msg.message == 0x0084:  # WM_NCHITTEST
                if self.isMaximized() or self.isFullScreen():
                    return super().nativeEvent(event_type, message)
                rect = ctypes.wintypes.RECT()
                if not ctypes.windll.user32.GetWindowRect(int(self.winId()),
                                                          ctypes.byref(rect)):
                    return super().nativeEvent(event_type, message)
                x, y = unpack_lparam(int(msg.lParam))
                handle = self.windowHandle()
                screen = handle.screen() if handle is not None else None
                dpr = float(screen.devicePixelRatio()) if screen is not None else 1.0
                edge = edge_at(x, y, rect.left, rect.top, rect.right, rect.bottom,
                               int(round(_MARGIN * dpr)))
                if edge:
                    return True, _HT[edge]
        return super().nativeEvent(event_type, message)

    # ---------- 非 Windows：事件过滤器模拟边缘缩放 ----------

    _EDGES = {
        (True, False): Qt.CursorShape.SizeHorCursor,
        (False, True): Qt.CursorShape.SizeVerCursor,
        (True, True): Qt.CursorShape.SizeFDiagCursor,
    }

    def _edge_at(self, pos) -> str:
        """非 Windows 平台：按控件内的逻辑坐标判断是不是在可缩放的边上。"""
        return edge_at(pos.x(), pos.y(), 0, 0, self.width(), self.height(), 6)

    def _cursor_for(self, edge: str):
        mapping = {
            "left": Qt.CursorShape.SizeHorCursor, "right": Qt.CursorShape.SizeHorCursor,
            "top": Qt.CursorShape.SizeVerCursor, "bottom": Qt.CursorShape.SizeVerCursor,
            "topleft": Qt.CursorShape.SizeFDiagCursor, "bottomright": Qt.CursorShape.SizeFDiagCursor,
            "topright": Qt.CursorShape.SizeBDiagCursor, "bottomleft": Qt.CursorShape.SizeBDiagCursor,
        }
        return mapping.get(edge, Qt.CursorShape.ArrowCursor)

    def mouseMoveEvent(self, e):
        if not sys.platform == "win32":
            if not self._edge_at(e.position().toPoint()):
                super().mouseMoveEvent(e)
                return
            edge = self._edge_at(e.position().toPoint())
            self.setCursor(self._cursor_for(edge))
        super().mouseMoveEvent(e)

    def _start_edge_resize(self, global_pos, edge):
        if self.windowHandle():
            edges = {}
            for name, flag in (
                ("left", Qt.Edge.LeftEdge), ("right", Qt.Edge.RightEdge),
                ("top", Qt.Edge.TopEdge), ("bottom", Qt.Edge.BottomEdge)):
                if name in edge:
                    edges[name] = flag
            from PySide6.QtCore import QFlags
            combined = QFlags()
            for f in edges.values():
                combined |= f
            self.windowHandle().startSystemResize(combined)

    def mousePressEvent(self, e):
        if sys.platform != "win32" and e.button() == Qt.MouseButton.LeftButton:
            edge = self._edge_at(e.position().toPoint())
            if edge:
                self._start_edge_resize(e.globalPosition().toPoint(), edge)
                return
        super().mousePressEvent(e)
