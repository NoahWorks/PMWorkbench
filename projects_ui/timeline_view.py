"""时间线视图：纵轴 Valeo 门户零件，横轴日期，自绘甘特图。

数据来自 SRM 门户（未完成事项的计划完成时间）。显示规则：
  · 整体范围固定 1 个月（今天起 30 天），过去的时间不占位置；
  · 已逾期的事项不画跨越线，统一顶在最左侧，标出逾期条数；
  · 当前周与下一周逐日标注，其后按周标注；
  · 每天一个圆点，同一天多条合并显示条数。
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import date, timedelta

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from .theme import C, FS

LEFT_W = 262          # 左侧零件列宽
HEADER_H = 48         # 顶部日期轴高（时间线自己的轴，与表格表头不是一回事）
#: 时间线行高。与表格行高分开命名：两者数值不同（46 / 32），
#: 共用一个 ROW_H 名字时改表格行高会连带把时间线撑变形。
TIMELINE_ROW_H = 46
ROW_H = TIMELINE_ROW_H      # 兼容旧名（本文件内绘制代码仍读 ROW_H）
MIN_DAY_W = 8.0
MAX_DAY_W = 46.0

# 状态 → 调色板键。取色要现取（C 在切换外观时原地更新），不能在导入时算成颜色值
_STATUS_KEY = {
    "未提交": "accent",
    "待批准": "warn",
    "已退回": "danger",
    "未开始": "text_faint",
    "不适用": "text_faint",
}


def status_color(status: str) -> str:
    return C[_STATUS_KEY.get(status, "accent")]


@dataclass
class Ev:
    day: date
    text: str
    stage: str = ""
    status: str = ""
    count: int = 1          # 同一天合并的事项数
    tid: str = ""           # 手动待办 id（非空则为待办，不是门户事项）
    done: bool = False
    raw: list = field(default_factory=list)   # 同一天合并前的原始事项（弹窗逐条列出）


@dataclass
class Row:
    label: str              # 零件号 · 零件名
    sub: str = ""           # 项目 · 阶段进度
    part_no: str = ""
    events: list[Ev] = field(default_factory=list)
    overdue_n: int = 0      # 逾期条数
    overdue_last: str = ""  # 逾期项里最晚的截止日
    open_total: int = 0


class TimelineCanvas(QWidget):
    part_clicked = Signal(str)
    day_clicked = Signal(object)   # (行标题, 零件号, 日期, [Ev, ...])

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows: list[Row] = []
        self.start: date = date.today()
        self.end: date = date.today() + timedelta(days=30)
        self.daily_end: date = date.today() + timedelta(days=8)
        self._hover: tuple[int, float] | None = None
        self._rects: list[tuple[QRectF, Ev, str]] = []
        self.setMouseTracking(True)
        self.setMinimumHeight(HEADER_H + 3 * ROW_H)
        # 用像素字号与全站令牌一致：磅值会随系统 DPI 缩放比例漂移
        f = QFont(self.font())
        f.setPixelSize(FS["body"])
        self.setFont(f)

    # ---------------------------------------------------------------- 数据
    def set_data(self, rows: list[Row], start: date, end: date, daily_end: date):
        self.rows = rows
        self.start = start
        # 范围固定今天起 30 天：调用方传得更宽也要钳住，否则列宽/最小宽度被撑爆，
        # 轴外事件画到画布外看不见、还占着点击区域
        self.end = max(start, min(end, start + timedelta(days=30)))
        self.daily_end = min(daily_end, self.end)
        # QScrollArea 的 widgetResizable 只认 minimumSize，不认 sizeHint：
        # 不在这里撑高，画布会被压成视口高度，超出的行永远看不到，也不出现滚动条
        self.setMinimumHeight(HEADER_H + max(3, len(rows)) * ROW_H + 12)
        # 最小密度下放不下时不能把右侧日期裁掉：锁住最小宽度，
        # 窄窗口下由外层滚动区出横向滚动条，而不是把最后几天藏起来
        self.setMinimumWidth(int(LEFT_W + self._days() * MIN_DAY_W + 30))
        self.updateGeometry()
        self.update()

    def _days(self) -> int:
        return max(1, (self.end - self.start).days + 1)

    def _day_w(self) -> float:
        avail = max(200, self.width() - LEFT_W - 30)   # 右侧多留 12px：最后一天的日期标签不贴边
        return max(MIN_DAY_W, min(MAX_DAY_W, avail / self._days()))

    def sizeHint(self):
        from PySide6.QtCore import QSize
        return QSize(LEFT_W + 620, HEADER_H + max(3, len(self.rows)) * ROW_H + 12)

    def _x(self, d: date) -> float:
        return LEFT_W + (d - self.start).days * self._day_w()

    def _row_h(self) -> float:
        """行高随可用高度自适应：零件少时把行撑高铺满，避免下半屏一片空白。

        上限 64px——再高圆点就飘在行中间、和左侧文字拉得太开。
        行数多到一屏放不下时回到 ROW_H，靠滚动看。
        """
        avail = self.height() - HEADER_H - 4
        n = max(1, len(self.rows))
        if avail / n <= ROW_H:
            return ROW_H
        return min(64.0, avail / n)

    def _body_h(self) -> float:
        # 画布被拉伸时（widgetResizable）背景和竖线要跟着到底，否则下面留白。
        # 行高按实际行高算：行被撑高时，用固定行高算出来的底部会比真实内容短一截。
        return max(self.height(), HEADER_H + len(self.rows) * self._row_h())

    # ---------------------------------------------------------------- 绘制
    def paintEvent(self, _e):
        self._rects = []
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(C["card"]))

        day_w = self._day_w()
        total_w = LEFT_W + self._days() * day_w
        # 滚动偏移：表头要固定在视口顶部，否则往下翻就不知道圆点对应哪天
        off = self._scroll_offset()

        # 行背景 + 横线：只画真实存在的行。之前铺满控件高度，
        # 零件只有两三行时右侧几十条空行和真行长得一样，分不清哪行有内容
        n_rows = len(self.rows)
        row_h = self._row_h()
        # 网格铺满整个可视区：零件只有两三行时下面留半屏空白很难看，
        # 补画空行（只画斑马纹和横线，不画圆点），视觉上表格是连续的。
        # 空行没有左侧零件名，和有内容的行一眼能分清，不会混淆。
        n_fill = max(n_rows, int((self.height() - HEADER_H) // row_h) + 1)
        hover_idx = self._hover[0] if self._hover else None
        for i in range(n_fill):
            y = HEADER_H + i * row_h
            # 斑马纹只画真实行：空行也上色的话，3 行数据看起来像 10 行
            if i % 2 == 1 and i < n_rows:
                p.fillRect(QRectF(LEFT_W, y, total_w - LEFT_W, row_h), QColor(C["card_alt"]))
            if i == hover_idx:
                # 悬停整行淡色高亮：让用户看出这一行可以点
                p.fillRect(QRectF(0, y, total_w, row_h), QColor(C["accent_soft"]))
            p.setPen(QPen(QColor(C["border_soft"]), 1))
            p.drawLine(QPointF(LEFT_W, y + row_h), QPointF(total_w, y + row_h))

        # 今天（= 左边界）：红色竖线，标记「现在」，一直画到网格底部
        grid_bottom = float(HEADER_H + n_fill * row_h)
        p.setPen(QPen(QColor(C["danger"]), 1.6))
        p.drawLine(QPointF(LEFT_W, HEADER_H), QPointF(LEFT_W, grid_bottom))

        self._draw_left(p, row_h)

        for i, r in enumerate(self.rows):
            self._draw_row(p, r, HEADER_H + i * row_h, day_w, row_h)

        p.setPen(QPen(QColor(C["border_strong"]), 1))
        p.drawLine(QPointF(LEFT_W, off), QPointF(LEFT_W, grid_bottom))

        if not self.rows:
            p.setPen(QColor(C["text_faint"]))
            f = p.font()
            f.setPixelSize(FS["subtitle"])
            p.setFont(f)
            p.drawText(QRectF(0, HEADER_H, self.width(), self.height() - HEADER_H),
                       Qt.AlignmentFlag.AlignCenter,
                       "暂无零件数据\n请先在「Valeo 门户」页同步数据")
        elif not any(r.left() > LEFT_W + 20 for r, _ev, _k in self._rects):
            # 事项全部逾期、被顶到最左端时，右侧 30 天是一片空白，
            # 看着像没渲染出来。这里说明一句，避免误判为故障
            p.setPen(QColor(C["text_faint"]))
            f = p.font()
            f.setPixelSize(FS["subtitle"])
            p.setFont(f)
            # 提示块居中于整个网格区（不是只居中于前几行），否则行少时偏在上半部
            area = QRectF(LEFT_W + 24, HEADER_H,
                          max(60.0, total_w - LEFT_W - 48),
                          max(ROW_H, self.height() - HEADER_H))
            # 压在斑马纹和横线上会糊，先铺一块同色底
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(C["card"]))
            p.drawRoundedRect(QRectF(area.center().x() - 118, area.center().y() - 22,
                                     236, 44), 6, 6)
            p.setPen(QColor(C["text_faint"]))
            p.drawText(area, Qt.AlignmentFlag.AlignCenter,
                       "当前 30 天内无计划事项\n逾期事项已集中标记在最左侧")
        # 表头最后画：固定粘在可见顶部，盖住滚上来的行与空状态提示，
        # 否则滚动后提示块会穿透到粘顶表头上面
        self._draw_axis(p, total_w, day_w, top=off, grid_bottom=grid_bottom)
        self._draw_left_header(p, off)
        p.end()

    def _scroll_offset(self) -> float:
        """粘顶表头在画布坐标里的 y：视口左上角映射到画布的位置。"""
        vp = self.parentWidget()
        return float(self.mapFrom(vp, QPoint(0, 0)).y()) if vp is not None else 0.0

    def _in_sticky_header(self, pos) -> bool:
        """pos 是否落在粘顶表头上。表头盖住的行不能再响应点击/悬停（穿透）。"""
        top = self._scroll_offset()
        return top <= pos.y() < top + HEADER_H

    def _draw_axis(self, p: QPainter, total_w: float, day_w: float, top: float = 0.0,
                   grid_bottom: float | None = None):
        """画顶部日期轴：月份带、日刻度、周一标注。top 为粘顶后的绘制起点。

        grid_bottom 传实际内容底部（行被撑高时按实际行高算）；
        不传时按实际行高自行推算，不再用固定行高。
        """
        p.fillRect(QRectF(0, top, total_w, HEADER_H), QColor(C["bg_alt"]))
        if grid_bottom is None:
            grid_bottom = float(HEADER_H + max(len(self.rows), 1) * self._row_h())
        d = self.start
        while d <= self.end:
            x = self._x(d)
            daily = d <= self.daily_end
            is_monday = d.weekday() == 0
            # 竖线：逐日区用浅色、周一用深色；非逐日区只要列宽够也画一条更淡的，
            # 否则周一之间那 6 天完全没有刻度，看着像日期跳档
            mid = d.weekday() == 3          # 周四：周与周之间的中点
            if daily or is_monday:
                p.setPen(QPen(QColor(C["hover"] if daily else C["border_strong"]), 1))
                p.drawLine(QPointF(x, top + 26), QPointF(x, grid_bottom))
            elif day_w >= 7:
                p.setPen(QPen(QColor(C["border_soft"]), 1))
                p.drawLine(QPointF(x, top + 34), QPointF(x, grid_bottom))
            # 月份（起点不是 1 号时，在起点标出当前月份）
            if d == self.start and d.day != 1:
                p.setPen(QPen(QColor(C["text_sub"])))
                p.drawText(QRectF(x + 4, top + 2, 76, 15), Qt.AlignmentFlag.AlignLeft, f"{d.month}月")
            if d.day == 1:
                p.setPen(QPen(QColor(C["track"]), 1))
                p.drawLine(QPointF(x, top + 12), QPointF(x, top + HEADER_H))
                p.setPen(QPen(QColor(C["text_sub"])))
                p.drawText(QRectF(x + 4, top + 2, 76, 15), Qt.AlignmentFlag.AlignLeft,
                           f"{d.year % 100}年{d.month}月" if d.month == 1 else f"{d.month}月")
            # 日期数字：逐日区全标；非逐日区标周一，列宽够时周四也标一个淡色的
            show = daily or is_monday or (mid and day_w >= 9)
            if show:
                txt = f"{d.day}" if d.month == self.start.month else f"{d.month}/{d.day}"
                p.setPen(QPen(QColor(C["text"] if daily else C["text_faint"])))
                # 第一天（今天）居中会有一半落在左侧零件列里，被 _draw_left_header
                # 盖掉只剩「0」；这里夹到左边界内并改左对齐
                rx = x - day_w / 2
                align = Qt.AlignmentFlag.AlignHCenter
                if rx < LEFT_W + 2:
                    rx, align = LEFT_W + 4, Qt.AlignmentFlag.AlignLeft
                p.drawText(QRectF(rx, top + 28, day_w, 16), align, txt)
            d += timedelta(days=1)
        p.setPen(QPen(QColor(C["border_strong"]), 1))
        p.drawLine(QPointF(0, top + HEADER_H), QPointF(total_w, top + HEADER_H))

    def _draw_left_header(self, p: QPainter, top: float):
        """左侧表头：固定在可见顶部，和日期轴一起不随内容滚动。"""
        p.fillRect(QRectF(0, top, LEFT_W, HEADER_H), QColor(C["bg_alt"]))
        p.setPen(QPen(QColor(C["text_sub"])))
        p.drawText(QRectF(14, top + 13, 140, 18), Qt.AlignmentFlag.AlignLeft, "零件（Valeo 门户）")
        p.setPen(QPen(QColor(C["danger"])))
        p.drawText(QRectF(LEFT_W - 86, top + 13, 74, 18), Qt.AlignmentFlag.AlignRight,
                   f"今天 {date.today():%m-%d}")

    def _draw_left(self, p: QPainter, row_h: float):
        """画左侧固定列：零件号、零件名、未完成数与项目名。"""
        p.fillRect(QRectF(0, HEADER_H, LEFT_W, self._body_h()), QColor(C["card"]))
        # 左侧也补横线：右侧网格铺满后，左侧若是一条纯白到底会从分界线断开
        n_fill = max(len(self.rows), int((self.height() - HEADER_H) // row_h) + 1)
        p.setPen(QPen(QColor(C["border_soft"]), 1))
        for i in range(n_fill):
            y = HEADER_H + (i + 1) * row_h
            p.drawLine(QPointF(0, y), QPointF(LEFT_W, y))
        for i, r in enumerate(self.rows):
            y = HEADER_H + i * row_h
            # 用 DemiBold 而不是 Bold：中文在 700 字重下笔画会糊成一团
            f = QFont(self.font())
            f.setWeight(QFont.Weight.DemiBold)
            p.setFont(f)
            name = QFontMetrics(f).elidedText(r.label, Qt.TextElideMode.ElideRight, LEFT_W - 30)
            p.setPen(QPen(QColor(C["text"])))
            p.drawText(QRectF(14, y + 6, LEFT_W - 30, 18), Qt.AlignmentFlag.AlignLeft, name)
            if r.sub:
                f2 = QFont(self.font())
                f2.setWeight(QFont.Weight.Medium)
                p.setFont(f2)
                sub = QFontMetrics(f2).elidedText(r.sub, Qt.TextElideMode.ElideRight, LEFT_W - 30)
                p.setPen(QPen(QColor(C["text_faint"])))
                p.drawText(QRectF(14, y + 24, LEFT_W - 30, 16), Qt.AlignmentFlag.AlignLeft, sub)

    def _draw_row(self, p: QPainter, r: Row, y: float, day_w: float, row_h: float):
        """画一行：左侧零件信息、逾期标记、按日期的节点与胶囊。"""
        cy = y + row_h / 2
        # 逾期：统一顶在最左侧，不画跨越到今天的线
        if r.overdue_n:
            x0 = LEFT_W + 8
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(C["danger"]))
            p.drawPolygon(QPolygonF([QPointF(x0, cy - 5), QPointF(x0 + 8, cy),
                                     QPointF(x0, cy + 5)]))
            p.setPen(QPen(QColor(C["danger"])))
            txt = f"逾期 {r.overdue_n} 项"
            if r.overdue_last and self.width() >= 1120:
                txt += f"　截止 {r.overdue_last}"
            # 画在行顶部：与中线的日期点垂直错开，点才能落在真实日期上
            p.drawText(QRectF(x0 + 12, y + 3, 200, 14), Qt.AlignmentFlag.AlignLeft, txt)

        fm = QFontMetrics(self.font())
        last_right = LEFT_W

        # 同一天的所有事项 / 待办合并成一个点，点开看明细
        by_day: dict[date, list[Ev]] = {}
        for e in r.events:
            # 30 天范围外的事件不画（待办可定到很远）：画出去会落到轴外，
            # 既看不见又留一个点不到的点击区；到期进范围后自然会出现
            if self.start <= e.day <= self.end:
                by_day.setdefault(e.day, []).append(e)

        for day in sorted(by_day):
            evs = by_day[day]
            x = max(self._x(day) + day_w / 2, last_right + 6)
            has_todo = any(e.tid for e in evs)
            color = QColor(C["warn"]) if has_todo else QColor(
                status_color(evs[0].status))
            n = sum(max(1, e.count) for e in evs)
            rad = 5.4 if n > 1 else 4.2
            p.setPen(QPen(color, 1.2))
            p.setBrush(color)
            p.drawEllipse(QPointF(x, cy), rad, rad)
            self._rects.append((QRectF(x - 9, cy - 10, 18, 20),
                                (r.label, r.part_no, day, evs), "day"))
            # 数量：空间够才标，避免压住下一个点
            if n > 1:
                label = str(n)
                tw = fm.horizontalAdvance(label) + 4
                nxt = min((max(self._x(o) + day_w / 2, last_right + 12)
                           for o in by_day if o > day), default=self.width() + 1e6)
                if x + rad + tw < nxt and x + rad + tw < self.width():
                    p.setPen(QPen(color))
                    p.drawText(QRectF(x + rad + 1, cy - 8, tw, 16),
                               Qt.AlignmentFlag.AlignLeft, label)
            last_right = x + rad

    # ---------------------------------------------------------------- 交互
    def day_tip(self, payload) -> str:
        """鼠标停在日期圆点上时的提示：哪一天、几项、分别是什么。

        圆点很小、上面只有颜色，不点开就不知道是哪件事；只靠行高亮提示不够。
        """
        _label, _part, day, evs = payload
        total = sum(max(1, e.count) for e in evs)
        lines = [f"{day:%Y-%m-%d}　共 {total} 项"]
        for e in evs[:5]:
            kind = "待办" if e.tid else (e.stage or "事项")
            state = "（已完成）" if e.done else (f"（{e.status}）" if e.status else "")
            extra = f" ×{e.count}" if e.count > 1 else ""
            lines.append(f"· {kind}：{e.text}{extra}{state}")
        if len(evs) > 5:
            lines.append(f"……另有 {len(evs) - 5} 条")
        lines.append("")
        lines.append("单击查看当天全部明细")
        return "\n".join(lines)

    def _row_at(self, pos) -> int | None:
        # pos 已经是画布自身坐标（Qt 按滚动位置换算好了），绘制时行的位置也是画布坐标
        # （HEADER_H + 行号 × 行高），所以这里只做「画布坐标 → 行号」这一层换算。
        # 不能再减一次滚动偏移：那样滚动 300px 就会整体偏 6 行，点到的不是看到的零件。
        # 行高仍用 _row_h()，与绘制保持同一口径（零件少时行会被撑高到 64）。
        y = pos.y() - HEADER_H
        if y < 0:
            return None
        idx = int(y // self._row_h())
        return idx if 0 <= idx < len(self.rows) else None

    def mouseMoveEvent(self, ev):
        pos = ev.position()
        if self._in_sticky_header(pos):
            # 表头下面盖着的行不响应悬停，否则鼠标在表头上会弹出被盖住那天的提示
            if self.toolTip():
                self.setToolTip("")
            if self._hover is not None:
                self._hover = None
                self.update()
            self.setCursor(Qt.CursorShape.ArrowCursor)
            super().mouseMoveEvent(ev)
            return
        # 悬停在日期点上：可点开当天明细，先把「哪天、几项」提示出来
        for rect, payload, kind in self._rects:
            if kind == "day" and rect.contains(pos):
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                # 提示里含待办/事项原文：转义后用 <qt> 包住，
                # 否则原文里的 <...> 会被工具提示当 HTML 吞掉
                tip = "<qt>" + html.escape(self.day_tip(payload)).replace("\n", "<br>") + "</qt>"
                if self.toolTip() != tip:
                    self.setToolTip(tip)
                if self._hover is not None:
                    self._hover = None
                    self.update()
                return
        # 离开圆点后清掉提示，否则鼠标移到别处还会弹出上一条
        if self.toolTip():
            self.setToolTip("")
        idx = self._row_at(pos)
        hit = idx if (idx is not None and pos.x() >= LEFT_W) else None
        if hit != (self._hover[0] if self._hover else None):
            # 只做行高亮，不弹提示框：一长串事项列表会把时间线盖住，
            # 需要细节时点一下就能到门户页看
            self._hover = (hit, 0) if hit is not None else None
            self.update()
            self.setCursor(Qt.CursorShape.PointingHandCursor if hit is not None
                           else Qt.CursorShape.ArrowCursor)
        super().mouseMoveEvent(ev)

    def mousePressEvent(self, ev):
        pos = ev.position()
        if self._in_sticky_header(pos):
            super().mousePressEvent(ev)   # 点表头不能穿透到被它盖住的行/圆点
            return
        for rect, payload, kind in self._rects:
            if rect.contains(pos):
                if kind == "day":
                    self.day_clicked.emit(payload)
                    return
                break
        idx = self._row_at(pos)
        if idx is not None and pos.x() >= LEFT_W:
            part = self.rows[idx].part_no
            if part:
                self.part_clicked.emit(part)
        super().mousePressEvent(ev)

    def leaveEvent(self, ev):
        self._hover = None
        self.update()
        super().leaveEvent(ev)
