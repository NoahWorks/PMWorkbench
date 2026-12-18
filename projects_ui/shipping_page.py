"""发货管理页：台账表格 / 详情（单头 + 零件明细 + 变更历史）/ 导出 Excel / 生成收货单 PDF。"""

from __future__ import annotations

import re
from html import escape

import shutil
import tempfile
from datetime import date
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QPushButton, QSizePolicy, QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from projects_core.errtext import explain
from projects_core.database import ProjectDatabase
from projects_core.version import is_unchanged, stamp_of
from projects_core.delivery_note import render
from projects_core.reports import ReportArchiver
from projects_core.settings import AppSettings
from projects_core.shipping import (DEST_TYPES, LABELS, ExportError, ShipStore, norm_dest,
                                    write_reason)
from .ship_dialog import ITEM_COLUMNS, STATUS_FILTER, ShipDialog
from . import msg as Msg
from .theme import C, H
from .widgets import HiddenColsBar, alive, export_dir, maybe_tip
from .widgets import status_colors
from .worker import Worker

# 表格列：键 | 标题 | 宽度
COLUMNS = [
    ("status_label", "状态", 78), ("id", "单号", 142), ("project", "项目", 160),
    ("parts", "零件明细", 212), ("customer", "收货工厂", 110), ("carrier", "承运", 78),
    ("plan_date", "计划发货", 100), ("actual_date", "实际发货", 100),
    ("countdown", "倒计时", 84), ("qty_total", "数量", 56), ("tracking", "运单号", 128),
]
DETAIL_FIELDS = [
    ("dest_type", "发货地"), ("doc_no", "发票/送货单号"),
    ("carrier", "承运方式"), ("tracking", "运单号"), ("plan_date", "计划发货日"),
    ("actual_date", "实际发货日"), ("remark", "备注"),
]
ACTION_LABEL = {"create": "创建", "update": "修改", "delete": "删除"}


def _fmt_days(n, shipped: bool) -> tuple[str, str]:
    if shipped or n is None:
        return "—", C["text_faint"]
    if n < 0:
        return f"逾期 {-n} 天", C["danger"]
    if n == 0:
        return "今天", C["warn"]
    if n <= 7:
        return f"{n} 天后", C["accent"]
    return f"{n} 天后", C["text_faint"]


def _cell(text, color=None, bold=False):
    item = QTableWidgetItem(str(text))
    if color:
        item.setForeground(QColor(color))
    if bold:
        f = item.font()
        f.setBold(True)
        item.setFont(f)
    maybe_tip(item, text)
    return item


class ShippingPage(QWidget):
    """发货台账：上表格 / 下详情。"""

    open_project_requested = Signal(str)  # 项目名
    archived = Signal()                    # 收货单归档进项目了

    def __init__(self, store: ShipStore, db: ProjectDatabase | None, parent=None):
        super().__init__(parent)
        self.store, self.db = store, db
        self.history = store.history
        self.current: dict | None = None
        self.archiver: ReportArchiver | None = None
        self.settings: AppSettings | None = None
        self.soffice: str | None = None
        self._dn_thread = None
        self._dn_running = False
        self._disposed = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 8)   # 底部留白：详情里的按钮不贴着窗口边
        layout.setSpacing(0)

        # ---------- 工具行 ----------
        bar = QHBoxLayout()
        bar.setContentsMargins(16, 10, 16, 10)
        bar.setSpacing(10)
        self.btn_new = QPushButton("＋ 新建发货")
        self.btn_new.setObjectName("accent")
        self.btn_new.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_new.clicked.connect(self._new)
        self.btn_export = QPushButton("导出 Excel")
        self.btn_export.setMinimumWidth(96)      # 不设最小宽度时会被搜索框挤成「导出」两个字
        self.btn_export.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_export.clicked.connect(self._export)
        self.btn_print = QPushButton("批量打印/PDF")
        self.btn_print.setMinimumWidth(116)
        self.btn_print.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_print.setToolTip("把当前筛选出的所有发货单合并导出为一个 PDF（每票一页）")
        self.btn_print.clicked.connect(self._batch_pdf)
        self.btn_import = QPushButton("导入")
        self.btn_import.setMinimumWidth(60)
        self.btn_import.setToolTip("发货 Excel 智能导入、错误清单与整批撤销")
        self.btn_import.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_import.clicked.connect(self._import_excel)
        self.kpi = QLabel("")
        self.kpi.setStyleSheet("font-size: 12px; color: %s; border: none;" % C["text_sub"])
        self.kpi.setMinimumWidth(0)              # 窄窗口下允许被压缩（文字省略），不要顶掉按钮
        self.kpi.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("search")
        self.search_edit.setPlaceholderText("搜索项目 / 零件号 / 收货工厂 / 运单号")
        self.search_edit.setFixedHeight(H["md"])
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(lambda _: self.refresh())
        self.status_filter = QComboBox()
        self.status_filter.addItems(STATUS_FILTER)
        self.status_filter.setFixedHeight(H["md"])
        self.status_filter.setAccessibleName("按状态筛选发货记录")
        self.status_filter.setToolTip("按状态筛选发货记录")
        self.status_filter.currentTextChanged.connect(lambda _: self.refresh())
        bar.addWidget(self.btn_new)
        bar.addWidget(self.btn_import)
        bar.addWidget(self.btn_export)
        bar.addWidget(self.btn_print)
        bar.addWidget(self.kpi)
        bar.addStretch(1)
        self.search_edit.setMinimumWidth(150)
        bar.addWidget(self.search_edit, 2)
        bar.addWidget(self.status_filter)
        layout.addLayout(bar)

        # ---------- 表格 + 详情 ----------
        split = QSplitter(Qt.Orientation.Vertical)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels([c[1] for c in COLUMNS])
        hdr = self.table.horizontalHeader()
        for i, (_, _, w) in enumerate(COLUMNS):
            self.table.setColumnWidth(i, w)
        # 只让「零件明细」单列弹性：两列都 Stretch 时窄窗会被压到几像素，
        # 表头文字叠成「项目 并明」（1100 窗口实测）
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        hdr.setMinimumSectionSize(88)
        hdr.setHighlightSections(False)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.itemSelectionChanged.connect(self._on_select)
        self.table.setToolTip("双击行可编辑，或选中后点下方「编辑」")
        self.table.itemDoubleClicked.connect(lambda _: self._edit())
        self.empty_tip = QLabel("暂无发货记录。点击左上角「＋ 新建发货」录入。", self.table.viewport())
        self.empty_tip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_tip.setStyleSheet(f"color: {C['text_sub']}; font-size: 13px; background: transparent;")
        self.empty_tip.setVisible(False)
        self.table.viewport().installEventFilter(self)
        split.addWidget(self.table)
        self.col_hint = HiddenColsBar(self.table)
        self.col_hint.showAll.connect(self._show_all_cols)
        self.col_hint.autoFit.connect(lambda: setattr(self, "_all_cols", False) or self._fit_cols())
        layout.insertWidget(layout.count() - 1, self.col_hint)

        self.detail_panel = self._build_detail()
        split.addWidget(self.detail_panel)
        split.setHandleWidth(10)
        self.split = split
        # 用户手动拖过分隔条后不再按行数自动分配比例：切页/刷新/改搜索词都不该
        # 把用户调好的布局重置回去。只有用户自己按「恢复默认」才回到自动分配。
        self._user_split = False
        split.splitterMoved.connect(self._on_split_moved)
        split.setSizes([280, 370])   # 详情比台账更需要高度：明细表与操作按钮都在下面
        layout.addWidget(split, 0)
        layout.addStretch(1)     # 多出来的高度留在页面底部，不让分隔条把两块拉满

        self._show_detail(None)      # 初始没有选中记录：明细表与标题先收起来
        self.refresh()

    # ---------- 详情面板 ----------

    def _build_detail(self) -> QFrame:
        """详情面板：单头信息、零件明细表、变更历史、底部操作按钮。"""
        panel = QFrame()
        panel.setObjectName("card")
        h = QHBoxLayout(panel)
        h.setContentsMargins(16, 12, 16, 12)
        h.setSpacing(20)

        left = QVBoxLayout()
        left.setSpacing(4)
        self.d_title = QLabel("选择发货记录以查看详情")
        self.d_title.setTextFormat(Qt.TextFormat.PlainText)   # 项目名是用户数据，不能按富文本解析
        self.d_title.setStyleSheet("font-size: 14px; font-weight: 600; border: none;")
        left.addWidget(self.d_title)
        self.d_fields = QLabel("")
        self.d_fields.setWordWrap(True)
        self.d_fields.setStyleSheet("font-size: 12px; color: %s; border: none;" % C["text"])
        left.addWidget(self.d_fields)
        left.addStretch()
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.btn_edit = QPushButton("编辑")
        self.btn_edit.clicked.connect(self._edit)
        self.btn_delete = QPushButton("删除")
        self.btn_delete.setObjectName("dangerText")
        self.btn_delete.clicked.connect(self._delete)
        actions.addWidget(self.btn_edit)
        actions.addWidget(self.btn_delete)
        actions.addSpacing(16)
        self.lab_cust = QLabel("收货单客户")
        self.lab_cust.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; border: none;")
        actions.addWidget(self.lab_cust)
        self.customer_edit = QLineEdit()
        self.customer_edit.setObjectName("field")
        self.customer_edit.setPlaceholderText("客户名称（选填）")
        self.customer_edit.setMinimumWidth(150)
        self.customer_edit.setMaximumWidth(220)
        self.customer_edit.setToolTip("填写于收货单表头的客户名称；留空则使用该记录的收货工厂")
        actions.addWidget(self.customer_edit)
        self.btn_dn = QPushButton("收货单 PDF")
        self.btn_dn.setToolTip("按 Valeo 收货单模板生成 A4 PDF，并归档到项目的「2.2 出货记录」")
        self.btn_dn.clicked.connect(self._make_delivery_note)
        actions.addWidget(self.btn_dn)
        actions.addStretch()
        left.addLayout(actions)
        h.addLayout(left, 3)

        self.d_items = QTableWidget(0, len(ITEM_COLUMNS))
        self.d_items.setHorizontalHeaderLabels([c[1].replace(" *", "") for c in ITEM_COLUMNS])
        hdr = self.d_items.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        # 名称类字段必须放得下（「主连杆」三个字曾被截成「主…」）；订单号列吃剩余宽度。
        # 「英文名」「订单号」在详情里默认不显示：面板只有 570px，8 列会把订单号压到 24px
        fixed = {"part_no": 92, "qty": 64, "unit": 60, "box_qty": 56, "sample_status": 78}
        for col, (key, _) in enumerate(ITEM_COLUMNS):
            if key in fixed:
                hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
                self.d_items.setColumnWidth(col, fixed[key])
            if key == "part_name":
                hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
            if key in ("name_en", "po_no"):
                self.d_items.setColumnHidden(col, True)
        self.d_items.verticalHeader().setVisible(False)
        self.d_items.setShowGrid(False)
        self.d_items.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.d_items.setWordWrap(False)          # 名称单行省略，行高保持一致
        self.d_items.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.d_items.setMaximumHeight(170)
        mid = QVBoxLayout()
        self.d_items_title = self._small_title("零件明细")
        mid.addWidget(self.d_items_title)
        mid.addWidget(self.d_items, 1)
        mid.addStretch()
        self.d_items.setMinimumWidth(520)        # 8 列放得下的最小宽度，窄窗口下让面板撑开
        h.addLayout(mid, 10)

        self.d_history = QLabel("")
        self.d_history.setWordWrap(True)
        self.d_history.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.d_history.setStyleSheet("font-size: 12px; color: %s; border: none;" % C["text_sub"])
        self.d_history.setAlignment(Qt.AlignmentFlag.AlignTop)
        right_box = QWidget()
        # 不设最小宽时，列宽会被标题「变更历史」的宽度定死，
        # 下面那行时间戳在空格处折成两行
        right_box.setMinimumWidth(232)
        right = QVBoxLayout(right_box)
        right.setContentsMargins(0, 0, 0, 0)
        right.addWidget(self._small_title("变更历史"))
        right.addWidget(self.d_history, 1)
        right.addStretch()
        self.d_history.setMaximumWidth(232)
        self.history_box = right_box
        h.addWidget(right_box, 0)
        # 详情按内容高度走：默认 Preferred 会被分隔条拉满，内容只有几行时下方空一大片
        panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        return panel

    @staticmethod
    def _small_title(text) -> QLabel:
        lab = QLabel(text)
        lab.setStyleSheet("font-size: 12px; font-weight: 600; color: %s; border: none;" % C["text_sub"])
        return lab

    # ---------- 数据 ----------

    version = None          # 由外壳挂上（DataVersion）；单独构造时为 None，表示每次都刷新
    _stamp = None

    def _place_empty_tip(self):
        """空状态提示跟着表格可视区域走。"""
        self.empty_tip.setGeometry(self.table.viewport().rect())

    #: 窄窗口下按此顺序收起低频列（详情面板里都有，不丢信息）
    DROP_ORDER = ["carrier", "qty_total", "actual_date", "plan_date", "tracking"]
    _all_cols = False            # 用户点了「显示全部列」后为 True，不再按窗口宽度收起列

    def _fit_cols(self):
        """宽度不够时收起低频列，避免出现横向滚动条。"""
        tb = getattr(self, "table", None)
        if tb is None or tb.columnCount() == 0:
            return
        if self._all_cols:            # 用户点了「显示全部列」：全部展开，靠横向滚动查看
            idx = {k: i for i, (k, _, _) in enumerate(COLUMNS)}
            for k in self.DROP_ORDER:
                tb.setColumnHidden(idx[k], False)
            self.col_hint.update_hint()
            return
        avail = min(tb.viewport().width(), tb.width() - 2)
        vsb = tb.verticalScrollBar()
        if vsb is not None and vsb.isVisible():
            avail -= vsb.width()
        if avail <= 0:
            return
        idx = {k: i for i, (k, _, _) in enumerate(COLUMNS)}
        for k in self.DROP_ORDER:              # 先全部展开，再按需逐列收起
            if tb.isColumnHidden(idx[k]):
                tb.setColumnHidden(idx[k], False)

        def fixed_sum() -> int:
            return sum(tb.columnWidth(i) for i, (kk, _, _) in enumerate(COLUMNS)
                       if kk != "parts" and not tb.isColumnHidden(i))

        for k in self.DROP_ORDER:
            # 「零件明细」是 Stretch 列，至少留 88px
            if fixed_sum() + 88 + 12 <= avail:
                break
            tb.setColumnHidden(idx[k], True)
        self.col_hint.update_hint()

    def _show_all_cols(self):
        self._all_cols = True
        self._fit_cols()

    def eventFilter(self, obj: QObject, ev: QEvent) -> bool:
        if obj is self.table.viewport() and ev.type() == QEvent.Type.Resize:
            self._place_empty_tip()
            # 在 viewport 的 Resize 里算列宽：此时视口尺寸已经定下来。
            # 放在页面 resizeEvent 里算会拿到上一轮的宽度，窗口放大后列恢复不回来。
            if not getattr(self, "_fitting", False):
                self._fitting = True
                try:
                    self._fit_cols()
                finally:
                    self._fitting = False
        return super().eventFilter(obj, ev)

    def showEvent(self, ev):
        super().showEvent(ev)
        # 切页时页面从隐藏变可见不一定会收到 resizeEvent，
        # 这里补一次，否则上下比例会停在上一次算出来的值上
        if hasattr(self, "split"):
            QTimer.singleShot(0, self._fit_split)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        if hasattr(self, "empty_tip"):
            self._place_empty_tip()
        if hasattr(self, "split"):
            # 延后一帧：resizeEvent 里读到的 split 高度还是上一轮的，
            # 当场算会把比例按旧尺寸设回去
            QTimer.singleShot(0, self._fit_split)
        # 窄窗口藏起统计文字：三个按钮 + 搜索框 + 筛选已经占满，
        # 再留着它会把搜索框挤到按钮上（900px 下重叠 60×42）
        if hasattr(self, "kpi"):
            self.kpi.setVisible(self.width() >= 1080)
        # 窄窗口收起「收货单客户」输入框：这一行已经挤了编辑 / 删除 / 标签 / 输入框 / PDF
        # 五个元素，900px 下输入框会和「收货单 PDF」按钮叠在一起。
        # 留空时收货单表头自动取该记录的收货工厂，不影响出单。
        narrow = self.width() < 1120
        for w in (getattr(self, "lab_cust", None), getattr(self, "customer_edit", None)):
            if w is not None:
                w.setVisible(not narrow)

    @staticmethod
    def _ontime_rate(items: list[dict]) -> tuple[int | None, int]:
        """近 12 个月准时率：只在「有计划日 + 有实际日」的批次里统计。"""
        from datetime import date as _date
        from datetime import datetime as _dt

        def _p(s):
            s = str(s or "").strip()[:10]
            if not s:
                return None
            try:
                return _dt.strptime(s, "%Y-%m-%d").date()
            except ValueError:
                return None

        try:
            cutoff = _date.today().replace(year=_date.today().year - 1)
        except ValueError:           # 2 月 29 日
            from datetime import timedelta as _td
            cutoff = _date.today() - _td(days=365)
        done = ontime = 0
        for it in items:
            act, plan = _p(it.get("actual_date")), _p(it.get("plan_date"))
            if not act or not plan or act < cutoff:
                continue
            done += 1
            if act <= plan:
                ontime += 1
        if not done:
            return None, 0
        return round(ontime * 100 / done), done

    def refresh(self, force: bool = False):
        """数据没变、搜索和筛选条件没变就不重建表格。force=True 强制重建。"""
        q = self.search_edit.text().strip().lower()
        want = self.status_filter.currentText()
        if not force and is_unchanged(self.version, self._stamp, q, want):
            return
        self._stamp = stamp_of(self.version, q, want)
        data = self.store.list()
        rows = [r for r in data["items"] if self._match(r, q, want)]
        self._rows = rows          # 批量打印/导出 PDF 用当前筛选结果
        s = data["summary"]
        # 「延误 0」不该用危险色：0 条延误不是需要警示的状态
        delayed = s["delayed"]
        delay_html = (f'<b style="color:{C["danger"]}">{delayed}</b>' if delayed > 0
                      else f'<b>{delayed}</b>')
        kpi_text = (f'待发 <b style="color:{C["accent"]}">{s["pending"] - s["delayed"]}</b>'
                    f'　·　延误 {delay_html}'
                    f'　·　已发出 <b>{s["shipped"]}</b>　·　共 {s["total"]} 票')
        if s.get("await_recv"):
            kpi_text += f'　·　待签收 <b style="color:{C["warn"]}">{s["await_recv"]}</b>'
        rate, counted = self._ontime_rate(data["items"])
        if rate is not None:
            color = C["success"] if rate >= 90 else (C["warn"] if rate >= 75 else C["danger"])
            kpi_text += (f'　·　准时率 <b style="color:{color}">{rate}%</b>'
                         f'<span style="color:{C["text_sub"]}">（近 12 个月 {counted} 单）</span>')
        self.kpi.setText(kpi_text)
        # 富文本被压缩时首尾都会裁掉半个字（「待」和「票」只剩一半），按纯文字宽给足
        self.kpi.setMinimumWidth(
            self.kpi.fontMetrics().horizontalAdvance(re.sub(r"<[^>]+>", "", kpi_text)) + 8)

        current_id = self.current["id"] if self.current else None
        self.empty_tip.setVisible(not rows)
        # 一条记录都没有时，详情区没有意义（原来会和表格空态同时出现两处提示）
        self.detail_panel.setVisible(bool(rows))
        self._place_empty_tip()
        self.table.blockSignals(True)
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(len(rows))
        select_row = -1
        for r_i, r in enumerate(rows):
            shipped = r["status"] == "shipped"
            base = C["text_faint"] if shipped else C["text"]
            parts = "\n".join(f'{it["part_no"] or "—"} ×{it["qty"]:g}{it["unit"] or ""}'
                              for it in r["items"])
            countdown, cd_color = _fmt_days(r.get("days_left"), shipped)
            values = [
                r["status_label"], r["id"], r["project"], parts, r.get("customer", ""),
                r.get("carrier", ""), r.get("plan_date", ""), r.get("actual_date", "") or "—",
                countdown, r["qty_total_text"], r.get("tracking", "") or "",
            ]
            for c_i, (key, _, _) in enumerate(COLUMNS):
                v = values[c_i]
                if key == "status_label":
                    color = status_colors(r["status_label"])[0]
                    self.table.setItem(r_i, c_i, _cell(v, color, bold=True))
                elif key == "countdown":
                    self.table.setItem(r_i, c_i, _cell(v, cd_color, bold=not shipped))
                elif key in ("project",):
                    self.table.setItem(r_i, c_i, _cell(v, base, bold=not shipped))
                elif key == "parts":
                    item = _cell(v, base)
                    item.setData(Qt.ItemDataRole.UserRole, r["id"])
                    self.table.setItem(r_i, c_i, item)
                else:
                    self.table.setItem(r_i, c_i, _cell(v, base))
            if r["id"] == current_id:
                select_row = r_i
        self.table.setUpdatesEnabled(True)
        self.table.blockSignals(False)
        self.table.resizeRowsToContents()
        if select_row >= 0:
            self.table.selectRow(select_row)
        elif self.table.rowCount():
            self.table.selectRow(0)
        else:
            self._show_detail(None)
        # 上面是 blockSignals 期间改的选中，selectionChanged 不会发出来；
        # 不补这一次，刷新后表格有选中行但详情区是空的、「编辑 / 删除」也点了没反应
        self._on_select()
        self._fit_split()

    def _fit_split(self):
        """按台账行数分配上下高度：行少时不要让表格空占半屏。"""
        if not hasattr(self, "split") or self.split is None:
            return
        if getattr(self, "_user_split", False):
            return                       # 用户手动调过比例：刷新不再覆盖
        if not alive(self, self.table, self.split):
            return
        n = self.table.rowCount()
        row = self.table.verticalHeader().defaultSectionSize()
        head = self.table.horizontalHeader().height()
        top = head + max(n, 3) * row + 4         # 行少时也留出 3 行的视觉空间
        detail = self.detail_panel.sizeHint().height() if self.detail_panel.isVisible() else 0
        handle = self.split.handleWidth()
        # 上限卡死「台账 + 详情」实际需要的高度，剩下的留白给页面底部，
        # 不这样做分隔条会把两块一起拉满，数据只有一行时上半屏全空
        self.split.setMaximumHeight(top + detail + handle + 8)
        self.split.setSizes([top, max(detail, 1)])

    def _on_split_moved(self, *_args) -> None:
        self._user_split = True

    @staticmethod
    def _match(r: dict, q: str, want: str) -> bool:
        if want != "全部状态" and r["status_label"] != want:
            return False
        if not q:
            return True
        hay = " ".join([
            r.get("project", ""), r.get("customer", ""), r.get("tracking", ""),
            r.get("id", ""), r.get("destination", ""), r.get("doc_no", ""),
            *[f'{it["part_no"]} {it["part_name"]} {it["name_en"]}' for it in r["items"]],
        ]).lower()
        return all(word in hay for word in q.split())

    def _on_select(self):
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not rows:
            # 取消选中时把详情和按钮一起复位，否则「编辑 / 删除」看着能点、点了却什么都不发生
            self._show_detail(None)
            return
        sid = self.table.item(rows[0].row(), 3).data(Qt.ItemDataRole.UserRole)
        self._show_detail(self.store.get(sid))

    def _show_detail(self, r: dict | None):
        """把选中的发货记录填进详情面板；无记录时清空并禁用按钮。"""
        prev_id = self.current["id"] if self.current else None
        self.current = r
        if (r["id"] if r else None) != prev_id:
            # 收货单客户是单次填写项、没有按记录记忆：切换/清空记录必须重置，
            # 否则上一条填的客户名会被写到下一条的收货单表头
            self.customer_edit.clear()
        self.btn_dn.setEnabled(r is not None and not self._dn_running)
        self.btn_edit.setEnabled(r is not None)
        self.btn_delete.setEnabled(r is not None)
        self.d_items.setRowCount(0)
        self.d_history.setText("")
        self.d_items.setVisible(r is not None)
        self.d_items_title.setVisible(r is not None)
        if not r:
            self.d_title.setText("选择发货记录以查看详情")
            self.d_fields.setText("从上方列表选择一条记录，查看零件明细与变更历史，并导出收货单 PDF。")
            self.history_box.setVisible(False)
            return
        self.d_title.setText(f'{r["id"]}　{r["project"]}')
        dest = dict(DEST_TYPES).get(norm_dest(r.get("dest_type")), "")
        # 九项挤成一行时只能靠全角空格分隔，读到「发货地 国内 承运方式 DHL」会连成一片。
        # 按「去向 / 单据 / 时间与数量」分三行，每行内用中点隔开。
        groups = [
            [("收货工厂", r.get("customer", "")), ("发货地", dest),
             ("承运方式", r.get("carrier", "")), ("运单号", r.get("tracking", ""))],
            [("发票/送货单号", r.get("doc_no", "")), ("计划发货日", r.get("plan_date", "")),
             ("实际发货日", r.get("actual_date", "") or "—"),
             ("数量合计", r["qty_total_text"])],
            [("签收状态", r.get("recv_state", "")), ("签收日期", r.get("recv_date", "")),
             ("签收人", r.get("recv_by", ""))],
            [("备注", r.get("remark", ""))],
        ]
        lines = []
        for g in groups:
            # 字段值是用户数据，拼进富文本前必须转义，含 < > & 时不能被当标签吃掉
            items = [f'<span style="color:{C["text_faint"]}">{escape(k)}</span> {escape(str(v))}'
                     for k, v in g if v not in ("", "—")]
            if items:
                lines.append(f'<span style="color:{C["text_faint"]}"> · </span>'.join(items))
        self.d_fields.setText("<br>".join(lines))
        self.d_items.setRowCount(len(r["items"]))
        for i, it in enumerate(r["items"]):
            for c, (key, _) in enumerate(ITEM_COLUMNS):
                v = it.get(key, "")
                if v in ("", None):
                    txt = "—"
                elif isinstance(v, float) and v.is_integer():
                    txt = str(int(v))       # 数量 120.0 → 120
                else:
                    txt = str(v)
                self.d_items.setItem(i, c, _cell(txt))
        self.d_items.resizeRowsToContents()
        entries = self.history.recent("ship", r["id"], limit=12) if self.history else []
        self.history_box.setVisible(bool(entries))   # 没有变更记录时不占右侧一条空栏
        if not entries:
            self.d_history.setText("")
            return
        lines = []
        for e in entries:
            act = ACTION_LABEL.get(e.get("action"), e.get("action", ""))
            ts = (e.get("ts") or "")[:16].replace("T", " ")
            if e.get("changes"):
                ch = "；".join(
                    f'{LABELS.get(c["field"], c["field"])}：{c.get("from") or "空"} → {c.get("to") or "空"}'
                    for c in e["changes"])
                lines.append(f'<span style="color:{C["text_faint"]}">{escape(ts)}</span>　{escape(ch)}')
            else:
                lines.append(f'<span style="color:{C["text_faint"]}">{escape(ts)}</span>　{escape(act)}')
        self.d_history.setText("<br>".join(lines))

    def focus_ship(self, ship_id: str):
        """从时间线跳转：清空筛选并选中该单。"""
        self.search_edit.clear()
        self.status_filter.setCurrentText("全部状态")
        self.refresh()
        for r in range(self.table.rowCount()):
            if self.table.item(r, 3).data(Qt.ItemDataRole.UserRole) == ship_id:
                self.table.scrollToItem(self.table.item(r, 0))
                self.table.selectRow(r)
                return

    # ---------- 操作 ----------

    def _new(self):
        if ShipDialog(self.store, self.db, self, parts_pool=self._parts_pool()).exec() == ShipDialog.DialogCode.Accepted:
            self._after_save(None)

    def _edit(self):
        if self.current:
            dlg = ShipDialog(self.store, self.db, self, record=self.current,
                             parts_pool=self._parts_pool())
            if dlg.exec() == ShipDialog.DialogCode.Accepted:
                self._after_save(self.current["id"])

    def _after_save(self, sid):
        self.refresh()
        if sid:
            for r in range(self.table.rowCount()):
                if self.table.item(r, 3).data(Qt.ItemDataRole.UserRole) == sid:
                    self.table.selectRow(r)
                    break

    def _delete(self):
        if not self.current:
            return
        r = self.current
        if not Msg.ask(
                self, "删除发货记录",
                f'确定删除 {r["id"]}（{r["project"]} → {r.get("customer", "")}）吗？\n此操作将记入变更历史。',
                yes="删除", no="取消", danger=True):
            return
        # 与项目/备注/图片删除统一：先写回收站，再删主数据。
        # 回收站里有整条记录的快照，删错了能在「设置 → 回收站」恢复。
        root = self.store.path.parent
        try:
            from projects_core import trash as Trash
            entry = Trash.put(root, "ship",
                              f'{r["id"]} · {r.get("project", "")}',
                              dict(r), by="发货管理")
        except Exception as exc:      # noqa: BLE001  回收站写不进去时必须停下
            Msg.error(self, "删除失败", f"发货记录没有删除：\n{explain(exc)}")
            return
        try:
            self.store.delete(r["id"])
        except Exception as exc:      # noqa: BLE001  主数据删除失败：撤回回收站条目
            from projects_core import trash as Trash
            Trash.rollback(root, entry)
            Msg.error(self, "删除失败", f"发货记录没有删除：\n{explain(exc)}")
            return
        self.current = None
        self.refresh()
        try:
            from projects_core import notice
            notice.notify(f"已删除发货记录 {r['id']}，可在「设置 → 回收站」恢复。")
        except Exception:             # noqa: BLE001  提示失败不影响删除
            pass

    # ---------- 收货单 PDF ----------
    def set_srm_store(self, store):
        """Valeo 门户数据：发货时零件号可以从门户零件里选。"""
        self.srm_store = store

    def _parts_pool(self) -> list[dict]:
        from .part_pick import collect_parts
        return collect_parts(self.db, getattr(self, "srm_store", None))

    def set_services(self, archiver: ReportArchiver, settings: AppSettings):
        self.archiver, self.settings = archiver, settings

    def set_soffice(self, exe: str | None, pending=False):
        self.soffice = exe
        self.btn_dn.setToolTip(
            "按 Valeo 收货单模板生成 A4 PDF，并归档到项目的「2.2 出货记录」" + (
                "" if exe else ("　（正在查找 LibreOffice…）" if pending else
                                "　（需 LibreOffice，可在「设置」中指定路径）")))

    def _make_delivery_note(self):
        ship = self.current
        if not ship or self.archiver is None:
            return
        if not ship.get("items"):
            Msg.warn(self, "收货单", "该发货记录无零件明细，无法生成收货单。")
            return
        self.archiver.ensure_templates()
        customer = self.customer_edit.text().strip()
        keep = bool(self.settings.get("cpk_keep_xlsx", True))
        work = Path(tempfile.mkdtemp(prefix="pmwb_dn_"))
        self._dn_running = True
        self.btn_dn.setEnabled(False)
        self.btn_dn.setText("生成中…")
        self._dn_thread = Worker(render, ship, self.archiver.delivery_template, work, self.soffice,
                                 customer=customer, keep_xlsx=keep)
        # 回调必须接到绑定方法并排队到主线程：接到 lambda 等同直接连接，回调会在子线程里
        # 直接改界面（弹窗、改文字），窗口销毁后还会从子线程抛错。
        self._dn_ctx = {"ship": ship, "work": work}
        self._dn_thread.done.connect(self._delivery_note_done, Qt.ConnectionType.QueuedConnection)
        self._dn_thread.start()

    def _delivery_note_done(self, out, err):
        self._dn_running = False
        if self._disposed or not alive(self):    # 窗口已销毁或已收尾：什么都不碰
            return
        ctx = getattr(self, "_dn_ctx", None) or {}
        ship = ctx.get("ship") or {}
        work = ctx.get("work") or Path(tempfile.gettempdir())
        self.btn_dn.setEnabled(self.current is not None)
        self.btn_dn.setText("收货单 PDF")
        if err is not None:
            shutil.rmtree(work, ignore_errors=True)
            Msg.warn(self, "收货单生成失败", explain(err))
            return
        pdf = Path(out["pdf"])
        files = [pdf] + ([Path(out["xlsx"])] if out.get("xlsx") else [])
        part_no = next((str(x.get("part_no") or "") for x in ship.get("items", []) if x.get("part_no")), "")
        placed = [self.archiver.archive(f, part_no, "shipment")[0] for f in files]
        shutil.rmtree(work, ignore_errors=True)
        self.archived.emit()
        where = "已归档到项目「2.2 出货记录」" if "2.2 出货记录" in placed[0].as_posix() else \
            f"零件号 {part_no or '（空）'} 未匹配到对应项目，暂存于：\n{placed[0].parent}"
        if Msg.ask(self, "收货单已生成",
                   f"{where}\n{placed[0].name}\n\n是否立即打开 PDF？",
                   yes="打开 PDF", no="稍后"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(placed[0])))

    def _import_excel(self):
        from projects_ui.shipping_import_dialog import ShippingImportDialog
        dialog = ShippingImportDialog(self.store, self)
        dialog.imported.connect(lambda: self.refresh(force=True))
        dialog.undone.connect(lambda: self.refresh(force=True))
        dialog.exec()

    def _batch_pdf(self):
        """O15：把当前筛选出的发货单合并成一个 PDF（每票一页，含零件明细与签收）。

        不依赖 LibreOffice：用 Qt 自带的 QTextDocument + QPrinter 直接排版输出，
        既能存 PDF 也能接打印机，现场没有装 Office 也能用。
        """
        rows = list(getattr(self, "_rows", None) or [])
        if not rows:
            Msg.info(self, "批量打印/PDF", "当前筛选条件下没有发货单。")
            return
        default = export_dir() / f"发货单_合并_{date.today():%Y%m%d}_{len(rows)}票.pdf"
        path, _ = QFileDialog.getSaveFileName(self, "导出合并 PDF（每票一页）",
                                              str(default), "PDF 文件 (*.pdf)")
        if not path:
            return
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        from html import escape as _esc
        parts = []
        for r in rows:
            items = r.get("items") or []
            item_rows = "".join(
                "<tr>"
                f"<td>{_esc(str(it.get('part_no') or ''))}</td>"
                f"<td>{_esc(str(it.get('part_name') or ''))}</td>"
                f"<td style='text-align:right'>{_esc(str(it.get('qty') or ''))}</td>"
                f"<td>{_esc(str(it.get('unit') or ''))}</td>"
                f"<td>{_esc(str(it.get('po_no') or ''))}</td>"
                "</tr>" for it in items)
            if not item_rows:
                item_rows = "<tr><td colspan='5'>（无零件明细）</td></tr>"
            sign = (f"签收：{_esc(str(r.get('recv_state') or '未签收'))}"
                    f"　{_esc(str(r.get('recv_date') or ''))}"
                    f"　{_esc(str(r.get('recv_by') or ''))}")
            parts.append(f"""
            <h2 style="margin:0 0 6px 0; font-size:16px;">{_esc(str(r.get('id') or ''))}
              　{_esc(str(r.get('status_label') or r.get('status') or ''))}</h2>
            <table cellspacing="0" cellpadding="4" width="100%" style="font-size:12px;">
              <tr><td width="18%">项目</td><td>{_esc(str(r.get('project') or ''))}</td>
                  <td width="18%">收货工厂</td><td>{_esc(str(r.get('customer') or ''))}</td></tr>
              <tr><td>承运</td><td>{_esc(str(r.get('carrier') or ''))}</td>
                  <td>运单号</td><td>{_esc(str(r.get('tracking') or ''))}</td></tr>
              <tr><td>计划发货</td><td>{_esc(str(r.get('plan_date') or ''))}</td>
                  <td>实际发货</td><td>{_esc(str(r.get('actual_date') or ''))}</td></tr>
              <tr><td>发票/送货单号</td><td>{_esc(str(r.get('doc_no') or ''))}</td>
                  <td>数量</td><td>{_esc(str(r.get('qty_total') or ''))}</td></tr>
            </table>
            <table cellspacing="0" cellpadding="4" width="100%" border="1"
                   style="border-collapse:collapse; font-size:12px; margin-top:8px;">
              <tr style="background:#eee;"><th>零件号</th><th>零件名称</th><th>数量</th>
                  <th>单位</th><th>订单号</th></tr>
              {item_rows}
            </table>
            <p style="font-size:12px; color:#555;">{sign}</p>
            <p style="font-size:12px; color:#555;">备注：{_esc(str(r.get('remark') or ''))}</p>
            <hr />
            """)
        html = ("<html><body style=\"font-family:'Microsoft YaHei',sans-serif;\">"
                + "".join(parts) + "</body></html>")
        try:
            from PySide6.QtGui import QTextDocument
            from PySide6.QtPrintSupport import QPrinter
            printer = QPrinter(QPrinter.PrinterMode.HighResolution)
            printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
            printer.setOutputFileName(path)
            doc = QTextDocument()
            doc.setHtml(html)
            doc.print_(printer)
        except Exception as exc:  # noqa: BLE001  打印/PDF 依赖系统组件，失败要给出原因
            Msg.error(self, "导出失败", f"无法生成 PDF：{exc}")
            return
        if Msg.ask(self, "导出成功",
                   f"已导出 {len(rows)} 票到：\n{path}\n\n是否打开？", yes="打开", no="稍后"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path))))

    def _export(self):
        default = export_dir() / f"发货台账_{date.today():%Y%m%d}.xlsx"
        path, _ = QFileDialog.getSaveFileName(self, "导出发货台账", str(default), "Excel (*.xlsx)")
        if not path:
            return
        try:
            q = self.search_edit.text().strip().lower()
            want = self.status_filter.currentText()
            filtered = q or want != "全部状态"
            out = self.store.export_xlsx(
                Path(path), match=self._match if filtered else None,
                scope_label="当前筛选" if filtered else "")
        except ExportError as exc:
            # 导出失败必须让使用者知道，且不能提示成功（目标位置也不会留半截文件）
            Msg.warn(self, "导出失败", str(exc))
            return
        except Exception as exc:                       # noqa: BLE001
            Msg.warn(self, "导出失败", write_reason(exc))
            return
        if Msg.ask(self, "导出成功", f"已导出到：\n{out}\n\n是否立即打开？",
                   yes="打开", no="稍后"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(out)))

    # ---------- 关窗收尾 ----------

    def dispose(self):
        """窗口关闭或重建前收尾：停掉不再需要的回调，清掉收货单生成的临时目录。

        本页没有就地编辑的输入（编辑都在发货对话框里，关闭时已由对话框自己确认），
        这里负责释放后台任务与临时文件；与其它页的 dispose 约定一致。
        """
        self._disposed = True
        thread = getattr(self, "_dn_thread", None)
        ctx = getattr(self, "_dn_ctx", None) or {}
        work = ctx.get("work")
        # 线程还在跑时不能删它正在写的目录：回调结束后会自己清理
        if work and (thread is None or not thread.isRunning()):
            shutil.rmtree(work, ignore_errors=True)
            self._dn_ctx = None
