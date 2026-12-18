"""自定义控件：状态徽章、项目卡片、详情面板，以及表格行高吸附等小工具。"""

from __future__ import annotations

import html
import re
from datetime import date, datetime
from pathlib import Path

from PySide6.QtCore import QBuffer, QEvent, QIODevice, QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractScrollArea, QCalendarWidget, QCheckBox, QDialog, QFileDialog,
    QFrame, QGridLayout,
    QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QPushButton, QSizePolicy,
    QTableWidget, QVBoxLayout, QWidget,
)

from projects_core.dashboard import pdate
from projects_core.errtext import explain
from projects_core.models import NoteItem, Project
from projects_core.notes import save_image, save_image_bytes
from projects_core.trash import put as trash_put
from projects_core.search import FileHits
from .theme import (
    C, H, SP, TABLE_HEADER_H, TABLE_ROW_H, status_colors,
)
from .worker import Worker


#: 系统错误码 → 中文说明。errtext.explain 只覆盖了常见的几个，
#: 磁盘满、只读、路径过长这类会把系统英文原文直接弹给用户，这里先拦一道。
_ERRNO_CN = {
    28: "磁盘空间不足，请清理磁盘后重试",
    122: "磁盘空间不足，请清理磁盘后重试",
    30: "磁盘为只读，无法写入",
    36: "文件名或路径过长",
    39: "文件夹不是空的，无法删除",
}


class DirtyAwareDialog(QDialog):
    """带「未保存就关闭」确认的对话框基类。

    子类在初始化结束时调用 mark_ready() 记录初始状态，并实现 dialog_state()
    返回可比较的快照；之后按 Esc、点右上角关闭或「取消」时，如果状态变了就先
    确认再放弃，避免 15 个字段的表单被一次误按 Esc 全部丢失。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._initial_state = None
        self._state_ready = False

    def mark_ready(self) -> None:
        self._initial_state = self.dialog_state()
        self._state_ready = True

    def dialog_state(self):
        """子类实现：返回能反映表单内容的可比较对象（tuple/dict 均可）。"""
        raise NotImplementedError

    def is_dirty(self) -> bool:
        return self._state_ready and self.dialog_state() != self._initial_state

    def reject(self) -> None:                  # noqa: D401  Qt 命名
        if self.is_dirty():
            from . import msg as Msg
            if not Msg.ask(self, "放弃填写",
                           "内容还没有保存，确定关闭并放弃本次填写？",
                           yes="放弃", no="继续填写", danger=True):
                return
        super().reject()


def explain_cn(exc: BaseException) -> str:
    """给使用者看的中文说明：常见系统错误码先翻成中文，其余交给 explain()。"""
    if isinstance(exc, OSError) and not isinstance(exc, (ConnectionError, TimeoutError)):
        code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
        try:
            cn = _ERRNO_CN.get(int(code)) if code is not None else None
        except (TypeError, ValueError):
            cn = None
        if cn:
            return cn
    return explain(exc)


def alive(*objs) -> bool:
    """控件是否还活着。

    窗口重建（切换深浅色）时旧窗口会被销毁，但 QTimer.singleShot(0, ...)
    排下的回调、后台线程的 done 信号仍会在新事件循环里执行，一碰旧控件就报
    「Internal C++ object already deleted」。所有延迟回调开头先用它挡一下。
    """
    try:
        import shiboken6
    except Exception:
        return True
    for o in objs:
        if o is None:
            return False
        try:
            if not shiboken6.isValid(o):
                return False
        except Exception:
            return False
    return True


def hide_later(*widgets, ms: int = 1500) -> None:
    """过一会儿隐藏控件，隐藏前先确认它还在（窗口重建时旧控件已被销毁）。"""
    def _hide():
        for w in widgets:
            if alive(w):
                w.setVisible(False)
    QTimer.singleShot(ms, _hide)


def _norm_date(text: str) -> str:
    """把用户随手输入的日期整理成 yyyy-MM-dd；认不出来原样返回（交给提交校验）。"""
    t = (text or "").strip()
    if not t:
        return ""
    m = re.match(r"^(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})", t)
    if m:
        y, mo, d = (int(x) for x in m.groups())
    elif re.match(r"^\d{8}$", t):
        y, mo, d = int(t[:4]), int(t[4:6]), int(t[6:])
    else:
        return t
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return t


class DateInput(QLineEdit):
    """日期输入框：可空、带日历按钮、失焦自动规范成 yyyy-MM-dd。

    原来的对话框直接用裸 QLineEdit，用户只能靠 placeholder 猜格式，
    提交时才被告知日期不合法。这里保留 QLineEdit 的接口（text()/setText），
    把日历选择与格式整理收进来，各对话框不用改调用方式。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setPlaceholderText("yyyy-MM-dd（可空）")
        self.setClearButtonEnabled(True)
        self._btn = QPushButton("▦", self)
        self._btn.setObjectName("ghost")
        self._btn.setFixedWidth(28)
        self._btn.setToolTip("从日历选择日期")
        self._btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn.clicked.connect(self._pick)
        self.editingFinished.connect(self._normalize)

    def _normalize(self):
        norm = _norm_date(self.text())
        if norm != self.text():
            self.setText(norm)

    def _pick(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("选择日期")
        lay = QVBoxLayout(dlg)
        cal = QCalendarWidget(dlg)
        cal.setGridVisible(True)
        current = _norm_date(self.text())
        try:
            cal.setSelectedDate(date.fromisoformat(current))
        except ValueError:
            pass
        lay.addWidget(cal)
        row = QHBoxLayout()
        cleared = []          # 点了「清空」：关窗后不能再把日历选中的日期填回来
        btn_clear = QPushButton("清空", dlg)
        btn_clear.clicked.connect(lambda: (cleared.append(True), dlg.accept()))
        row.addWidget(btn_clear)
        row.addStretch(1)
        btn_ok = QPushButton("确定", dlg)
        btn_ok.setObjectName("primary")
        btn_ok.clicked.connect(dlg.accept)
        row.addWidget(btn_ok)
        lay.addLayout(row)
        if dlg.exec():
            # 清空与选日期共用 accept() 关闭：靠 cleared 区分，否则清空后又被填回
            self.setText("" if cleared else cal.selectedDate().toString("yyyy-MM-dd"))
        self.setFocus(Qt.FocusReason.OtherFocusReason)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._btn.move(self.width() - self._btn.width() - 4, 3)
        self._btn.setFixedHeight(max(22, self.height() - 6))
        self.setTextMargins(0, 0, 34, 0)


class EmptyState(QWidget):
    """统一样式的空状态：图标 + 标题 + 说明 +（可选）行动按钮。

    以前各页空状态只有一行灰字、没有按钮，键盘也无法到达；
    发货/CPK 的空态还是覆盖层，滚动时会浮在内容上。这个组件作为普通布局成员使用。
    """

    def __init__(self, icon: str, title: str, hint: str = "",
                 action_text: str = "", parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 28, 24, 28)
        lay.setSpacing(8)
        lay.addStretch(1)
        ic = QLabel(icon)
        ic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        f = ic.font()
        f.setPointSize(max(18, f.pointSize() + 12))
        ic.setFont(f)
        lay.addWidget(ic)
        t = QLabel(title)
        t.setTextFormat(Qt.TextFormat.PlainText)
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tf = t.font()
        tf.setPointSize(max(11, tf.pointSize() + 2))
        tf.setBold(True)
        t.setFont(tf)
        lay.addWidget(t)
        if hint:
            h = QLabel(hint)
            h.setTextFormat(Qt.TextFormat.PlainText)
            h.setAlignment(Qt.AlignmentFlag.AlignCenter)
            h.setWordWrap(True)
            h.setStyleSheet(f"color: {C['text_sub']};")
            lay.addWidget(h)
        if action_text:
            row = QHBoxLayout()
            row.addStretch(1)
            self.btn = QPushButton(action_text)
            self.btn.setObjectName("primary")
            row.addWidget(self.btn)
            row.addStretch(1)
            lay.addSpacing(6)
            lay.addLayout(row)
        lay.addStretch(1)


def export_dir() -> Path:
    """导出文件的默认目录：桌面（跟随 OneDrive 重定向）→ 文档 → 用户目录。"""
    from PySide6.QtCore import QStandardPaths
    for loc in (QStandardPaths.StandardLocation.DesktopLocation,
                QStandardPaths.StandardLocation.DocumentsLocation):
        p = Path(QStandardPaths.writableLocation(loc) or "")
        if str(p) and p.is_dir():
            return p
    return Path.home()


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def days_badge(d: str) -> tuple[str, str]:
    """(文案, 颜色)：逾期红 / 今天橙 / 14天内蓝 / 其余灰。"""
    dt = pdate(d)
    if not dt:
        return d or "—", C["text_faint"]
    n = (dt - date.today()).days
    if n < 0:
        return f"逾期 {-n} 天", C["danger"]
    if n == 0:
        return "今天", C["warn"]
    if n <= 14:
        return f"{n} 天后", C["accent"]
    return f"{n} 天后", C["text_faint"]


class Badge(QLabel):
    """状态徽章：圆角胶囊，按状态配色。"""

    def __init__(self, text: str = ""):
        super().__init__(text)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.set_status(text)

    def set_status(self, status: str):
        fg, bg = status_colors(status)
        self.setTextFormat(Qt.TextFormat.PlainText)   # 状态是用户数据，不能按富文本解析
        self.setText(status or "未登记")
        self.setStyleSheet(f"""
            background: {bg}; color: {fg};
            border-radius: 9px; padding: 2px 10px;
            font-size: 12px; font-weight: 600; border: none;
        """)
        # 不锁高的话会被同一行的项目名压到 16px，上下圆角被切掉一块
        self.ensurePolished()
        self.setFixedHeight(max(20, self.sizeHint().height()))
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)


class _EmptyHintFilter(QObject):
    """表格尺寸变化时把空状态提示重新铺满可视区。"""

    def __init__(self, table):
        super().__init__(table)
        self.table = table

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Type.Resize:
            lab = getattr(self.table, "_empty_hint", None)
            if lab is not None:
                lab.setGeometry(obj.rect())
        return False


def table_empty_hint(table, text: str) -> QLabel:
    """表格没有数据时在中间显示一行说明，避免整块空白让人以为卡住了。

    同一个表格重复调用只更新文字与位置，不会叠出第二个标签。返回该标签，
    调用方需要自己控制显隐时可以直接用（不需要时忽略返回值即可）。
    """
    lab = getattr(table, "_empty_hint", None)
    if lab is None:
        lab = QLabel("", table.viewport())
        lab.setTextFormat(Qt.TextFormat.PlainText)
        lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lab.setStyleSheet(f"color: {C['text_faint']}; font-size: 13px; background: transparent;")
        lab.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        table._empty_hint = lab
        table.viewport().installEventFilter(_EmptyHintFilter(table))
    lab.setText(text)
    lab.setGeometry(table.viewport().rect())
    lab.setVisible(table.rowCount() == 0)
    return lab


#: 表格标准行高。取 theme 里的唯一来源（发货组、门户组都在用 widgets.ROW_H 这个名字，
#: 所以这里保留同名再导出，不要改成别的名字）。
ROW_H = TABLE_ROW_H
HEADER_H = TABLE_HEADER_H


def style_table(table, widths: dict[int, int] | None = None):
    """统一表格外观：行高、无网格线、隔行底色、斑马纹、行选中、只读（各页面共用）。"""
    table.verticalHeader().setVisible(False)
    table.verticalHeader().setDefaultSectionSize(ROW_H)
    table.horizontalHeader().setFixedHeight(HEADER_H)
    table.setShowGrid(False)
    table.setAlternatingRowColors(True)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.horizontalHeader().setHighlightSections(False)
    for col, w in (widths or {}).items():
        table.setColumnWidth(col, w)


def rows_height(table, n: int) -> int:
    """表格完整显示 n 行数据所需的高度（表头 + n 行，按实际行高计算）。

    表格高度如果是「3 行半」，最下面一行会露出半截；最小高度用这个函数算，换字体后也不会。
    """
    vh = table.verticalHeader()
    row = vh.sectionSize(0) if table.rowCount() else vh.defaultSectionSize()
    return table.horizontalHeader().height() + max(row, 1) * n


class RowSnap(QObject):
    """让表格高度始终对齐到整行：窗口大小或行数变化后，最下面一行不会只露出半截。

    用法：页面里建一份，add(表格, 至少显示几行)；页面的 resizeEvent 和行数变化后调用 poke()。
    做法：先放开上限让布局给出自然高度，下一帧量出能放几整行，再按整行设上限；
    多出来的高度让给页面里的其他控件或留白。拖动窗口时等停手再对齐（延迟 delay_ms），不会抖。
    """

    def __init__(self, parent=None, delay_ms: int = 150):
        super().__init__(parent)
        self._tables: list[tuple[QTableWidget, int]] = []
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(delay_ms)
        self._timer.timeout.connect(self._release)

    def add(self, table: QTableWidget, min_rows: int) -> None:
        self._tables.append((table, min_rows))

    def poke(self) -> None:
        self._timer.start()

    def _release(self) -> None:
        for table, _ in self._tables:
            table.setMaximumHeight(16777215)
        QTimer.singleShot(0, self._apply)

    def _apply(self) -> None:
        if not alive(self):
            return
        for table, min_rows in self._tables:
            if not alive(table):
                continue
            vh = table.verticalHeader()
            row = vh.sectionSize(0) if table.rowCount() else vh.defaultSectionSize()
            if row <= 0:
                continue
            head = table.horizontalHeader().height()
            # 创建控件那一刻样式可能还没生效，表头高度会量得偏小；这里按显示后的真实高度补正最小高度
            base = head + min_rows * row
            if table.minimumHeight() < base:
                table.setMinimumHeight(base)
            room = table.viewport().height()
            if room <= 0:
                continue
            # 行数少于可用空间时只留一行余量，不把空表撑满整块区域
            n = max(min_rows, min(room // row, table.rowCount() + 1))
            table.setMaximumHeight(head + n * row)


def fit_height(lab: QLabel) -> QLabel:
    """把高度锁成字体实际需要的高度。

    不锁的话，行布局会把标签压到 minimumSizeHint（比 sizeHint 少 1~2px），
    文字上下就被切掉一条。
    """
    lab.ensurePolished()
    lab.setFixedHeight(lab.sizeHint().height())
    return lab


def _sub_label(text: str, wrap: bool = False) -> QLabel:
    lab = QLabel(text)
    lab.setTextFormat(Qt.TextFormat.PlainText)   # 含用户字段，避免 <b> 等被当标签
    lab.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; border: none;")
    if wrap:
        # 换行的标签不能锁高：锁了就不会随宽度增高，长零件号会被裁掉一半
        lab.setWordWrap(True)
        lab.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        return lab
    return fit_height(lab)


def text_width(t: str) -> int:
    """粗估显示宽度：中文 / 全角算两个字符宽，英文数字算一个。"""
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in t)


def field_error(widget, message: str) -> None:
    """把字段标成错误态（红边 + 悬停说明），用户一改就自动恢复。

    以前是十几个字段的错误拼成一行文字，用户不知道该改哪一个。
    """
    try:
        widget.setStyleSheet(
            f"border: 1px solid {C.get('danger', '#e5484d')}; border-radius: 6px;")
        widget.setToolTip(message)
        widget.setFocus(Qt.FocusReason.OtherFocusReason)
        sig = getattr(widget, "textChanged", None) or getattr(widget, "currentTextChanged", None)
        if sig is not None:
            def _clear(*_):
                widget.setStyleSheet("")
                widget.setToolTip("")
                try:
                    sig.disconnect(_clear)
                except (RuntimeError, TypeError):
                    pass
            sig.connect(_clear)
    except Exception:          # noqa: BLE001  纯视觉辅助，不能反过来把保存流程弄崩
        pass


def maybe_tip(item, text, limit: int = 18) -> None:
    """只在内容可能显示不全时才给悬停提示。

    单元格里已经完整显示的文字（比如零件号 WCF7378）再弹一遍没有意义，
    只会挡住视线。
    """
    t = str(text)
    if text_width(t) > limit:
        item.setToolTip(t)


def detach(w) -> None:
    """把一个控件从界面上摘掉并排队销毁。

    只 hide + deleteLater，**不要 setParent(None)**：setParent(None) 会让控件
    短暂变成独立顶层窗口，Windows 上表现为任务栏闪出一个 "Pythonw" 窗口
    （项目库切换项目时最明显）。留在原父控件下删除，既不叠字也不产生顶层窗口。
    """
    w.hide()               # 立刻不可见，避免新旧内容叠在一起
    w.deleteLater()        # 下一轮事件循环销毁


def clear_layout(layout) -> None:
    """彻底清空一个布局：控件、子布局（连同里面的控件）、弹簧都处理掉。

    只对 layout.takeAt(0) 的结果调 widget().deleteLater() 是不够的：
    取出来的若是一个子布局，widget() 是 None，里面的控件会被留在父窗口上——
    既继续显示、继续响应点击，也永远不会被释放。
    """
    while layout.count():
        item = layout.takeAt(0)
        child = item.layout()
        if child is not None:
            clear_layout(child)
            child.setParent(None)
            child.deleteLater()
        w = item.widget()
        if w is not None:
            detach(w)              # 立刻从窗口上摘下来，不等延迟删除


def mark_query(text: str, query: str) -> str:
    """把搜索词命中的部分包成黄底，供富文本 QLabel 显示。"""
    if not query or not text:
        return text
    words = [w for w in query.split() if w]
    if not words:
        return text
    esc = html.escape(text)
    for w in sorted(words, key=len, reverse=True):
        pat = re.compile(re.escape(html.escape(w)), re.IGNORECASE)
        bg = C["warn_soft"]
        esc = pat.sub(lambda m: f'<span style="background:{bg};">{m.group(0)}</span>', esc)
    return esc


def _meta_line(project, with_code_label: bool = False) -> str:
    """拼「代号 · 主机厂 · 工厂 · 客户」，客户名已包含在前几项里就不再重复。

    实际数据里 plant（工厂）和 customer（客户）经常有包含关系，
    直接拼会显示成「某厂 · 某客户」，看着像重复登记，这里按包含关系去重。
    """
    vals = []
    if project.code:
        vals.append(f"代号 {project.code}" if with_code_label else project.code)
    for v in (project.oem, project.plant):
        if v:
            vals.append(v)
    cust = project.customer
    if cust and not any(cust in v for v in vals):
        vals.append(cust)
    return " · ".join(vals)


def _section_title(text: str) -> QLabel:
    lab = QLabel(text)
    lab.setTextFormat(Qt.TextFormat.PlainText)   # 标题后会拼零件号等用户字段
    lab.setStyleSheet(f"font-size: 12px; font-weight: 600; color: {C['text_sub']}; border: none;"
                      "padding-top: 4px;")
    return lab


class HiddenColsBar(QWidget):
    """表格因窗口较窄而收起了列时，在表格上方给出提示，并提供「显示全部列」。

    直接收起列、不给任何提示，用户会以为这些信息不存在了。点「显示全部列」后
    所有列都显示，表格出现横向滚动条；再点「自动收起」恢复按窗口宽度处理。
    """

    showAll = Signal()          # 用户要求显示全部列
    autoFit = Signal()          # 用户要求恢复自动收起

    def __init__(self, table: QTableWidget, parent=None):
        super().__init__(parent)
        self.table = table
        self.showing_all = False
        lay = QHBoxLayout(self)
        # 边距取规范白名单值（提示条与表格之间留 8px）：原来的 (2, 0, 2, 4) 不在规范内
        lay.setContentsMargins(0, 0, 0, 8)
        lay.setSpacing(8)
        self.label = QLabel("")
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; border: none;")
        self.label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lay.addWidget(self.label, 1)
        self.btn = QPushButton("显示全部列")
        self.btn.setObjectName("linkBtn")
        self.btn.setCursor(Qt.CursorShape.PointingHandCursor)
        # 左右各 8px：只留 2px 时实测按钮 64、文字 60，换字体或缩放后文字会被裁掉
        self.btn.setStyleSheet(f"QPushButton#linkBtn {{ border: none; padding: 0 8px;"
                               f" min-height: 24px; font-size: 12px;"
                               f" color: {C['accent']}; background: transparent; }}"
                               f"QPushButton#linkBtn:hover {{ text-decoration: underline; }}")
        self.btn.clicked.connect(self._on_btn)
        lay.addWidget(self.btn)
        self.setVisible(False)

    def _on_btn(self):
        if self.showing_all:
            self.showing_all = False
            self.autoFit.emit()
        else:
            self.showing_all = True
            self.showAll.emit()
        self.update_hint()

    def update_hint(self):
        """按表格当前实际隐藏的列更新提示文字与显隐。"""
        t = self.table
        names = [t.horizontalHeaderItem(c).text() for c in range(t.columnCount())
                 if t.isColumnHidden(c) and t.horizontalHeaderItem(c) is not None]
        self.btn.setText("自动收起" if self.showing_all else "显示全部列")
        if self.showing_all:
            self.label.setText("已显示全部列。窗口放不下时，可左右滚动查看表格。")
            self.setVisible(True)
            return
        if names:
            self.label.setText(f"窗口较窄，已收起 {len(names)} 列：{'、'.join(names)}。拉宽窗口可自动恢复。")
            self.label.setToolTip("已收起：" + "、".join(names))
            self.setVisible(True)
        else:
            self.setVisible(False)


class ProjectCard(QWidget):
    """项目列表项：名称 / 零件号·零件数 / 代号·主机厂·工厂 / 状态徽章。"""

    def __init__(self, project: Project, hits: FileHits | None = None, query: str = ""):
        super().__init__()
        self.project = project
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        left = QVBoxLayout()
        left.setSpacing(3)

        # 状态徽章放在项目名前面：名字长的时候不用横向拉才能看到状态
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(7)
        head.addWidget(Badge(project.status), 0, Qt.AlignmentFlag.AlignVCenter)
        title = QLabel()
        # 搜索命中时把关键词标黄：列表里能一眼看出是哪几个字匹配上的
        title.setText(mark_query(project.display_name, query))
        title.setTextFormat(Qt.TextFormat.RichText if query else Qt.TextFormat.PlainText)
        title.setStyleSheet(f"font-size: 13px; font-weight: 600; color: {C['text']}; border: none;")
        title.setWordWrap(True)          # 名字长时换行，不裁字
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        head.addWidget(title, 1)
        left.addLayout(head)
        parts = " / ".join(project.part_nos) if project.part_nos else "—"
        n_parts = len(project.part_nos)
        # 零件号多时换行显示完整，不裁字（卡片高度由布局按实际宽度算）
        left.addWidget(_sub_label(f"{parts} · {n_parts} 个零件" if n_parts else parts, wrap=True))
        left.addWidget(_sub_label(_meta_line(project) or "未登记"))
        if hits and hits.count:
            names = "、".join(hits.samples[:3])
            more = f" 等 {hits.count} 个" if hits.count > 3 else ""
            hit = QLabel(f"命中文件：{names}{more}")
            hit.setTextFormat(Qt.TextFormat.PlainText)   # 文件名是用户数据
            hit.setStyleSheet(f"font-size: 12px; color: {C['accent']}; border: none;")
            hit.setToolTip(html.escape("、".join(hits.samples)))   # 提示框也会解析富文本
            left.addWidget(fit_height(hit))
        layout.addLayout(left, 1)


class NoteEdit(QPlainTextEdit):
    """备注输入框：粘贴图片时把字节发出来，不往正文里塞图片。"""

    image_pasted = Signal(bytes)

    def insertFromMimeData(self, src):      # noqa: N802 (Qt 命名)
        if src.hasImage():
            img = src.imageData()
            if isinstance(img, QImage) and not img.isNull():
                buf = QBuffer()
                buf.open(QIODevice.OpenModeFlag.WriteOnly)
                img.save(buf, "PNG")
                data = bytes(buf.data())
                buf.close()
                if data:
                    self.image_pasted.emit(data)
                    return
        super().insertFromMimeData(src)


class XButton(QPushButton):
    """小号删除按钮：圆底 + 线条自绘的叉。

    不用「×」字符：字体里没有这个字形时按钮是一片空白（不同 Windows 版本、
    不同缩放比例下表现不一致）。尺寸也用 setFixedSize 锁死——只 setGeometry 时
    全局 QSS 的 min-height: 32 会把 16px 的按钮撑成 16×32 的竖条。
    """

    SIZE = 16

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        # min/max 一并写死：否则全局 QPushButton 的 min-height 仍会参与布局计算
        self.setStyleSheet(
            "QPushButton { border: none; background: transparent; padding: 0;"
            f" min-width: {self.SIZE}px; max-width: {self.SIZE}px;"
            f" min-height: {self.SIZE}px; max-height: {self.SIZE}px; }}")
        self._hover = False

    def enterEvent(self, ev):      # noqa: N802  Qt 接口名
        self._hover = True
        self.update()
        super().enterEvent(ev)

    def leaveEvent(self, ev):      # noqa: N802  Qt 接口名
        self._hover = False
        self.update()
        super().leaveEvent(ev)

    def paintEvent(self, _ev):     # noqa: N802  Qt 接口名
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        # 半透明纯黑在深色模式下几乎看不见；用主题灰底 + 卡片色叉号，两种模式都清楚
        p.setBrush(QColor(C["danger"] if self._hover else C["text_sub"]))
        p.drawEllipse(QRectF(0, 0, self.width(), self.height()))
        pen = QPen(QColor(C["on_danger"] if self._hover else C["card"]), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        m = 5.0
        p.drawLine(QPointF(m, m), QPointF(self.width() - m, self.height() - m))
        p.drawLine(QPointF(self.width() - m, m), QPointF(m, self.height() - m))
        p.end()


class NoteThumb(QWidget):
    """当天备注的图片缩略图：点开看大图，右上角小叉删除。"""

    opened = Signal(str)
    removed = Signal(str)
    SIZE = 72

    def __init__(self, rel: str, root: Path, parent=None):
        super().__init__(parent)
        self.rel = rel
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("单击查看大图")
        self._lab = QLabel(self)
        self._lab.setGeometry(0, 0, self.SIZE, self.SIZE)
        self._lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._lab.setStyleSheet(
            f"border: 1px solid {C['border']}; border-radius: {6}px; background: {C['card']};")
        pm = QPixmap(str(root / rel))
        if pm.isNull():
            self._lab.setText("失效")
            self._lab.setStyleSheet(
                f"border: 1px solid {C['border']}; border-radius: 6px;"
                f"color: {C['text_faint']}; font-size: 12px;")
        else:
            inner = self.SIZE - 8
            self._lab.setPixmap(pm.scaled(inner, inner, Qt.AspectRatioMode.KeepAspectRatio,
                                          Qt.TransformationMode.SmoothTransformation))
        self._x = XButton(self)
        self._x.setGeometry(self.SIZE - 18, 2, XButton.SIZE, XButton.SIZE)
        self._x.setToolTip("删除这张图")
        self._x.clicked.connect(lambda: self.removed.emit(self.rel))

    def mouseReleaseEvent(self, ev):        # noqa: N802
        if ev.button() == Qt.MouseButton.LeftButton:
            self.opened.emit(self.rel)
        super().mouseReleaseEvent(ev)


class NoteRow(QWidget):
    """历史备注折叠行：日期 + 摘要 + 图片数，点击弹窗查看。"""

    clicked = Signal(object)      # NoteItem

    def __init__(self, item: NoteItem, parent=None):
        super().__init__(parent)
        self.item = item
        self.setObjectName("noteRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(H["md"])
        self.setStyleSheet(f"""
            QWidget#noteRow {{ background: {C['card']}; border: 1px solid {C['border']};
                               border-radius: {6}px; }}
            QWidget#noteRow:hover {{ background: {C['hover']}; border-color: {C['accent']}; }}
            QLabel {{ border: none; background: transparent; }}
        """)
        h = QHBoxLayout(self)
        h.setContentsMargins(SP['md'], 0, SP['md'], 0)
        h.setSpacing(SP['sm'])
        d = QLabel(_note_date(item.date))
        d.setStyleSheet(f"font-size: 12px; font-weight: 600; color: {C['text_sub']};")
        d.setFixedWidth(38)
        h.addWidget(d)
        text = " ".join((item.text or "").split())
        if not text:
            text = "（仅图片）"
        elif len(text) > 70:
            text = text[:70] + "…"
        lab = QLabel(text)
        lab.setTextFormat(Qt.TextFormat.PlainText)   # 备注正文是用户数据
        lab.setStyleSheet(f"font-size: 13px; color: {C['text']};")
        h.addWidget(lab, 1)
        if item.images:
            tag = QLabel(f"{len(item.images)} 图")
            tag.setStyleSheet(f"font-size: 11px; color: {C['text_faint']};")
            h.addWidget(tag)
        arrow = QLabel("›")
        arrow.setStyleSheet(f"font-size: 14px; color: {C['text_faint']};")
        h.addWidget(arrow)
        self.setToolTip("单击查看全文与配图")

    def mouseReleaseEvent(self, ev):        # noqa: N802
        if ev.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.item)
        super().mouseReleaseEvent(ev)


def _note_date(iso: str) -> str:
    """2026-12-11 → 12.11；非本年带上年份。"""
    if len(iso) >= 10:
        y, m, d = iso[:4], iso[5:7], iso[8:10]
        return f"{m}.{d}" if y == str(date.today().year) else f"{y}.{m}.{d}"
    return iso or "—"


class DetailPanel(QFrame):
    """中间详情面板：项目字段、零件、开发节点、模具信息。"""

    milestone_toggled = Signal(object, int, bool)  # project, 序号（project.milestones 原始顺序）, done
    notes_changed = Signal(object, object)         # project, note_items（输入停顿后触发）
    fee_changed = Signal(object, list)             # project, 模具费用比例列表
    part_edit_requested = Signal(object)           # 点击零件行：请求编辑该零件的材料 / 模具信息

    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        self.project: Project | None = None
        self.root: Path | None = None
        self.part_status: dict[str, str] = {}
        self._status_labs: dict[str, QLabel] = {}   # 零件号 → 状态标签，供增量刷新用    # 零件号 → IS / OTS，由外部按门户数据填入
        self._col_timer = QTimer(self)
        self._col_timer.setSingleShot(True)
        self._col_timer.setInterval(180)
        self._col_timer.timeout.connect(self._on_col_resize)
        self._att_worker: Worker | None = None   # 附件拷贝的后台线程
        self._att_project_id = None              # 拷贝是给哪个项目的（回来时比对）

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 18, 24, 18)
        outer.setSpacing(8)

        head = QHBoxLayout()
        self.name_label = QLabel("请在左侧选择项目")
        self.name_label.setTextFormat(Qt.TextFormat.PlainText)   # 项目名是用户数据
        self.name_label.setStyleSheet("font-size: 17px; font-weight: 600; border: none;")
        self.name_label.setWordWrap(True)
        self.badge = Badge("")
        head.addWidget(self.name_label, 1)
        head.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignTop)
        outer.addLayout(head)

        self.meta = _sub_label("")
        self.meta.setWordWrap(True)
        outer.addWidget(self.meta)

        self.parts_title = _section_title("零件")
        outer.addWidget(self.parts_title)
        # 零件号一列、零件名一列、尺寸一列：用网格对齐，长短不一的名称也能整齐排列
        self.parts_box = QWidget()
        self.parts_grid = QGridLayout(self.parts_box)
        self.parts_grid.setContentsMargins(0, 2, 0, 2)
        self.parts_grid.setHorizontalSpacing(18)
        self.parts_grid.setVerticalSpacing(4)
        # 名称列按内容宽度（0），多余空间全给末尾留白：材料 / 模具紧跟在名称后面
        # 列序：零件号 / 状态 / 零件名称 / 材料 / 模具信息
        # 各列按内容固定宽度，剩余空间交给末尾的空列吸收——
        # 否则拉伸某一列会让它空出一大片，表格看起来松松散散
        for c in range(6):
            self.parts_grid.setColumnStretch(c, 0)
        self.parts_grid.setColumnStretch(5, 1)
        self._apply_part_cols()
        outer.addWidget(self.parts_box)

        self.srm_title = _section_title("Valeo 门户进度")
        outer.addWidget(self.srm_title)
        self.srm_box = QWidget()
        self.srm_layout = QVBoxLayout(self.srm_box)
        self.srm_layout.setContentsMargins(0, 0, 0, 0)
        self.srm_layout.setSpacing(4)
        outer.addWidget(self.srm_box)

        self.ms_title = _section_title("开发节点（勾选即为完成，不再倒计时）")
        outer.addWidget(self.ms_title)
        self.ms_host = QWidget()
        self.ms_layout = QVBoxLayout(self.ms_host)
        self.ms_layout.setContentsMargins(0, 0, 0, 0)
        self.ms_layout.setSpacing(2)
        outer.addWidget(self.ms_host)

        self.mold = QLabel("")
        self.mold.setWordWrap(True)
        self.mold.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; border: none;")
        outer.addWidget(self.mold)

        # ---- 附件（项目文档/图片，存放在 存储根目录\_附件\<项目id>\） ----
        att_head = QHBoxLayout()
        att_head.setSpacing(8)
        self.att_title = _section_title("附件")
        att_head.addWidget(self.att_title)
        att_head.addStretch()
        self.btn_att_add = QPushButton("＋ 添加文件")
        self.btn_att_add.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_att_add.setMinimumHeight(26)
        self.btn_att_add.setToolTip("把图纸、PPAP、DFM、邮件截图等文件放到这个项目下")
        self.btn_att_add.clicked.connect(self._att_add)
        att_head.addWidget(self.btn_att_add)
        self.btn_att_dir = QPushButton("打开文件夹")
        self.btn_att_dir.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_att_dir.setMinimumHeight(26)
        self.btn_att_dir.clicked.connect(self._att_open_dir)
        att_head.addWidget(self.btn_att_dir)
        self.att_head = QWidget()
        self.att_head.setLayout(att_head)
        outer.addWidget(self.att_head)
        self.att_list_host = QWidget()
        self.att_list = QVBoxLayout(self.att_list_host)
        self.att_list.setContentsMargins(0, 0, 0, 0)
        self.att_list.setSpacing(2)
        outer.addWidget(self.att_list_host)

        fee_head = QHBoxLayout()
        fee_head.setSpacing(8)
        fee_head.addWidget(_section_title("模具费用比例"))
        fee_head.addStretch()
        self.btn_fee_add = QPushButton("＋ 添加一行")
        self.btn_fee_add.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_fee_add.setMinimumHeight(26)
        self.btn_fee_add.clicked.connect(self._fee_add)
        fee_head.addWidget(self.btn_fee_add)
        # 包成 widget：没选项目时要整块隐藏（否则点「＋ 添加一行」能输入，
        # 但 _emit_fee 在 project 为 None 时直接返回，填了等于白填）
        self.fee_head = QWidget()
        self.fee_head.setLayout(fee_head)
        outer.addWidget(self.fee_head)

        self.fee_host = QWidget()
        self.fee_layout = QVBoxLayout(self.fee_host)
        self.fee_layout.setContentsMargins(0, 0, 0, 0)
        self.fee_layout.setSpacing(4)
        outer.addWidget(self.fee_host)

        self.keywords_row = QHBoxLayout()
        self.keywords_row.setSpacing(6)
        outer.addLayout(self.keywords_row)

        self.notes_title = _section_title("备注")
        outer.addWidget(self.notes_title)

        # 历史备注：一天一行，点击弹窗查看全文与配图
        self.note_hist_host = QWidget()
        self.note_hist = QVBoxLayout(self.note_hist_host)
        self.note_hist.setContentsMargins(0, 0, 0, 0)
        self.note_hist.setSpacing(4)
        outer.addWidget(self.note_hist_host)

        self.note_today_lab = QLabel("今天")
        self.note_today_lab.setStyleSheet(
            f"font-size: 12px; color: {C['text_faint']}; border: none; padding: 2px 0 0 0;")
        outer.addWidget(self.note_today_lab)

        self.notes = NoteEdit()
        self.notes.setObjectName("noteEdit")
        self.notes.setPlaceholderText("记录当天的进展、遗留问题、待办事项，输入后自动保存；可直接粘贴截图")
        self.notes.setMinimumHeight(96)
        self.notes.setStyleSheet(f"""
            QPlainTextEdit#noteEdit {{
                font-size: 13px; color: {C['text']}; background: {C['field']};
                border: 1px solid {C['control_border']}; border-radius: 6px; padding: 8px;
            }}
            QPlainTextEdit#noteEdit:focus {{
                border-color: {C['accent']}; background: {C['card']};
            }}
        """)
        self.notes.image_pasted.connect(self._on_image_pasted)
        outer.addWidget(self.notes, 1)

        # 当天配图缩略图
        self.note_img_host = QWidget()
        self.note_img = QHBoxLayout(self.note_img_host)
        self.note_img.setContentsMargins(0, 0, 0, 0)
        self.note_img.setSpacing(6)
        outer.addWidget(self.note_img_host)

        note_tools = QHBoxLayout()
        note_tools.setSpacing(8)
        self.btn_note_img = QPushButton("插入图片")
        self.btn_note_img.setToolTip("也可以直接把截图粘贴到上方输入框")
        self.btn_note_img.clicked.connect(self._add_note_image)
        note_tools.addWidget(self.btn_note_img)
        self.note_hint = QLabel("图片随当天备注一起保存")
        self.note_hint.setStyleSheet(f"font-size: 12px; color: {C['text_faint']}; border: none;")
        note_tools.addWidget(self.note_hint)
        note_tools.addStretch(1)
        outer.addLayout(note_tools)
        # 输入停顿 600ms 后自动保存，避免每敲一个字就写一次库
        self._notes_timer = QTimer(self)
        self._notes_timer.setSingleShot(True)
        self._notes_timer.setInterval(600)
        self._notes_timer.timeout.connect(self._emit_notes)
        self._notes_loading = False
        self._notes_sent: tuple = ("", ())     # 上一次发出 notes_changed 时的（文本, 配图）
        self._fee_timer = QTimer(self)
        self._fee_timer.setSingleShot(True)
        self._fee_timer.setInterval(600)
        self._fee_timer.timeout.connect(self._emit_fee)
        self._fee_loading = False
        # 已发出但保存方还没确认落库的输入：(类别, 项目 id) -> (项目, 载荷副本)。
        # 保存失败时靠它保留待保存状态，flush / 切走 / 定时重试都能再发；
        # 保存方成功后调 mark_saved() 清掉。切到别的项目也不丢（载荷按项目存）。
        self._pending: dict[tuple[str, int], tuple] = {}
        self._flushing = False       # 保存失败弹窗期间定时器可能再触发，避免嵌套重试
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.setInterval(15000)
        self._retry_timer.timeout.connect(self.flush)
        self.notes.textChanged.connect(self._on_notes_typed)
        # 备注占满底部剩余空间：页面最下方那块空白本身就用来随手记录

        # 没选项目时只留一句提示，不要摆一排空标题（看着像加载失败）
        self._empty_hint = QLabel("在左侧选择一个项目查看详情")
        self._empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_hint.setStyleSheet(f"font-size: 13px; color: {C['text_faint']}; border: none;")
        outer.addWidget(self._empty_hint, 1)
        for w in (self.name_label, self.meta, self.parts_title, self.parts_box,
                  self.srm_title, self.srm_box, self.ms_title, self.ms_host,
                  self.mold, self.att_head, self.att_list_host,
                  self.fee_head, self.fee_host, self.notes_title,
                  self.note_hist_host, self.note_today_lab, self.notes, self.note_img_host,
                  self.btn_note_img, self.note_hint, self.badge):
            w.setVisible(False)

    def clear_project(self) -> None:
        """清空详情，回到「在左侧选择一个项目查看详情」的空态。"""
        # 清空之前先把还没落库的输入（备注、模具费用比例）写掉：
        # 任何会重建详情面板的入口都必须先落库，否则输入框里的内容会被静默清空。
        # 保存失败的载荷留在 _pending 里定时重试，但界面上不能残留上一项目的内容。
        self.flush()
        self._notes_timer.stop()
        self._fee_timer.stop()
        self.project = None
        self.root = None
        self.part_status = {}
        self._status_labs = {}
        self.name_label.setText("请在左侧选择项目")
        self.badge.set_status("")
        self.meta.setText("")
        self.mold.setText("")
        clear_layout(self.parts_grid)
        clear_layout(self.ms_layout)
        clear_layout(self.srm_layout)
        self.srm_title.setText("Valeo 门户进度")
        clear_layout(self.att_list)
        clear_layout(self.fee_layout)
        clear_layout(self.keywords_row)
        clear_layout(self.note_hist)
        clear_layout(self.note_img)
        self.note_hist_host.setVisible(False)
        self.note_img_host.setVisible(False)
        self._notes_loading = True
        self.notes.setPlainText("")
        self._notes_loading = False
        self._notes_sent = ("", ())
        self._set_body_visible(False)

    # ---------- 自动保存的待确认登记 ----------
    def _pend(self, kind: str, project, payload) -> None:
        """发出保存信号前登记待保存载荷；保存方确认成功后由 mark_saved 清掉。"""
        if project is not None and project.id is not None:
            # 载荷复制一份：之后用户继续编辑不会改掉这份待重试的内容
            self._pending[(kind, project.id)] = (project, list(payload))
            self._retry_timer.start()

    def mark_saved(self, kind: str, project_id) -> None:
        """保存方确认落库（或项目已不存在、无从保存）时清掉待保存登记。"""
        self._pending.pop((kind, project_id), None)
        if not self._pending:
            self._retry_timer.stop()

    def _is_pending(self, kind: str) -> bool:
        return (self.project is not None
                and (kind, self.project.id) in self._pending)

    def set_part_status(self, mapping: dict[str, str]) -> None:
        """外部按门户数据填入零件状态映射；与当前一致时不重绘。

        只改状态列的文字和样式，不重建整张零件表——重建会让详情面板的滚动位置跳回顶部。
        """
        # 键统一成大写去空格，避免门户与项目里零件号写法不同导致查不到
        mapping = {(k or "").strip().upper(): v for k, v in (mapping or {}).items()}
        if mapping == self.part_status:
            return
        self.part_status = mapping
        if self.project is None:
            return
        if self._status_labs and len(self._status_labs) == len(self.project.parts):
            for part in self.project.parts:
                lab = self._status_labs.get((part.part_no or "").strip().upper())
                if lab is not None:
                    self._style_status(lab, self.part_status.get((part.part_no or "").strip().upper(), ""))
            return
        self._fill_parts(self.project)

    def _on_notes_typed(self):
        if not self._notes_loading:
            self._notes_timer.start()

    # ---------- 模具费用比例 ----------
    def _rebuild_fee(self, values: list[str]) -> None:
        """重建费用比例行。values 为空时保留一个空行，让用户能直接输入。"""
        self._fee_loading = True
        clear_layout(self.fee_layout)
        for v in (values or [""]):
            self.fee_layout.addWidget(self._fee_row(v))
        self._fee_loading = False
        self._sync_fee_buttons()

    def _sync_fee_buttons(self) -> None:
        """只有一行且还没有填写内容时，这一行是输入入口，不显示「删除」。

        空行配一个「删除」按钮，看起来像有一条待清理的记录；实际上什么都没有。
        """
        rows = [self.fee_layout.itemAt(i).widget() for i in range(self.fee_layout.count())]
        rows = [r for r in rows if r is not None]
        single = len(rows) == 1
        for r in rows:
            edit = r.findChild(QLineEdit)
            btn = r.findChild(QPushButton, "dangerText")
            if btn is not None:
                btn.setVisible(not (single and (edit is None or not edit.text().strip())))

    def _fee_row(self, value: str) -> QWidget:
        row = QWidget()
        # 比控件高 2px：上下各留 1px 余量，边框不会被行容器裁掉
        row.setFixedHeight(36)
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        # 间距 8：6px 时输入框右边框和「删除」左边框挨得太近，看着像连在一起
        h.setSpacing(8)
        edit = QLineEdit(value)
        edit.setPlaceholderText("如 30% 或 3:7")
        # 高度交给 QSS（min-height 32 + 上下边框 = 34），不要 setFixedHeight：
        # 固定值会和 QSS 的最小高度打架，差 1px 就把下边框裁掉
        edit.setStyleSheet(f"""
            QLineEdit {{
                font-size: 13px; color: {C['text']}; background: {C['card_alt']};
                border: 1px solid {C['control_border']}; border-radius: 6px; padding: 0 8px;
            }}
            QLineEdit:focus {{ border-color: {C['accent']}; background: {C['card']}; }}
        """)
        edit.textChanged.connect(self._fee_edited)
        edit.textChanged.connect(lambda _t: self._sync_fee_buttons())
        # 限宽 240：比例只有「30%」「3:7」这类短值，拉满整行（1400px 窗口下实测 1286px）
        # 会让输入框与「删除」之间空出一大片，看着像没排完。
        # 按钮紧跟输入框、末尾用弹簧吸收余量：多行时各行的按钮仍在同一列上。
        edit.setMinimumWidth(240)
        edit.setMaximumWidth(240)
        h.addWidget(edit)
        btn = QPushButton("删除")
        btn.setObjectName("dangerText")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(lambda _checked=False, r=row: self._fee_remove(r))
        h.addWidget(btn)
        h.addStretch(1)
        return row

    def _fee_values(self) -> list[str]:
        out = []
        for i in range(self.fee_layout.count()):
            w = self.fee_layout.itemAt(i).widget()
            if w is None:
                continue
            edit = w.findChild(QLineEdit)
            if edit is not None:
                out.append(edit.text().strip())
        return out

    def _fee_edited(self):
        if self._fee_loading or self.project is None:
            return
        self._fee_timer.start()

    def _emit_fee(self):
        if self.project is None:
            return
        vals = [v for v in self._fee_values() if v]
        # 与面板自己记住的值比对：一致说明没有未落库的改动，不发信号。
        # 不能拿数据库去比（面板不碰数据库），也不宜无条件发：重建面板时输入框是空的，
        # 无条件发会把库里刚保存的比例覆盖成空。保存方仍以数据库里的最新值为准。
        # 上次保存失败（待确认）时即使数值与面板记住的一致也要重发，否则永远不再重试
        if vals == list(self.project.mold_fee_ratios) and not self._is_pending("fee"):
            return
        self._pend("fee", self.project, vals)
        self.fee_changed.emit(self.project, vals)

    def _fee_add(self):
        self._rebuild_fee(self._fee_values() + [""])
        edits = self.fee_host.findChildren(QLineEdit)
        if edits:
            edits[-1].setFocus()

    def _fee_remove(self, row: QWidget):
        vals = self._fee_values()
        idx = -1
        for i in range(self.fee_layout.count()):
            if self.fee_layout.itemAt(i).widget() is row:
                idx = i
                break
        if idx >= 0:
            del vals[idx]
        self._rebuild_fee(vals or [""])
        # 不要在这里改 project：外部保存前会比对 project 与传入值，先改就被当成「没变化」而不落库
        if self.project is not None:
            kept = [v for v in vals if v]
            self._pend("fee", self.project, kept)
            self.fee_changed.emit(self.project, kept)

    # ---------- 备注（按天分条） ----------
    def _today_item(self, create: bool = False):
        """当天那条备注；create=True 时没有就建一条（只在内存里，写库由 _emit_notes 负责）。"""
        if self.project is None:
            return None
        today = date.today().isoformat()
        for n in self.project.note_items:
            if n.date == today:
                return n
        if create:
            n = NoteItem(date=today, text="", images=[], updated_at="")
            self.project.note_items.append(n)
            return n
        return None

    def _fill_notes(self, project: Project) -> None:
        """渲染备注区：往期折叠成行，当天展开可编辑。"""
        # 老数据：备注还是整段文本，转成一条带日期的记录（日期取最后修改日）
        if project.notes and not project.note_items:
            day = (project.updated_at or "")[:10] or date.today().isoformat()
            project.note_items = [NoteItem(date=day, text=project.notes, images=[],
                                           updated_at=project.updated_at or "")]
            project.notes = ""
            self._pend("notes", project, project.note_items)
            self.notes_changed.emit(project, project.note_items)

        clear_layout(self.note_hist)
        today = date.today().isoformat()
        past = sorted((n for n in project.note_items if n.date and n.date < today),
                      key=lambda n: n.date, reverse=True)
        for n in past:
            row = NoteRow(n)
            row.clicked.connect(self._open_note)
            self.note_hist.addWidget(row)
        self.note_hist_host.setVisible(bool(past))
        # 有历史时才标「今天」，否则一个孤零零的标签没意义
        self.note_today_lab.setVisible(bool(past))
        self.note_today_lab.setText(f"今天 · {_note_date(today)}")

        cur = self._today_item()
        self._notes_loading = True
        self.notes.setPlainText(cur.text if cur else "")
        self._notes_loading = False
        self._refresh_note_imgs()
        # 刚填进去的内容默认按「已落库」处理，flush 时不必再写一次；
        # 但若这份内容还在待确认（上次保存失败），_emit_notes 会凭 _pending 重发
        self._notes_sent = (self.notes.toPlainText(),
                            tuple(cur.images) if cur else ())

    def _refresh_note_imgs(self) -> None:
        clear_layout(self.note_img)
        cur = self._today_item()
        imgs = list(cur.images) if cur else []
        for rel in imgs:
            th = NoteThumb(rel, self.root or Path("."), self.note_img_host)
            th.opened.connect(self._open_image)
            th.removed.connect(self._remove_note_image)
            self.note_img.addWidget(th)
        self.note_img.addStretch(1)
        self.note_img_host.setVisible(bool(imgs))

    def _attach_image(self, rel: str) -> None:
        cur = self._today_item(create=True)
        if cur is not None and rel not in cur.images:
            cur.images.append(rel)

    def _add_note_image(self) -> None:
        if self.project is None or self.root is None:
            return
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择图片", "", "图片 (*.png *.jpg *.jpeg *.gif *.webp *.bmp)")
        if not files:
            return
        failed = []
        for f in files:
            try:
                self._attach_image(save_image(self.root, self.project.id, f))
            except (ValueError, OSError) as exc:
                failed.append(f"{Path(f).name}：{exc}")
        self._refresh_note_imgs()
        self._emit_notes()
        if failed:
            from .msg import warn
            warn(self, "部分图片未能插入", "\n".join(failed))

    def _on_image_pasted(self, data: bytes) -> None:
        if self.project is None or self.root is None:
            return
        try:
            self._attach_image(save_image_bytes(self.root, self.project.id, data))
        except (ValueError, OSError) as exc:
            from .msg import warn
            warn(self, "粘贴图片失败", str(exc))
            return
        self._refresh_note_imgs()
        self._emit_notes()

    def _remove_note_image(self, rel: str) -> None:
        if self.project is None or self.root is None:
            return
        cur = self._today_item()
        if cur is not None and rel in cur.images:
            cur.images.remove(rel)
        # 图片文件移入回收站而不是直接删除
        trash_put(self.root, "image", f"{self.project.name} · {cur.date if cur else ''}",
                  {"project_id": self.project.id, "date": cur.date if cur else ""}, files=[rel],
                  by="移除备注图片")
        self._refresh_note_imgs()
        self._emit_notes()

    def _open_image(self, rel: str) -> None:
        if self.root is None:
            return
        from .note_dialog import ImageDialog
        ImageDialog(self, self.root / rel).exec()

    def _open_note(self, item) -> None:
        if self.project is None or self.root is None:
            return
        from .note_dialog import NoteViewDialog
        dlg = NoteViewDialog(self, item, self.root)
        dlg.deleted.connect(self._delete_note_item)
        dlg.edited.connect(self._note_edited)
        dlg.exec()

    def _note_edited(self, item) -> None:
        if self.project is None:
            return
        self.flush_notes()           # 先把今天输入框里还没落库的内容并入，避免重填时被覆盖
        self._fill_notes(self.project)
        self._pend("notes", self.project, self.project.note_items)
        self.notes_changed.emit(self.project, self.project.note_items)

    def _delete_note_item(self, item) -> None:
        if self.project is None:
            return
        # 备注内容和配图先进回收站，可以从「设置 → 回收站」恢复
        if self.root is not None:
            trash_put(self.root, "note",
                      f"{self.project.name} · {item.date}", item.to_dict(),
                      files=[rel for rel in item.images if rel], by="备注删除")
        self.flush_notes()           # 同上：今天的未落库输入不能被重填覆盖
        self.project.note_items = [n for n in self.project.note_items if n is not item]
        self._fill_notes(self.project)
        self._pend("notes", self.project, self.project.note_items)
        self.notes_changed.emit(self.project, self.project.note_items)

    def _emit_notes(self):
        """把当天输入框的内容写进当天那条备注；空内容且无图则不保留空条目。

        内容与上一次发信号时完全一致（文本和配图都没变）就不再写库：flush 会无条件
        走到这里，没有这层判断的话每次重建面板都会多写一次库。
        """
        if self.project is None:
            return
        text = self.notes.toPlainText()
        cur = self._today_item()
        imgs = list(cur.images) if cur else []
        sig = (text, tuple(imgs))
        # 上次发出后保存失败（待确认）时，即使内容没变也要重发，否则输入就丢了
        if sig == self._notes_sent and not self._is_pending("notes"):
            return
        self._notes_sent = sig
        if not text.strip() and not imgs:
            if cur is not None:
                self.project.note_items = [n for n in self.project.note_items if n is not cur]
            # 今天为空也要发：待重试的可能是历史备注的编辑/删除
            self._pend("notes", self.project, self.project.note_items)
            self.notes_changed.emit(self.project, self.project.note_items)
            return
        if cur is None:
            cur = NoteItem(date=date.today().isoformat(), text="", images=[], updated_at="")
            self.project.note_items.append(cur)
        cur.text = text
        cur.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
        self.project.note_items.sort(key=lambda n: n.date)
        self._pend("notes", self.project, self.project.note_items)
        self.notes_changed.emit(self.project, self.project.note_items)

    def flush_notes(self):
        """切走之前把还没保存的备注立刻写掉。

        不看定时器是否还在跑：输入框内容只要与库里不一致就写一次（内容一致时
        _emit_notes 自己会早退，不会重复写库）。定时器只决定「什么时候自动保存」，
        不能决定「切走时保存不保存」。
        """
        if not alive(self):
            return
        self._notes_timer.stop()
        self._emit_notes()

    def flush(self):
        """把输入停顿后才保存的内容（备注、模具费用比例）立刻写掉。

        关窗、切换项目、重建详情面板之前都必须调用：重建会用库里的内容覆盖输入框，
        没落库的输入会被静默清空（实测：输入备注后 600ms 内勾选开发节点，备注丢失）。
        """
        if not alive(self) or self._flushing:
            return
        self._flushing = True
        try:
            # 先重试已切走项目的待保存载荷（当前项目的由下面两个 _emit 重发最新内容）
            cur_id = self.project.id if self.project is not None else None
            for (kind, pid), (proj, payload) in list(self._pending.items()):
                if pid == cur_id:
                    continue
                if kind == "notes":
                    self.notes_changed.emit(proj, list(payload))
                else:
                    self.fee_changed.emit(proj, list(payload))
            self.flush_notes()
            self._fee_timer.stop()
            self._emit_fee()
        finally:
            self._flushing = False
            if self._pending:        # 还没落库：排下一次定时重试
                self._retry_timer.start()

    def _set_body_visible(self, on: bool) -> None:
        self._empty_hint.setVisible(not on)
        for w in (self.name_label, self.meta, self.parts_title, self.parts_box,
                  self.srm_title, self.srm_box, self.ms_title, self.ms_host,
                  self.mold, self.att_head, self.att_list_host,
                  self.fee_head, self.fee_host, self.notes_title,
                  self.note_hist_host, self.note_today_lab, self.notes, self.note_img_host,
                  self.btn_note_img, self.note_hint, self.badge):
            w.setVisible(on)

    def show_project(self, project: Project, root: Path):
        # 重建之前先把上一个项目还没落库的输入写掉，再换成新对象重填
        self.flush()
        if self.project is not None and self.project.id == project.id:
            # 刚才落库的是同一个项目：把面板里已经更新的内容同步给将要显示的对象。
            # 传入的对象可能是列表卡片上的旧快照，不同步的话重建后会显示旧值
            # （库里已经是新值，界面却回退），与「显示内容与库里一致」相背。
            project.note_items = self.project.note_items
            project.mold_fee_ratios = list(self.project.mold_fee_ratios)
        # 该项目有保存失败待重试的内容时，以待保存载荷为准显示，
        # 否则切回来看到的是库里的旧值，用户再编辑会把未落库的输入覆盖掉
        for kind in ("notes", "fee"):
            pend = self._pending.get((kind, project.id))
            if pend is not None:
                if kind == "notes":
                    project.note_items = list(pend[1])
                else:
                    project.mold_fee_ratios = list(pend[1])
        self.project = project
        self._set_body_visible(True)
        self.root = root
        self.name_label.setText(project.display_name)
        self.badge.set_status(project.status)
        self.meta.setText(_meta_line(project, with_code_label=True))

        self.show_srm(None)      # 默认显示「未找到」，由外部按零件号补上真实数据

        self._fill_parts(project)
        self._fill_milestones(project)
        self._refresh_attachments()

    # ---------- 附件 ----------

    def _att_dir(self) -> Path | None:
        if self.project is None or self.root is None:
            return None
        return Path(self.root) / "_附件" / str(self.project.id)

    def _refresh_attachments(self) -> None:
        clear_layout(self.att_list)
        folder = self._att_dir()
        files: list[Path] = []
        if folder is not None and folder.is_dir():
            try:
                files = sorted((p for p in folder.iterdir()
                                if p.is_file() and not p.name.startswith(".")),
                               key=lambda p: p.stat().st_mtime, reverse=True)
            except OSError:
                files = []
        if not files:
            hint = QLabel("还没有附件。点「＋ 添加文件」放进图纸、PPAP、DFM 或邮件截图。")
            hint.setStyleSheet(
                f"font-size: 12px; color: {C['text_faint']}; border: none;")
            self.att_list.addWidget(hint)
            return
        for path in files[:80]:
            row = QHBoxLayout()
            row.setSpacing(6)
            btn = QPushButton(path.name)
            btn.setFlat(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(
                f"text-align: left; border: none; color: {C['accent']}; font-size: 12px;")
            btn.setToolTip(html.escape(str(path)))
            btn.clicked.connect(lambda _=False, p=path: self._att_open(p))
            row.addWidget(btn, 1)
            x = QPushButton("移除")
            x.setFlat(True)
            x.setCursor(Qt.CursorShape.PointingHandCursor)
            x.setFixedWidth(40)
            x.setStyleSheet(
                f"border: none; color: {C['text_faint']}; font-size: 12px;")
            x.clicked.connect(lambda _=False, p=path: self._att_remove(p))
            row.addWidget(x, 0)
            host = QWidget()
            host.setLayout(row)
            self.att_list.addWidget(host)
        if len(files) > 80:
            more = QLabel(f"还有 {len(files) - 80} 个文件，可在「打开文件夹」里查看")
            more.setStyleSheet(
                f"font-size: 12px; color: {C['text_faint']}; border: none;")
            self.att_list.addWidget(more)

    def _att_add(self) -> None:
        folder = self._att_dir()
        if folder is None:
            return
        w = getattr(self, "_att_worker", None)
        if w is not None and w.isRunning():
            return
        paths, _ = QFileDialog.getOpenFileNames(
            self, "添加附件（可多选）", str(Path.home()))
        if not paths:
            return
        # 大文件拷贝放后台线程，界面不卡；按钮禁用防重复，文字显示百分比
        self._att_project_id = self.project.id if self.project is not None else None
        self.btn_att_add.setEnabled(False)
        self.btn_att_add.setText("添加中…")
        w = Worker(self._copy_attachments, paths, folder)
        w.bind_progress()
        w.progress.connect(self._on_att_progress, Qt.ConnectionType.QueuedConnection)
        w.done.connect(self._on_att_done, Qt.ConnectionType.QueuedConnection)
        self._att_worker = w
        w.start()

    @staticmethod
    def _copy_attachments(paths, folder: Path, progress=None):
        """子线程拷贝附件。返回 (失败个数, 最后一个失败的中文原因)。

        先写隐藏的 .part 临时文件，拷完才改名到唯一目标名：中途失败/断电不会在
        附件区留一个看似完整实则半截的文件，失败时把半截临时文件清掉。
        """
        folder.mkdir(parents=True, exist_ok=True)
        total = 0
        for src in paths:
            try:
                total += Path(src).stat().st_size
            except OSError:
                pass
        done_bytes = 0
        failed = 0
        last = None
        for src in paths:
            s = Path(src)
            if not s.is_file():
                continue
            part = folder / f".{s.name}.part"
            n = 2
            while part.exists():
                part = folder / f".{s.stem} ({n}){s.suffix}.part"
                n += 1
            try:
                with open(s, "rb") as fsrc, open(part, "wb") as fdst:
                    while True:
                        chunk = fsrc.read(1024 * 1024)
                        if not chunk:
                            break
                        fdst.write(chunk)
                        done_bytes += len(chunk)
                        if progress:
                            progress(done_bytes, total, "")
                dst = folder / s.name
                n = 2
                while dst.exists():
                    dst = folder / f"{s.stem} ({n}){s.suffix}"
                    n += 1
                part.replace(dst)
            except OSError as exc:
                failed += 1
                last = exc
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass
        if progress:
            progress(total, total, "")
        return failed, explain_cn(last) if last is not None else ""

    def _on_att_progress(self, done: int, total: int, _current: str) -> None:
        if not alive(self, self.btn_att_add):
            return
        text = f"添加中… {done * 100 // total}%" if total > 0 else "添加中…"
        if self.btn_att_add.text() != text:
            self.btn_att_add.setText(text)

    def _on_att_done(self, result, err) -> None:
        if not alive(self, self.btn_att_add):
            return
        from . import msg as Msg
        self.btn_att_add.setEnabled(True)
        self.btn_att_add.setText("＋ 添加文件")
        # 拷贝期间用户可能已切到别的项目：只刷新还停留在原项目时的附件区，
        # 切走的话新项目的附件区在 show_project 时已经刷过了
        if self.project is not None and self.project.id == self._att_project_id:
            self._refresh_attachments()
        if err is not None:                     # 建目录失败等整体性错误
            Msg.warn(self, "部分附件没放进去", f"附件复制失败：{explain_cn(err)}")
            return
        failed, reason = result if result else (0, "")
        if failed:
            Msg.warn(self, "部分附件没放进去",
                     f"有 {failed} 个文件复制失败：{reason}")

    def _att_open(self, path: Path) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        if not path.exists():
            from . import msg as Msg
            Msg.warn(self, "文件不在了", "这个附件已经被移动或删除，请刷新后重试。")
            self._refresh_attachments()
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _att_open_dir(self) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        folder = self._att_dir()
        if folder is None:
            return
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            from . import msg as Msg
            Msg.error(self, "无法打开附件文件夹", explain_cn(exc))
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _att_remove(self, path: Path) -> None:
        from . import msg as Msg
        if not Msg.ask(self, "移除附件",
                       f"只从项目里移除「{path.name}」，原文件会删除。确定吗？",
                       yes="移除", no="取消", danger=True):
            return
        try:
            path.unlink()
        except OSError as exc:
            Msg.error(self, "移除失败", explain_cn(exc))
        self._refresh_attachments()

    # ---------- 零件表 ----------

    def _avail_width(self) -> int:
        """实际可视宽度。

        面板在滚动区里且 setWidgetResizable(True) 时，自身会被撑到「内容宽」，
        self.width() 反映的是被撑开后的值，直接拿来分配列宽会导致右侧溢出被裁。
        这里一路往上找滚动区，取它的视口宽。
        """
        w = self.width()
        p = self.parentWidget()
        while p is not None:
            if isinstance(p, QAbstractScrollArea):
                w = min(w, p.viewport().width())
                break
            p = p.parentWidget()
        lay = self.layout()
        if lay is not None:                     # 扣掉面板自身的左右内边距（24+24）
            m = lay.contentsMargins()
            w -= m.left() + m.right()
        return max(0, w - 2)                    # 再留 2px 余量，避免刚好卡出横向滚动条

    def _apply_part_cols(self):
        """按面板宽度分配五列。

        所有列都给明确的最小宽度，内容标签的水平 sizePolicy 设为 Ignored，
        列宽完全由这里决定——否则短内容（如「IS」）会让 Qt 把剩余空间平摊给各列，
        徽章被拉成一条长条、零件号列白占一大片。
        """
        avail = self._avail_width()
        wide = avail >= 700
        if wide:
            name_w = min(240, max(170, int(avail * 0.28)))
            self.parts_grid.setColumnMinimumWidth(0, 95)
            self.parts_grid.setColumnMinimumWidth(1, 62)
            self.parts_grid.setColumnMinimumWidth(2, name_w)
            # 材料 / 模具两列的宽度由 _fill_parts 按实际内容算（牌号长度差别很大，
            # 写死 100px 会把「DC510+Z140/14(2)」这类长牌号裁掉）
        else:
            # 窄模式：模具信息折到下一行，第四列不再放东西，最小宽必须归零
            self.parts_grid.setColumnMinimumWidth(0, 78)
            self.parts_grid.setColumnMinimumWidth(1, 48)
            self.parts_grid.setColumnMinimumWidth(2, 110)
            self.parts_grid.setColumnMinimumWidth(3, 66)
            self.parts_grid.setColumnMinimumWidth(4, 0)

    def _fill_parts(self, project):
        clear_layout(self.parts_grid)
        # 每次重填都按当前宽度重算列宽：窗口缩放时 resizeEvent 可能被合并或漏掉，
        # 只靠 _on_col_resize 会出现「窗口变窄了但零件表还是宽模式列宽」的情况
        self._apply_part_cols()
        if not project.parts:
            empty = QLabel("尚未填写零件号")
            empty.setStyleSheet(f"font-size: 13px; color: {C['text_faint']}; border: none;")
            self.parts_grid.addWidget(empty, 0, 0, 1, 6)
            return

        avail = self._avail_width()
        # 宽窄判断必须和 _apply_part_cols 用同一个口径（都基于未扣间距的可用宽），
        # 否则会出现「列宽按宽模式排、表头按窄模式建」的错位
        narrow = avail < 700
        # 宽模式有 6 列（末尾空列吸收剩余），窄模式 5 列——间隔数要跟着变，
        # 否则宽模式少扣一个 18px，名称算宽了会把面板顶出横向滚动条
        avail -= self.parts_grid.horizontalSpacing() * (4 if narrow else 5)
        if narrow:
            mat_w = self.parts_grid.columnMinimumWidth(3)
            mold_w = 0
        else:
            # 材料 / 模具按内容定宽：长牌号（如 DC510+Z140/14(2)）不能被裁
            fm = self.fontMetrics()

            def _need(texts, base, cap):
                w = max((fm.horizontalAdvance(str(t or "")) for t in texts), default=0) + 14
                return max(base, min(cap, w))

            # 三列都按内容定宽，剩余空间交给末尾的空列吸收，名称列不再硬吃满整行
            name_need = _need([f"{p.part_name}　{p.part_size}" if p.part_size else p.part_name
                               for p in project.parts], 130, 340)
            mat_need = _need([p.material for p in project.parts], 100, 260)
            mold_need = _need([p.mold for p in project.parts], 120, 260)
            fixed = 95 + 62
            if fixed + name_need + mat_need + mold_need > avail:
                # 名称先保底，剩下的再按比例分给材料/模具，保证总和不超出可用宽
                room = max(150, avail - fixed - name_need)
                if mat_need + mold_need > room:
                    k = room / float(mat_need + mold_need)
                    mat_need = max(70, int(mat_need * k))
                    mold_need = max(50, int(mold_need * k))
            self.parts_grid.setColumnMinimumWidth(2, name_need)
            self.parts_grid.setColumnMinimumWidth(3, mat_need)
            self.parts_grid.setColumnMinimumWidth(4, mold_need)
            mat_w, mold_w = mat_need, mold_need

        heads = [("零件号", 0), ("状态", 0), ("零件名称", 0)]
        if not narrow:
            heads += [("材料", mat_w), ("模具信息", mold_w)]
        for col, (title, min_w) in enumerate(heads):
            h = QLabel(title)
            h.setStyleSheet(f"font-size: 12px; color: {C['text_faint']}; border: none;")
            if min_w:
                h.setMinimumWidth(min_w)
            self.parts_grid.addWidget(h, 0, col, Qt.AlignmentFlag.AlignTop)
        # 末尾必须真放一个控件，QGridLayout 的 columnCount 才含第 6 列，
        # setColumnStretch(5, 1) 才会生效——否则剩余空间全被「模具信息」列吃掉
        if not narrow:
            spacer = QWidget()
            spacer.setFixedWidth(0)
            self.parts_grid.addWidget(spacer, 0, 5)

        self._status_labs = {}
        row = 1
        for part in project.parts:
            def bind(lab, col, min_w, r=row, span=1, p=part):
                lab.setObjectName("partCell")
                # 零件表只读：可选中复制；编辑改双击，单击按下就弹窗会没法选字
                lab.setTextFormat(Qt.TextFormat.PlainText)
                lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                lab.setCursor(Qt.CursorShape.IBeamCursor)
                if min_w:
                    lab.setMinimumWidth(min_w)
                lab.mouseDoubleClickEvent = (
                    lambda _e, p=p: self.part_edit_requested.emit(p))
                self.parts_grid.addWidget(lab, r, col, 1, span, Qt.AlignmentFlag.AlignTop)

            bind(self._part_no_label(part), 0, 0)
            st_lab = self._part_status_label(part)
            self._status_labs[(part.part_no or "").strip().upper()] = st_lab
            bind(st_lab, 1, 0)
            bind(self._part_name_label(part, wrap=narrow), 2, 0)
            if narrow:
                # 窄面板：材料 + 模具合并成一行、跨满宽度，长牌号不会被 66px 的列裁掉
                extra = [f"尺寸：{part.part_size}"] if part.part_size else []
                if part.material:
                    extra.append(f"材料：{part.material}")
                if part.mold:
                    extra.append(f"模具：{part.mold}")
                if extra:
                    bind(self._part_text_label("　".join(extra), small=True),
                         0, 0, r=row + 1, span=5)
                    row += 2
                else:
                    row += 1
            else:
                bind(self._part_text_label(part.material), 3, mat_w)
                bind(self._part_text_label(part.mold), 4, mold_w)
                row += 1

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.project is None or not hasattr(self, "_col_timer"):
            return
        self._col_timer.start()

    def showEvent(self, event):
        super().showEvent(event)
        # 面板宽度可能被内容撑着一直不变（滚动区里的 setWidgetResizable），
        # 这时窗口变窄只会改视口宽度、不会给面板发 resizeEvent。
        # 监听外层滚动区的视口尺寸，才能跟着重排。
        if getattr(self, "_scroll_watched", False):
            return
        p = self.parentWidget()
        while p is not None:
            if isinstance(p, QAbstractScrollArea):
                p.viewport().installEventFilter(self)
                self._scroll_watched = True
                break
            p = p.parentWidget()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Resize and self.project is not None:
            self._col_timer.start()
        return super().eventFilter(obj, event)

    def _on_col_resize(self):
        """窗口尺寸变化后重排零件表。

        不再比较「列宽有没有变」再决定要不要重建：列宽本身受可用宽度影响，
        比来比去容易出现「宽度变了但列宽没变所以没重排」的死角。
        零件行数量很少（个位数），每次防抖后重建一次的开销可以忽略。
        """
        if self.project is None:
            return
        self._apply_part_cols()
        self._fill_parts(self.project)

    # ---------- 零件行的小标签 ----------

    @staticmethod
    def _part_no_label(part) -> QLabel:
        lab = QLabel(part.part_no or "—")
        lab.setStyleSheet(
            f"font-size: 13px; font-weight: 600; color: {C['accent']}; border: none;"
            f"font-family: 'Consolas', 'Cascadia Mono', 'Menlo', monospace;")
        lab.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        return lab

    def _part_status_label(self, part) -> QLabel:
        """零件成熟度：IS / OTS / 未到（灰色短横）。数据来自门户，没有就留空。"""
        st = self.part_status.get((part.part_no or "").strip().upper(), "")
        lab = QLabel(st or "—")
        self._style_status(lab, st)
        lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lab.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        return lab

    @staticmethod
    def _style_status(lab: QLabel, st: str) -> None:
        """按成熟度给状态标签上色（IS 绿 / OTS 紫 / 无记录灰）。"""
        lab.setTextFormat(Qt.TextFormat.PlainText)
        lab.setText(st or "—")
        if st:
            fg, bg = status_colors(st)
            lab.setStyleSheet(
                f"font-size: 12px; font-weight: 600; color: {fg}; background: {bg};"
                f"border: none; border-radius: 4px; padding: 1px 7px;")
            lab.setToolTip("IS：ISR 认可" if st == "IS" else "OTS：工装样件认可")
        else:
            lab.setStyleSheet(f"font-size: 12px; color: {C['text_faint']}; border: none;")
            lab.setToolTip("")

    @staticmethod
    def _part_name_label(part, wrap: bool = False) -> QLabel:
        # 新建项目时填的「尺寸」紧跟在名称后面显示，点击零件行可以修改
        text = part.part_name or "—"
        if part.part_size:
            text = f"{text}　{part.part_size}"
        lab = QLabel(text)
        lab.setToolTip("双击修改名称、尺寸、材料、模具信息")
        lab.setStyleSheet(
            f"font-size: 13px; border: none; color: "
            f"{C['text'] if part.part_name else C['text_faint']};")
        # 一律允许换行：列宽由网格决定，超长名称换行而不是把面板撑出横向滚动条
        lab.setWordWrap(True)
        lab.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        return lab

    @staticmethod
    def _part_text_label(text: str, small: bool = False) -> QLabel:
        """材料 / 模具列：有值显示值，没值显示淡灰「—」。

        留空会让整列看起来像没加载出来；给个占位符 + 提示，
        用户才知道这两列是「待填写」而不是「坏了」。
        """
        lab = QLabel(text or "—")
        size = "11px" if small else "12px"
        lab.setStyleSheet(
            f"font-size: {size}; border: none; color: {C['text_sub'] if text else C['text_faint']};")
        if not text:
            lab.setToolTip("双击零件行可填写")
        lab.setWordWrap(True)
        if text and text_width(str(text)) > 14:      # 短内容整格都看得见，不必再弹提示
            lab.setToolTip(html.escape(str(text)))   # 提示框也会解析富文本
        lab.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        return lab

    def _fill_milestones(self, project: Project):
        """开发节点、模具信息、关键词、备注。"""
        clear_layout(self.ms_layout)
        if not project.milestones:
            empty = QLabel("尚未填写开发节点")
            empty.setStyleSheet(f"font-size: 13px; color: {C['text_faint']}; border: none;")
            self.ms_layout.addWidget(empty)
        order = sorted(range(len(project.milestones)),
                       key=lambda i: (project.milestones[i].done, pdate(project.milestones[i].date) or date.max))
        for idx in order:
            m = project.milestones[idx]
            self.ms_layout.addWidget(self._milestone_row(project, idx, m))

        # 模具 PO 记编号（老数据存的是「有」，没有编号，原样显示）；认可时间有才显示
        # 这一行含 <span> 富文本，用户字段必须转义，否则 <b> 等会被当标签
        mold = []
        if project.mold_supplier:
            mold.append("模具供应商："
                        + html.escape(project.mold_supplier.replace(chr(10), " / ")))
        if project.mold_po == "有":
            mold.append("模具 PO：已下单")
        elif project.mold_po:
            mold.append(f"模具 PO：{html.escape(project.mold_po)}")
        else:
            # 未下单是立项阶段的常态，不是异常：用普通文字，红色只留给真正要处理的问题
            mold.append(f'<span style="color:{C["text_faint"]}">模具 PO：未下单</span>')
        if project.mold_isr:
            mold.append(f"认可时间：{html.escape(project.mold_isr)}")
        self.mold.setText("　　".join(mold) if mold else "")

        clear_layout(self.keywords_row)
        for kw in (project.keywords or "").split():
            chip = QLabel(kw)
            chip.setTextFormat(Qt.TextFormat.PlainText)
            chip.setStyleSheet(f"""
                background: {C['accent_soft']}; color: {C['accent']};
                border-radius: 9px; padding: 2px 10px; font-size: 12px; border: none;
            """)
            self.keywords_row.addWidget(chip)
        self.keywords_row.addStretch()
        self._rebuild_fee(project.mold_fee_ratios or [""])
        self._fill_notes(project)

    def show_srm(self, summary: dict | None, items: list[dict] | None = None,
                 isr_note: str | None = None, scope: str = ""):
        """显示该零件在 Valeo 门户的 PQA 进度。summary 为 None 表示门户里没有这个零件。"""
        # 统一用 clear_layout（内部就是 detach：hide + deleteLater）。
        # 不要 setParent(None)：那会让控件先变成独立顶层窗口（Windows 任务栏会闪）
        clear_layout(self.srm_layout)

        if summary is None:
            self.srm_title.setText("Valeo 门户进度")
            lab = QLabel("门户中未找到该零件，请先在「Valeo 门户」同步")
            lab.setStyleSheet(f"font-size: 12px; color: {C['text_faint']}; border: none;")
            self.srm_layout.addWidget(lab)
            return

        # scope：多零件项目只显示其中一个零件的进度，标题里写明是哪个零件
        self.srm_title.setText(f"Valeo 门户进度（{scope}{summary['total']} 项，未完成 {summary['open_total']} 项）")
        if scope:
            tip = QLabel("本项目有多个零件，这里只显示其中一个零件的进度；其余零件请在「Valeo 门户」页查看")
            tip.setStyleSheet(f"font-size: 12px; color: {C['text_faint']}; border: none;")
            self.srm_layout.addWidget(tip)
        if isr_note:
            n = QLabel(isr_note)
            n.setWordWrap(True)
            n.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; border: none;")
            self.srm_layout.addWidget(n)
        # 分两行、用纯文本：长富文本行在小字号下会因字体回退把字挤在一起
        stages_txt = "　".join(
            f"{st} {c['done']}/{c['total']}"
            for st in ("DESV", "PROV", "SISV")
            for c in [summary["stages"].get(st) or {"total": 0, "done": 0, "open": 0}])
        l1 = QLabel(stages_txt)
        l1.setStyleSheet("font-size: 12px; border: none;")
        self.srm_layout.addWidget(l1)

        tail = f'<span style="color:{C["danger"]}">未完成 {summary["open_total"]} 项</span>'
        if summary.get("next_plan"):
            tail += (f'　<span style="color:{C["text_sub"]}">下一步计划完成</span> '
                     f'<b>{html.escape(str(summary["next_plan"]))}</b>')
        l2 = QLabel(tail)
        l2.setStyleSheet("font-size: 12px; border: none;")
        self.srm_layout.addWidget(l2)

        pending = items or []
        for it in pending[:3]:
            # 事项名拼进了富文本：名称里的 < > & 必须转义，否则会被当成标签，文字显示错乱
            name = html.escape(str(it["name"]))
            line = QLabel(f'<span style="color:{C["text_faint"]}">{html.escape(str(it["stage"]))}</span>　'
                          f'{name}　'
                          f'<span style="color:{C["danger"]}">'
                          f'{html.escape(str(it["plan"] or "—"))}</span>')
            line.setStyleSheet("font-size: 12px; border: none;")
            line.setToolTip(html.escape(str(it["name"])))
            self.srm_layout.addWidget(line)
        if len(pending) > 3:
            more = QLabel(f'另有 {len(pending) - 3} 项未完成，详见「Valeo 门户」')
            more.setStyleSheet(f"font-size: 12px; color: {C['text_faint']}; border: none;")
            self.srm_layout.addWidget(more)

    def _milestone_row(self, project: Project, idx: int, m) -> QWidget:
        """一行开发节点：[✓ 节点名] 日期  倒计时  备注。"""
        row = QWidget()
        lay = QHBoxLayout(row)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(14)

        check = QCheckBox(m.name or "（未命名）")
        check.setChecked(m.done)
        check.setCursor(Qt.CursorShape.PointingHandCursor)
        check.toggled.connect(lambda done, i=idx: self.milestone_toggled.emit(project, i, done))
        check.setStyleSheet("font-size: 13px; border: none; spacing: 8px;")

        def label(text, width=0):
            lab = QLabel(text)
            lab.setTextFormat(Qt.TextFormat.PlainText)   # 日期/备注是用户数据
            lab.setStyleSheet("font-size: 13px; border: none;")
            if width:
                lab.setFixedWidth(width)
            return lab

        date_lab = label(m.date, 92)
        if m.done:
            txt, color = "已完成", C["text_faint"]
        else:
            txt, color = days_badge(m.date)
        due_lab = label(txt, 84)
        due_lab.setStyleSheet(f"font-size: 13px; font-weight: 600; color: {color}; border: none;")
        note_lab = label(m.note)
        note_lab.setStyleSheet(f"font-size: 12px; color: {C["text_faint"]}; border: none;")

        if m.done:   # 已完成：灰显 + 删除线
            for lab in (check, date_lab, note_lab):
                font = lab.font()
                font.setStrikeOut(True)
                lab.setFont(font)
            check.setStyleSheet(f"font-size: 13px; border: none; spacing: 8px; color: {C['text_faint']};")
            date_lab.setStyleSheet(f"font-size: 13px; border: none; color: {C['text_faint']};")

        for w in (check, date_lab, due_lab, note_lab):
            lay.addWidget(w)
        lay.addStretch()
        return row
