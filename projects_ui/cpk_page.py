"""CPK / PPK 页：基础信息 + 特性规格表 + 生成进度 + 结果 + 历史报告。

生成在后台线程跑（每份报告要调用 LibreOffice 重算，耗时数秒到数十秒）；
归档、刷新界面在主线程完成。
"""

from __future__ import annotations

import math
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QDoubleValidator
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QHeaderView,
    QLabel, QLayout, QLineEdit, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea,
    QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from projects_core.errtext import explain
from projects_core import office
from projects_core.cpk.engine import TEMPLATE_NAMES, CpkEngine
from projects_core.cpk.service import JobResult, check_total, expand, run, validate
from projects_core.database import ProjectDatabase
from projects_core.reports import ReportArchiver
from projects_core.version import is_unchanged, stamp_of
from . import msg as Msg
from .theme import C
from .widgets import RowSnap, alive, hide_later, human_size, rows_height, style_table
from .worker import Worker

# (键, 列名, 宽度)
COLUMNS = [
    # 列宽合计（除第 0 列）742：再大一点，1100 宽窗口下右侧「小数位 / 实测数据 / 模板」
    # 就会被挤出可视区，只能靠横向滚动看
    # 表头写「特性 *」而不是「特殊特性 *」：1100 宽窗口下会被压掉第一个字
    ("char", "特性 *", 150),
    ("means", "测量方式", 72),
    ("diamond", "菱形", 82),       # 每行单独选：同一零件不同特性可能黑菱、白菱混用
    ("report", "报表", 86),        # 下拉要留箭头，72 时「CPK」被裁成「C」
    ("nominal", "正常值", 54), ("usl", "上限", 54), ("lsl", "下限", 54),
    ("n", "点数", 50), ("cavity", "腔号数", 54), ("copies", "份数", 50),
    ("decimals", "小数位", 62), ("tpl", "模板", 78),
    # 「实测数据」列要 96：填了数据后按钮文字变成「数据 (125)」，
    # 80 宽时按钮只有 64px，文字被裁成「数据 (1…」
    ("data", "实测数据", 96),
    # 一张申请单可能包含多个零件号、各自日期不同，逐行填写才能正确归档
    ("part_no", "零件号", 90), ("part_desc", "零件描述", 112),
    ("drawing", "图号", 134), ("rev", "图纸版本", 74), ("date", "日期", 88),
    ("unit", "单位", 56),
]
COL = {key: i for i, (key, _, _) in enumerate(COLUMNS)}      # 键 → 列号
EDIT_KEYS = ("char", "means", "diamond", "report", "nominal", "usl", "lsl", "n", "cavity",
             "copies", "decimals", "tpl", "part_no", "part_desc", "drawing", "rev",
             "date", "unit")
NUM_KEYS = ("nominal", "usl", "lsl", "n", "cavity", "copies", "decimals")
INT_KEYS = ("n", "cavity", "copies", "decimals")
SHORT_TPL = [t.replace("_template.xlsx", "") for t in TEMPLATE_NAMES]
RESULT_WIDTHS = {0: 380, 1: 56, 2: 80, 3: 84, 4: 100, 5: 330, 6: 148}
HISTORY_WIDTHS = {0: 372, 1: 196, 2: 66, 3: 74, 4: 128, 5: 128}
#: 一次生成超过这个份数先问一句，避免误填腔号数后静默跑上几千份
BATCH_CONFIRM = 50


def _open(path):
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def parse_values(text: str) -> tuple[list[float], str]:
    """把粘贴的文本解析成数值列表。返回 (数值, 错误文案)。"""
    tokens = [t for t in re.split(r"[\s,，;；、]+", (text or "")) if t]
    vals: list[float] = []
    bad: list[str] = []
    nonfinite: list[str] = []
    for t in tokens:
        try:
            value = float(t)
        except ValueError:
            bad.append(t)
            continue
        if math.isfinite(value):
            vals.append(value)
        else:
            nonfinite.append(t)
    if bad:
        return [], f"有 {len(bad)} 项无法识别为数字，如：{'、'.join(bad[:3])}。请只保留数值。"
    if nonfinite:
        return [], "实测数据包含 NaN 或 Inf，请只填写有限数值。"
    if not vals:
        return [], "尚未填写任何数值。"
    if len(vals) > 125:
        return [], f"共 {len(vals)} 个点，模板最多支持 125 个点。"
    return vals, ""


def _read_data_file(path: Path) -> str:
    """从文本或 Excel 里取出全部数值单元格，每行一个。"""
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        wb = load_workbook(path, data_only=True, read_only=True)
        try:
            out = []
            for ws in wb.worksheets:
                for row in ws.iter_rows(values_only=True):
                    for v in row:
                        if isinstance(v, (int, float)) and not isinstance(v, bool):
                            out.append(str(v))
            return "\n".join(out)
        finally:
            wb.close()
    return path.read_text(encoding="utf-8", errors="replace")


class DataDialog(QDialog):
    """录入实验室实测数据。实测数据不重抽，报告按实际数据如实判定。"""

    def __init__(self, parent=None, text: str = ""):
        super().__init__(parent)
        self.setWindowTitle("实测数据")
        self.setMinimumSize(520, 420)
        self.values: list[float] = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 18)
        lay.setSpacing(10)
        tip = QLabel("粘贴或输入实测数值，可用空格、逗号、分号或换行分隔。\n"
                     "实测数据不重抽，报告按实际数据如实判定；模板最多支持 125 个点。")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; border: none;")
        lay.addWidget(tip)
        self.edit = QPlainTextEdit()
        self.edit.setPlainText(text)
        self.edit.setPlaceholderText("如：\n10.02\n9.98\n10.01")
        lay.addWidget(self.edit, 1)
        self.note = QLabel("")
        self.note.setWordWrap(True)
        self.note.setStyleSheet(f"font-size: 12px; color: {C['danger']}; border: none;")
        lay.addWidget(self.note)
        row = QHBoxLayout()
        row.setSpacing(8)
        b_file = QPushButton("从文件读取…")
        b_file.clicked.connect(self._from_file)
        b_clear = QPushButton("清空")
        b_clear.clicked.connect(self._clear_values)
        b_cancel = QPushButton("取消")
        b_cancel.clicked.connect(self.reject)
        b_ok = QPushButton("确定")
        b_ok.setObjectName("accent")
        b_ok.clicked.connect(self._accept)
        for b in (b_file, b_clear):
            row.addWidget(b)
        row.addStretch()
        row.addWidget(b_cancel)
        row.addWidget(b_ok)
        lay.addLayout(row)

    def _clear_values(self):
        """清空粘贴的测量值：先确认并把数值条数说清楚，避免误点丢掉整批数据。"""
        text = self.edit.toPlainText()
        if not text.strip():
            return
        n = len([ln for ln in text.splitlines() if ln.strip()])
        if Msg.ask(self, "清空测量值",
                   f"确认清空已输入的 {n} 行测量值？清空后需要重新录入。",
                   yes="清空", no="取消", danger=True):
            self.edit.clear()
            self.note.setText("")

    def _accept(self):
        vals, err = parse_values(self.edit.toPlainText())
        if err:
            self.note.setText(err)
            return
        self.values = vals
        self.accept()

    def _from_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "读取实测数据", "",
                                              "数据文件 (*.txt *.csv *.xlsx *.xlsm)")
        if not path:
            return
        try:
            self.edit.setPlainText(_read_data_file(Path(path)))
            self.note.setText("")
        except Exception as e:
            self.note.setText(explain(e))


def _fmt_time(iso: str) -> str:
    """2026-12-03T00:21:05 → 2026-12-03 00:21"""
    return iso.replace("T", " ").split(".")[0][:16] if iso else ""


def _short_place(path: str) -> str:
    """归档位置简写，完整路径放悬停提示。

    _生成文件/CPK-PPK/CPK-示例特性 - P-1001.xlsx → CPK-PPK
      _生成文件/收货单/SHP-20261203-01_20261203_002546.pdf → 收货单

    规则：先去掉文件名；项目名（去掉目录名的编号前缀）+ 最细一级分类；
    末尾若是零件号子目录则跳过（文件名里已有零件号）。
    """
    if re.match(r"^[A-Za-z]:[\\/]", str(path)):   # 盘符开头的绝对路径：原样显示
        return str(path)
    text = str(path).replace("\\", "/").strip("/")
    parts = [p for p in text.split("/") if p]
    if len(parts) < 2:
        return text
    if len(parts) >= 2 and re.fullmatch(r".+\.[A-Za-z0-9]{2,5}", parts[-1]):
        parts.pop()                                         # 位置里带着文件名：先去掉
    if len(parts) < 2:
        return text
    if parts[0] == "_未归档":
        return "未归档 › " + parts[-1]
    if parts[0] == "_生成文件":       # 各模块自己的生成目录：只显示模块名，完整路径看悬停
        return parts[-1]
    project = re.sub(r"^P\d+-\d+_", "", parts[0])          # 项目目录名去掉编号前缀
    category = parts[-1]
    if len(parts) >= 3 and re.fullmatch(r"[\w.-]+", category) and " " not in category:
        category = parts[-2]                                # 末尾是零件号子目录时，分类取它上一级
    return f"{project} › {category}"


def _cell(text: str, color: str | None = None, bold: bool = False) -> QTableWidgetItem:
    it = QTableWidgetItem(text)
    it.setToolTip(text)            # 列宽不够时文字会省略，悬停可看全文
    if color:
        it.setForeground(QColor(color))
    if bold:
        f = it.font()
        f.setBold(True)
        it.setFont(f)
    return it


class CpkPage(QWidget):
    archived = Signal()                 # 有新报告归档进项目（通知项目库 / 时间线刷新）

    def __init__(self, db: ProjectDatabase, archiver: ReportArchiver, parent=None,
                 srm_store=None):
        super().__init__(parent)
        self.db, self.archiver = db, archiver
        self.srm_store = srm_store
        self._part_model = None
        self.soffice: str | None = None
        self._engine: CpkEngine | None = None
        self._thread = None
        self._cancel = threading.Event()
        self._results: list[JobResult] = []
        self._col0_manual = False        # 只有用户亲手拖过第 0 列才为真
        self._col0_programmatic = False  # 程序正在自动设置第 0 列宽度（不算手动）
        self._hist_all: list[dict] | None = None   # 历史报告磁盘缓存，筛选只过滤内存
        self._build()
        self._attach_part_completer()

    # ================= 界面 =================
    def _build(self):
        # 整页放进滚动区：窗口拖到最小时（960×600）内容要 940 高，不包一层的话
        # 下面的结果表和历史报告会被裁掉，而且滚不动。
        """搭页面骨架：基础信息、特性规格表、生成进度、生成结果、历史报告。"""
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        outer.addWidget(scroll)
        body = QWidget()
        scroll.setWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        # 关键：让内容区的最小尺寸 = 布局算出来的最小尺寸（各控件最小宽高之和）。
        # 不设这条，滚动区会把内容硬压进视口：表格只剩一行高、输入框挤成碎片，而且不出滚动条。
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)

        # 基础信息卡片已取消：零件号 / 描述 / 图号 / 版本 / 日期 / 单位都按行填在特性表里，
        # 一张申请单常含多个零件，顶部只放一组默认值反而容易把某一行的信息套到所有报告上。
        self.edits: dict[str, QLineEdit] = {}     # 兼容旧引用（导入/生成逻辑不再依赖它）

        # ---------- 特性规格 ----------
        spec = QFrame()
        spec.setObjectName("card")
        # 高度按内容走：默认的 Preferred 会让它在纵向布局里被拉高，
        # 空表时卡片下方空出一大块
        spec.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        sl = QVBoxLayout(spec)
        sl.setContentsMargins(16, 10, 16, 10)
        sl.setSpacing(8)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self._title("特性规格"))
        self.count_label = QLabel("0 行")
        self.count_label.setStyleSheet(f"font-size: 12px; color: {C['text_faint']}; border: none;")
        head.addWidget(self.count_label)
        self.hint_edit = QLabel("双击单元格编辑")
        self.hint_edit.setStyleSheet(f"font-size: 12px; color: {C['text_faint']}; border: none;")
        self.hint_edit.setToolTip("双击单元格编辑；零件号可直接输入，也可从已有零件中选择")
        head.addWidget(self.hint_edit)
        # 窄窗口下右侧几列放不进视口，靠这句告诉用户它们还在、可以横向滚动
        self.hint_more = QLabel("")
        self.hint_more.setStyleSheet(f"font-size: 12px; color: {C['accent']}; border: none;")
        # 这句提示本身不能把工具栏撑宽：列名多时文字很长，会反过来把整页顶出横向滚动条
        # （1280 宽窗口下曾经因此多出 83px）。限定最大宽度，放不下用省略号，完整文字放悬停提示。
        self.hint_more.setFixedWidth(176)
        self.hint_more.setVisible(False)
        head.addWidget(self.hint_more)
        head.addStretch()
        for text, slot in (("＋ 添加特性", lambda: self._add_row()),
                           ("删除所选行", self._remove_rows), ("导出空白申请单", self._export_form),
                           ("导出当前表格", self._export_current), ("导入申请单", self._import_form)):
            btn = QPushButton(text)
            if text.startswith("删除"):
                btn.setObjectName("dangerText")
            btn.clicked.connect(slot)
            head.addWidget(btn)
        sl.addLayout(head)

        self.table = QTableWidget(0, len(COLUMNS))
        # +16 留给横向滚动条：18 列放不进视口，不给滚动条留位置它会被行高吃掉
        self.table.setMinimumHeight(rows_height(self.table, 1) + 16)
        self.table.setHorizontalHeaderLabels([c[1] for c in COLUMNS])
        hdr = self.table.horizontalHeader()
        for i, (_, _, w) in enumerate(COLUMNS[1:], start=1):
            self.table.setColumnWidth(i, w)
        # 第 0 列不用 Stretch：1100 宽窗口下 11 个固定列占掉 788px，只剩 56px 给特性名，
        # 连「第一次脱拔力」都显示不全。改成手动分配（_fit_col0），保底 140px
        # 每一列都能拖动表头分隔线调整宽度（含第 0 列）
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        hdr.setMinimumSectionSize(48)
        hdr.setSectionsMovable(False)
        self.table.installEventFilter(self)
        self.table.horizontalHeaderItem(0).setToolTip("特殊特性（SC）：需重点控制的尺寸 / 性能特性，必填")
        hdr.setHighlightSections(False)
        self._restore_col_widths()
        self.table.horizontalScrollBar().valueChanged.connect(self._update_more_hint)
        self.table.horizontalHeader().sectionResized.connect(self._on_section_resized)
        self.table.setObjectName("editTable")   # 整格都是编辑控件，见 theme 的 item padding 说明
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        sl.addWidget(self.table, 0)
        layout.addWidget(spec, 0)

        # ---------- 操作 + 进度 ----------
        act = QHBoxLayout()
        act.setSpacing(10)
        self.btn_go = QPushButton("生成报告")
        self.btn_go.setObjectName("accent")
        self.btn_go.setMinimumWidth(120)
        self.btn_go.clicked.connect(self._generate)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setEnabled(False)
        # 不能直接连 Event.set：clicked 会传 checked 布尔参数，set() 不接受参数，
        # 点击只会抛 TypeError、取消事件永远置不上。走绑定方法吞掉该参数。
        self.btn_cancel.clicked.connect(self._request_cancel)
        self.office_label = QLabel("")
        self.office_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.progress = QProgressBar()
        self.progress.setFixedWidth(200)
        self.progress.setFixedHeight(8)
        self.progress.setTextVisible(False)
        self.progress.setVisible(False)
        self.progress_label = QLabel("")
        for w in (self.btn_go, self.btn_cancel, self.office_label):
            act.addWidget(w, 1 if w is self.office_label else 0)
        act.addWidget(self.progress)
        act.addWidget(self.progress_label)
        layout.addLayout(act)

        # ---------- 结果 + 历史 ----------
        # 不用 QSplitter：分隔条分到的高度不可能是行高整数倍，最后一行永远露半截。
        # 改成两张卡片各自按「表头 + 整行 × n」定高，整页滚动（页面本来就在滚动区里）。
        self.res_host = QWidget()
        self.res_host.setObjectName("plain")
        host = QVBoxLayout(self.res_host)
        host.setContentsMargins(0, 0, 0, 0)
        host.setSpacing(12)
        (self.result, self.res_title, self.res_summary, self.btn_open_dir,
         self._toggle_res_empty) = self._result_card(
            self.res_host, "生成结果", "打开归档目录", self._open_report_dir)
        self.btn_open_dir.setEnabled(False)
        (self.history, self.his_title, self.his_summary, self.btn_his_refresh,
         self._toggle_his_empty) = self._result_card(
            self.res_host, "历史报告", "刷新", self._refresh_history)
        host.addWidget(self.result.parentWidget())
        host.addWidget(self.history.parentWidget())
        self.res_host.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        layout.addWidget(self.res_host, 0)
        layout.addStretch(1)          # 多余高度留在页面底部，不要撑在区块之间

        # 特性表高度对齐到整行（窗口大小、行数变化后都会重新对齐），多出的高度给页面底部。
        self.snap = RowSnap(self)
        # 特性表不用 RowSnap：它按固定 n 行吸附，与实际行数（1~3 行）不一致时
        # 会多留半行，第 4 行下拉框被切。改由 _fit_table_height 按实际行数算。

        self._add_row()
        self._load_history()          # 打开页面先列已有报告，顺便让结果区按实际行数收高
        self._fit_result_split()

    def _fit_result_split(self) -> None:
        """两张结果卡片按「表头 + 整行 × 行数」定高，避免最后一行只露半截。

        表格行高 32、表头 36，卡片另有 50 的固定开销（内边距 + 标题行 + 间距 + 边框）。
        """
        # 卡片固定开销实测 64：上下内边距 20 + 标题行 22 + 间距 8 + 隐藏的空态占位 12 + 边框 2
        CHROME = 64
        hdr = self.history.horizontalHeader().height() or 36
        row = self.history.verticalHeader().defaultSectionSize() or 32
        for table in (self.result, self.history):
            card = table.parentWidget()
            if card is None:
                continue
            n = table.rowCount()
            # 表格比视口宽时会出横向滚动条（11px 左右）：不把它算进来，最后一行
            # 会被卡片下边框切掉半截——1100 宽的窗口下「生成结果」最明显。
            bar = table.horizontalScrollBar().sizeHint().height() or 11
            # 空态只需放下「标题 + 一句说明」：标题 20 + 提示 64 + 内边距 20 + 间距 8
            card.setFixedHeight(CHROME + hdr + row * n + bar if n else 118)

    def _result_card(self, parent, title: str, button: str, on_button):
        """带标题行的结果卡片。返回 (表格, 标题, 摘要, 按钮)"""
        card = QFrame()
        card.setObjectName("card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 10, 16, 10)
        lay.setSpacing(8)
        head = QHBoxLayout()
        head.setSpacing(10)
        lab = self._title(title)
        head.addWidget(lab)
        summary = QLabel("")
        summary.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; border: none;")
        head.addWidget(summary)
        head.addStretch()
        if title == "生成结果":
            self.btn_sort = QPushButton("不合格优先")
            self.btn_sort.setToolTip("把不合格 / 已生成* 的排到最前面，方便逐条处理")
            self.btn_sort.clicked.connect(self._sort_results)
            head.addWidget(self.btn_sort)
        if title == "历史报告":
            self.his_filter = QLineEdit()
            self.his_filter.setObjectName("field")
            self.his_filter.setPlaceholderText("按文件名或零件号筛选")
            self.his_filter.setClearButtonEnabled(True)
            self.his_filter.setFixedWidth(200)
            # 每敲一个字符都读盘并重建全部按钮会明显卡顿：停 300ms 再筛一次，
            # 且只过滤内存里的列表（见 _load_history）
            self._hist_timer = QTimer(self)
            self._hist_timer.setSingleShot(True)
            self._hist_timer.setInterval(300)
            self._hist_timer.timeout.connect(self._load_history)
            self.his_filter.textChanged.connect(lambda *_: self._hist_timer.start())
            head.addWidget(self.his_filter)
        btn = QPushButton(button)
        btn.clicked.connect(on_button)
        head.addWidget(btn)
        lay.addLayout(head)
        widths, headers = ((RESULT_WIDTHS, ["文件名", "报表", "Pp / Cp", "Ppk / Cpk", "判定", "归档到", "操作"])
                           if title == "生成结果" else
                           (HISTORY_WIDTHS, ["文件名", "所属项目 / 零件", "大小", "Cpk / Ppk", "生成时间", "操作"]))
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        style_table(table, widths)
        # 文件名吸收剩余宽度：固定宽度时它会挤占后面的列，窄窗口下「生成时间」「操作」被挤出可视区
        hh = table.horizontalHeader()
        hh.setMinimumSectionSize(120)
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setMinimumHeight(rows_height(table, 4) + 16)  # +16 给横向滚动条（窄窗口下操作列会被挤出视口）
        lay.addWidget(table, 1)

        # 空状态：表格没有行时给一句说明，否则只剩一片空白看不出该做什么
        empty = QLabel("尚未生成报告。填写特性规格后点上方「生成报告」。" if title == "生成结果"
                       else "暂无历史报告。")
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty.setStyleSheet(f"font-size: 13px; color: {C['text_sub']}; border: none;"
                            f"padding: 24px 0;")
        empty.setMinimumHeight(68)   # 64 时 13px 文字 + 24px 上下留白会被压 2px
        lay.addWidget(empty)
        table.setVisible(False)

        def toggle_empty():
            has = table.rowCount() > 0
            table.setVisible(has)
            empty.setVisible(not has)

        toggle_empty._name = title
        card.setParent(parent)      # 由调用方 addWidget 挂进布局
        return table, lab, summary, btn, toggle_empty

    def _title(self, text: str) -> QLabel:
        lab = QLabel(text)
        lab.setStyleSheet("font-size: 14px; font-weight: 600; border: none;")
        return lab

    def _label(self, text: str) -> QLabel:
        lab = QLabel(text)
        lab.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; border: none;")
        return lab

    # ================= 特性表 =================
    DEFAULTS = {"means": "CMM", "n": "125", "cavity": "1", "copies": "1", "unit": "mm"}

    def _add_row(self, d: dict | None = None):
        """特性表加一行空行，各列挂上对应的编辑器（下拉框 / 数字框）。"""
        d = d or {}
        r = self.table.rowCount()
        self.table.insertRow(r)
        self.table.setRowHeight(r, 34)
        # +16 留给横向滚动条：18 列放不进视口，不给滚动条留位置它会被行高吃掉
        self.table.setMinimumHeight(rows_height(self.table, 1) + 16)
        self.snap.poke()
        for key, _title, _w in COLUMNS:
            col = COL[key]
            if key == "diamond":
                w = QComboBox()
                w.addItem("黑菱", "black")
                w.addItem("白菱", "white")
                w.setToolTip("黑菱：CPK > 1.67、PPK > 2\n白菱：CPK > 1、PPK > 1.33")
                w.setCurrentIndex(max(0, w.findData(d.get("diamond") or "black")))
            elif key == "report":
                w = QComboBox()
                w.addItems(["CPK", "PPK"])
                w.setCurrentText(str(d.get("report") or "CPK").upper())
            elif key == "tpl":
                w = QComboBox()
                w.addItem("自动", "")
                for name in SHORT_TPL:
                    w.addItem(name, name + "_template.xlsx")
                w.setCurrentIndex(max(0, w.findData(d.get("tpl") or "")))
                w.setToolTip("留空则按规格自动选择模板；填写时必须与本行的规格类型、报表类型、点数匹配，"
                             "不匹配会在生成时提示错误")
            elif key == "data":
                w = QPushButton("录入")
                w.setObjectName("tiny")
                w.setToolTip("录入实验室实测数据：不重抽，报告按实际数据如实判定")
                vals = [float(x) for x in (d.get("data") or [])]
                w.setProperty("values", vals)
                w.setProperty("raw", "\n".join(str(v) for v in vals))
                self._refresh_data_btn(w)
                w.clicked.connect(lambda _c=False, b=w: self._edit_data(b))
            else:
                raw_val = d[key] if d.get(key) not in (None, "") else self.DEFAULTS.get(key, "")
                if key == "decimals" and raw_val not in (None, ""):
                    try:                  # 2.0 这种浮点按整数显示，避免误以为要填小数
                        raw_val = str(int(round(float(raw_val))))
                    except (TypeError, ValueError):
                        pass
                w = QLineEdit(str(raw_val))
                w.setFrame(False)
                w.setStyleSheet("font-size: 13px; background: transparent; border: none; padding: 0 8px;")
                left = key in ("char", "means", "part_no", "part_desc", "drawing",
                               "rev", "date", "unit")
                w.setAlignment((Qt.AlignmentFlag.AlignLeft if left else Qt.AlignmentFlag.AlignRight)
                               | Qt.AlignmentFlag.AlignVCenter)
                if key in NUM_KEYS:
                    if key in INT_KEYS:
                        w.setValidator(QDoubleValidator(0, 999, 0, w))
                    else:
                        # 正常值/上限/下限可以为负（如 -0.05 ~ 0.05），下限不能写死 0，
                        # 否则负号根本输不进去；下限<上限由 service.validate 校验。
                        w.setValidator(QDoubleValidator(-1e9, 1e9, 6, w))
                if key == "char":
                    w.setPlaceholderText("如：第一次脱拔力")
                elif key == "decimals":
                    w.setPlaceholderText("自动")
                elif key == "part_no":
                    w.setPlaceholderText("如 P-1001")
                    w.setToolTip("该行报告的零件号")
                elif key == "part_desc":
                    w.setPlaceholderText("如 LINK ASSY LHD")
                    w.setToolTip("打印在报告「零件名称 / Part Name」栏（双边为 Data!D5，单边为 L6）")
                elif key == "drawing":
                    w.setPlaceholderText("如 DRW_WCA7376_001")
                    w.setToolTip("打印在报告「图号 / Drawing」栏；仅单边模板使用")
                elif key == "rev":
                    w.setPlaceholderText("如 A.01")
                    w.setToolTip("打印在报告「更改状态 / Rev.」栏；仅单边模板使用")
                elif key == "unit":
                    w.setPlaceholderText("mm")
                    w.setToolTip("默认 mm；单边模板打印在「单位 / Unit」栏（L9），双边模板不使用")
                elif key == "date":
                    w.setPlaceholderText("如 2026.11.19")
                    w.setToolTip("该行报告的日期；留空取当天")
            w.setProperty("row_idx", r)
            w.setProperty("col_idx", col)
            w.installEventFilter(self)
            self.table.setCellWidget(r, col, w)
        self._attach_one_part(r)
        self._recount()

    @staticmethod
    def _refresh_data_btn(btn: QPushButton):
        n = len(btn.property("values") or [])
        btn.setText(f"数据 ({n})" if n else "录入")

    def _edit_data(self, btn: QPushButton):
        dlg = DataDialog(self, btn.property("raw") or "")
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        btn.setProperty("values", list(dlg.values))
        btn.setProperty("raw", "\n".join(str(v) for v in dlg.values))
        self._refresh_data_btn(btn)

    def _recount(self):
        self.count_label.setText(f"{self.table.rowCount()} 行")
        self._fit_table_height()

    def _fit_table_height(self):
        """表格高度按「实际行数（最多 6 行）」算，1 行时不留两大块空白。

        +16 给横向滚动条；行高是 34（不是默认 32），必须按实际行高算，
        否则最后一行只露出半截、下拉框被切。
        超过 6 行时表格高度封顶，多出的行在表格内部纵向滚动——之前封在 3 行，
        填十几条特性的申请单只能看到 3 行，找一行要反复滚，很难核对。
        """
        n = max(1, min(6, self.table.rowCount()))
        # 表头高度不能只看当前值：首次构建时控件还没抛光，height() 为 0，
        # 退化成 36 而深色主题实际是 38+，最后一行就被切掉几像素。
        hdr = max(self.table.horizontalHeader().height() or 0,
                  self.table.horizontalHeader().sizeHint().height() or 0, 36)
        # 用实际行高（_add_row 里设的 34），defaultSectionSize 是 36，按它算会多出半行
        row = (self.table.rowHeight(0) if self.table.rowCount() else 0) or 34
        # 横向滚动条在不同系统/主题下是 11～17px，必须取实际值，不能写死
        bar = max(self.table.horizontalScrollBar().sizeHint().height() or 0, 11)
        need = hdr + row * n + bar + 2
        # 行数不超过上限时不需要纵向滚动：关掉它，视口高度就完全等于表格高度，
        # 任何主题下都不会再出现「行被横向滚动条压住半截」。
        self.table.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded if self.table.rowCount() > 6
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # 用 Fixed 而不是 Minimum：QTableWidget 默认 Expanding，在纵向布局里会被拉高
        self.table.setFixedHeight(max(need, rows_height(self.table, 1) + 16))

    def _remove_rows(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True)
        if not rows:
            # 按钮写的是「所选行」，没选就不能猜用户想删哪行（曾误删最后一行）
            Msg.info(self, "删除特性", "请先在表格中选择要删除的行。")
            return
        if not Msg.ask(self, "删除特性",
                       f"确认删除选中的 {len(rows)} 行特性？",
                       yes="删除", no="取消", danger=True):
            return
        for r in rows:
            self.table.removeRow(r)
        self._recount()

    def _collect(self) -> tuple[dict, list[str]]:
        """读取界面 → 提交内容。返回 (提交内容, 因未填规格而跳过的特性名)。"""
        items: list[dict] = []
        skipped: list[str] = []
        for r in range(self.table.rowCount()):
            item = {}
            for key in EDIT_KEYS:
                w = self.table.cellWidget(r, COL[key])
                v = w.currentData() if key in ("tpl", "diamond") else (
                    w.currentText().strip() if isinstance(w, QComboBox) else w.text().strip())
                if v:
                    item[key] = v
                if key == "char":
                    rule = w.property("spec_text_rule")
                    if rule:
                        item["spec_text_rule"] = rule
            db = self.table.cellWidget(r, COL["data"])
            if db is not None:
                vals = db.property("values") or []
                if vals:
                    item["data"] = list(vals)
            # 只填了名称、没填上下限也没贴实测数据的行视为「未启用」，生成时跳过
            # （载入预置后通常只出其中几行，不必先删掉其余行）
            if item.get("usl") or item.get("lsl"):
                items.append(item)
            elif item.get("char"):
                skipped.append(item["char"])
        # 顶部不再有默认值：base 取第一行，仅作为「行内没填」时的兜底
        first = items[0] if items else {}
        payload = {"base": {k: first.get(k, "") for k in
                            ("date", "part_no", "part_desc", "drawing", "rev", "diamond")},
                   "cavity": 1, "items": items}
        return payload, skipped

    # ================= 状态 =================
    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "snap"):
            self.snap.poke()
        # 窄窗口下先收起操作提示，把宽度留给按钮；按钮不能被挤出可视区
        self.hint_edit.setVisible(self.width() >= 1150)
        self._fit_col0()

    def showEvent(self, event):
        super().showEvent(event)
        # 页面从隐藏变可见不一定触发 resizeEvent，而 _fit_col0 会在「还没显示、
        # 宽度只有几十像素」时把所有低频列隐藏掉，之后再也恢复不了。
        # 延迟到事件循环下一轮再算，此时尺寸已经确定。
        QTimer.singleShot(0, self._fit_col0)
        # 首次显示时视口宽度才定下来，此时才知道哪些列在右边外面
        QTimer.singleShot(0, self._update_more_hint)
        # 首次显示时表头/滚动条才按当前主题抛光完，此刻再按真实高度收一次表格，
        # 否则深色主题下表头比估算的高，最后一行会被横向滚动条压住。
        QTimer.singleShot(0, self._fit_table_height)

    def eventFilter(self, obj, event):
        if obj is getattr(self, "table", None) and event.type() == QEvent.Type.Resize:
            self._fit_col0()
        # 从 Excel 整块粘贴：多行多列一次性填进表格，不必一格一格敲
        if event.type() == QEvent.Type.KeyPress and isinstance(obj, QLineEdit):
            if event.key() == Qt.Key.Key_V and (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
                if self._paste_block(obj):
                    return True
        return super().eventFilter(obj, event)

    def _paste_block(self, editor) -> bool:
        """把剪贴板里的多行多列文本填进表格，从 editor 所在格开始。

        只有内容含制表符或换行才接管（那是从 Excel 复制来的），
        单个值仍走 QLineEdit 自己的粘贴，免得影响正常输入。
        """
        from PySide6.QtWidgets import QApplication
        text = QApplication.clipboard().text()
        if not text or ("\t" not in text and "\n" not in text):
            return False
        # 必须按控件当前所在位置取行列：创建时记下的 row_idx 在删行 / 插行后已经过期，
        # 用它会把数据写到别的行上
        r0, c0 = self._cell_pos(editor)
        if r0 is None or c0 is None:
            return False
        rows = [ln for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
        while rows and not rows[-1].strip():
            rows.pop()
        if not rows:
            return False
        cells = [ln.split("\t") for ln in rows]
        n_rows, n_cols = len(cells), max(len(x) for x in cells)
        # 行不够就补，最多补到 500 行
        need = r0 + n_rows
        while self.table.rowCount() < need and self.table.rowCount() < 500:
            self._add_row()
        filled = skipped = 0
        for i in range(n_rows):
            for j in range(n_cols):
                if i >= len(cells) or j >= len(cells[i]):
                    continue
                val = cells[i][j].strip()
                if not val:
                    continue
                r, c = r0 + i, c0 + j
                if r >= self.table.rowCount() or c >= self.table.columnCount():
                    continue
                w = self.table.cellWidget(r, c)
                if w is None:
                    skipped += 1
                    continue
                if isinstance(w, QComboBox):
                    idx = w.findData(val) if w.findData(val) >= 0 else w.findText(val)
                    if idx >= 0:
                        w.setCurrentIndex(idx)
                        filled += 1
                    else:
                        skipped += 1
                elif isinstance(w, QLineEdit):
                    w.setText(val)
                    filled += 1
                else:
                    skipped += 1
        self._recount()
        if skipped:
            Msg.info(self, "已粘贴", f"填入 {filled} 个单元格，{skipped} 个无法识别已跳过。\n\n"
                                    f"（下拉列只接受预设值，如菱形只能填 black / white）")
        return True

    def _cell_pos(self, widget) -> tuple[int | None, int | None]:
        """控件在表格里的当前行列。"""
        for r in range(self.table.rowCount()):
            for c in range(self.table.columnCount()):
                if self.table.cellWidget(r, c) is widget:
                    return r, c
        return None, None

    def _fit_col0(self):
        """第 0 列（特性）吃剩余宽度，不少于 140px。

        窄窗口下不再隐藏「模板 / 日期 / 零件号 / 小数位」等列——隐藏后用户
        以为控件丢了（找不到零件号和日期在哪填）。改为保持全部列可见，
        放不下就出横向滚动条，并在标题旁提示右侧还有列。
        """
        tb = getattr(self, "table", None)
        if tb is None or tb.columnCount() == 0:
            return
        for k in ("tpl", "date", "part_no", "decimals", "cavity", "copies"):
            if tb.isColumnHidden(COL[k]):
                tb.setColumnHidden(COL[k], False)
        others = sum(tb.columnWidth(i) for i in range(1, tb.columnCount()))
        avail = min(tb.viewport().width(), tb.width() - 2)
        vsb = tb.verticalScrollBar()
        if vsb is not None and vsb.isVisible():
            avail -= vsb.width()
        if avail <= 0:
            return
        if getattr(self, "_col0_manual", False):
            return                      # 用户拖过第 0 列，尊重他的宽度
        want = max(140, avail - others - 4)
        if abs(tb.columnWidth(0) - want) > 2:
            # 程序自动调整不算「用户手动宽度」：不加这个标记，
            # setColumnWidth 会触发 sectionResized(0)，把 _col0_manual 置真并写进配置，
            # 之后窗口怎么缩放第 0 列都不再自适应
            self._col0_programmatic = True
            try:
                tb.setColumnWidth(0, want)
            finally:
                self._col0_programmatic = False
        self._update_more_hint()

    def dispose(self):
        """窗口销毁前清掉本次运行用的临时工作目录。"""
        work = getattr(self, "_work", None)
        if work:
            shutil.rmtree(work, ignore_errors=True)
            self._work = None

    # ---------- 列宽持久化 ----------
    COLS_KEY = "cpk/col_widths"
    COL0_KEY = "cpk/col0_manual"

    def _restore_col_widths(self) -> None:
        """恢复上次拖动后的列宽；没存过就用默认值。"""
        from PySide6.QtCore import QSettings
        st = QSettings("PMWorkbench", "ProjectsModule")
        raw = st.value(self.COLS_KEY, "")
        if not raw:
            return
        parts = str(raw).split(",")
        if len(parts) != self.table.columnCount():
            return
        try:
            widths = [int(x) for x in parts]
        except ValueError:
            return
        if any(w < 24 for w in widths):
            return
        for i, w in enumerate(widths):
            self.table.setColumnWidth(i, w)
        # 只有「用户确实拖过第 0 列」才停止自适应；拖动过其它列时第 0 列仍要跟着窗口缩放
        self._col0_manual = bool(st.value(self.COL0_KEY, False, type=bool))

    def _save_col_widths(self) -> None:
        from PySide6.QtCore import QSettings
        widths = [self.table.columnWidth(i) for i in range(self.table.columnCount())]
        st = QSettings("PMWorkbench", "ProjectsModule")
        st.setValue(self.COLS_KEY, ",".join(str(w) for w in widths))
        st.setValue(self.COL0_KEY, bool(getattr(self, "_col0_manual", False)))

    def _on_section_resized(self, index: int, _old: int, _new: int):
        """用户手动拖过列宽后，不再让 _fit_col0 覆盖第 0 列的宽度。"""
        programmatic = getattr(self, "_col0_programmatic", False)
        if index == 0 and not programmatic:
            self._col0_manual = True
        self._update_more_hint()
        if index == 0 and programmatic:
            return                      # 程序自动调整：不写配置
        # 拖动结束才存（拖动过程中 sectionResized 会连续触发）
        if getattr(self, "_col_save_timer", None) is None:
            from PySide6.QtCore import QTimer
            self._col_save_timer = QTimer(self)
            self._col_save_timer.setSingleShot(True)
            self._col_save_timer.timeout.connect(self._save_col_widths)
        self._col_save_timer.start(600)

    def _update_more_hint(self):
        """列出当前视口外、还在右边的列名，提示可以横向滚动过去。

        只提示「还有列」没用——用户不知道是哪几列，也不知道是不是真的没有。
        """
        tb = getattr(self, "table", None)
        hint = getattr(self, "hint_more", None)
        if tb is None or hint is None:
            return
        left = tb.horizontalScrollBar().value()
        right = left + tb.viewport().width()
        x = 0
        hidden = []
        for i in range(tb.columnCount()):
            w = tb.columnWidth(i)
            if tb.isColumnHidden(i):
                x += w
                continue
            if x + w > right + 2:                    # 右边界超出视口右侧（完全在左边滚出的不算）
                name = tb.horizontalHeaderItem(i).text().replace(" *", "")
                hidden.append(name)
            x += w
        if hidden:
            full = "右侧未显示：" + "、".join(hidden) + "（向右滚动查看）"
            hint.setText(f"右侧还有 {len(hidden)} 列，向右滚动查看")
            hint.setToolTip(full)
            hint.setVisible(True)
        else:
            hint.setVisible(False)

    def set_soffice(self, exe: str | None, pending=False):
        if not alive(self):
            return
        """外壳查到 LibreOffice 后下发；设置页保存后会重新下发。pending=True 表示还在后台查找。"""
        self.soffice = exe
        faint = f"font-size: 12px; color: {C['text_faint']}; border: none;"
        # 默认走内置算法，LibreOffice 只在开启「重算校验」时才用。
        # 这里必须按开关显示，否则装了 LibreOffice 的机器会一直提示「重算引擎：LibreOffice」，
        # 让人误以为每份报告都要等它跑一两分钟。
        if pending:
            self.office_label.setText("正在查找重算引擎…")
            self.office_label.setStyleSheet(faint)
        elif self._verify_office():
            if exe:
                self.office_label.setText(f"重算引擎：LibreOffice {office.version(exe)}")
                self.office_label.setToolTip(str(exe))
                self.office_label.setStyleSheet(faint)
            else:
                self.office_label.setText("重算引擎：内置算法（未检测到 LibreOffice）")
                self.office_label.setToolTip("可在「设置」中指定 LibreOffice 路径")
                self.office_label.setStyleSheet(
                    f"font-size: 12px; color: {C['warn']}; border: none;")
        else:
            self.office_label.setText("生成引擎：内置算法")
            self.office_label.setToolTip(
                "纯 Python 计算，单份约 0.1 秒，无需 LibreOffice。\n"
                "如需用 LibreOffice 重算校验，可在「设置」中开启。")
            self.office_label.setStyleSheet(faint)
        if self._engine:
            self._engine.soffice = exe

    version = None          # 由外壳挂上（DataVersion）；单独构造时为 None，表示每次都刷新
    _stamp = None

    def refresh(self, force: bool = False):
        """数据没变就不重读历史列表（它要读磁盘、逐行建按钮，是本页变慢的原因）。

        归档目录的变化不在数据库版本号里，所以把目录的文件数和最新修改时间也算进指纹。
        """
        if not force and is_unchanged(self.version, self._stamp, self._gen_stamp()):
            return
        self._stamp = stamp_of(self.version, self._gen_stamp())
        self._load_history(force=True)

    def _gen_stamp(self) -> str:
        d = Path(self.archiver.root) / "_生成文件" / "CPK-PPK"
        if not d.is_dir():
            return "0"
        files = [f for f in d.iterdir() if f.is_file()]
        return f"{len(files)}:{max((f.stat().st_mtime for f in files), default=0):.0f}"

    def _attach_part_completer(self):
        """零件号：从项目库 + Valeo 门户的零件清单里补全（逐行挂）。"""
        from .part_pick import collect_parts, part_labels
        from PySide6.QtCore import QStringListModel
        self._part_pool = collect_parts(self.db, self.srm_store)
        self._part_model = QStringListModel(part_labels(self._part_pool), self)
        for r in range(self.table.rowCount()):
            self._attach_one_part(r)

    def _attach_one_part(self, r: int):
        """给第 r 行的零件号单元格挂补全（顶部默认框已取消，改为逐行）。"""
        from PySide6.QtWidgets import QCompleter
        model = getattr(self, "_part_model", None)
        if model is None:
            return
        edit = self.table.cellWidget(r, COL["part_no"])
        if edit is None or edit.completer() is not None:
            return
        comp = QCompleter(model, self)
        comp.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        comp.setFilterMode(Qt.MatchFlag.MatchContains)
        comp.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        comp.activated.connect(lambda t, w=edit: w.setText(t.split("  ")[0]))
        edit.setCompleter(comp)

    def _engine_ready(self) -> CpkEngine:
        # 设置里的「允许升位 / LibreOffice 校验」改过就重建，否则一直用旧配置
        if self._engine is not None and (self._engine.allow_upgrade != self._allow_upgrade()
                                         or self._engine.verify != self._verify_office()):
            self._engine = None
        if self._engine is None:
            self.archiver.ensure_templates()
            self._engine = CpkEngine(self.archiver.cpk_tpl_dir, self.soffice,
                                     verify=self._verify_office(),
                                     allow_upgrade=self._allow_upgrade())
            self._work = Path(tempfile.mkdtemp(prefix="pmwb_cpk_"))
        return self._engine

    def _allow_upgrade(self) -> bool:
        """小数位不足时是否允许自动升位（设置项，默认允许）。"""
        from projects_core.settings import AppSettings
        try:
            return bool(AppSettings(self.archiver.root).get("cpk_allow_upgrade", True))
        except Exception:
            return True

    def _verify_office(self) -> bool:
        """是否用 LibreOffice 重算校验（设置项，默认关闭）。"""
        from projects_core.settings import AppSettings
        try:
            return bool(AppSettings(self.archiver.root).get("cpk_verify_office", False))
        except Exception:
            return False

    def reload_engine_settings(self):
        """设置保存后调用：让下一次生成使用新的校验开关。"""
        if self._engine is not None:
            self._engine.verify = self._verify_office()

    # ================= 申请单 / 预置 =================
    def _export_form(self):
        from projects_core.cpk import form
        path, _ = QFileDialog.getSaveFileName(self, "导出空白申请单", "CPK_PPK报告申请单.xlsx",
                                              "Excel (*.xlsx)")
        if not path:
            return
        try:
            form.build_template(Path(path))
        except (PermissionError, OSError) as e:
            Msg.warn(self, "导出失败", f"无法写入：{e}")
            return
        if Msg.ask(self, "导出成功", f"已导出到：\n{path}\n\n是否立即打开？",
                   yes="打开", no="稍后"):
            _open(path)

    def _export_current(self):
        """把表格里已填的内容导出成申请单，方便存档或发给别人改完再导回来。"""
        from projects_core.cpk import form
        payload, _skipped = self._collect()
        items = payload["items"]
        if not items:
            Msg.info(self, "导出当前表格", "表格里还没有填完整规格的行（至少要有上限或下限）。")
            return
        default = f"CPK_PPK申请单_{time.strftime('%Y%m%d')}.xlsx"
        path, _ = QFileDialog.getSaveFileName(self, "导出当前表格", default, "Excel (*.xlsx)")
        if not path:
            return
        try:
            form.build_template(Path(path), items)
        except (PermissionError, OSError) as e:
            Msg.warn(self, "导出失败", f"无法写入：{e}")
            return
        if Msg.ask(self, "导出成功", f"已导出 {len(items)} 行到：\n{path}\n\n是否立即打开？",
                   yes="打开", no="稍后"):
            _open(path)

    def _import_form(self):
        """读入供应商回填的申请单，逐行校验并填入特性表。"""
        from projects_core.cpk import form
        path, _ = QFileDialog.getOpenFileName(self, "导入申请单", "", "Excel 申请单 (*.xlsx *.xlsm)")
        if not path:
            return
        try:
            parsed = form.parse_workbook(Path(path))
        except Exception as e:
            msg = "文件格式无效：仅支持 .xlsx / .xlsm，不支持 .xls" \
                if "zip" in str(e).lower() else str(e)
            Msg.warn(self, "导入失败", msg)
            return
        items = parsed["items"]
        err = validate(items)
        if err:
            Msg.warn(self, "导入失败", err)
            return
        filled = self._filled_rows()
        if filled and not Msg.ask(self, "导入申请单",
                                  f"导入会替换表格里现有的 {filled} 行特性，是否继续？\n\n"
                                  "如需保留当前内容，请先取消，再用「导出当前表格」保存。",
                                  yes="替换并导入", no="取消"):
            return
        self.table.setRowCount(0)
        for it in items:
            self._add_row(it)
        self._recount()
        note = (f"已读入 {len(items)} 条特性" +
                ("。\n\n以下行存在错误，已跳过：\n" + "\n".join(parsed["warnings"]) if parsed["warnings"] else "。"))
        # 零件号 / 描述 / 图号 / 版本 / 日期 / 单位都逐行读入，各报告用自己的信息
        parts = {it.get("part_no") for it in items if it.get("part_no")}
        if len(parts) > 1:
            note += f"\n\n共 {len(parts)} 个零件，各行的零件描述、图号、版本按行保存，不会串用。"
        Msg.info(self, "导入申请单", note)

    def _filled_rows(self) -> int:
        """表格里有内容（任一可编辑单元格或实测数据）的行数。

        只数特性名会漏掉「只填了上下限」的行：导入时这些行被直接清空，
        却不会出现在替换确认里，用户以为表格本来就是空的。
        新行自带默认值（CMM / 125 / 1 / 1 / mm / 黑菱 / CPK），这些不算「用户填过」。
        """
        plain = ("char", "part_no", "part_desc", "drawing", "rev", "date",
                 "nominal", "usl", "lsl", "decimals")
        n = 0
        for r in range(self.table.rowCount()):
            has = False
            for key in plain:
                w = self.table.cellWidget(r, COL[key])
                if w is not None and str(w.text()).strip():
                    has = True
                    break
            if not has:
                for key in ("means", "n", "cavity", "copies", "unit"):
                    w = self.table.cellWidget(r, COL[key])
                    if w is not None and str(w.text()).strip() != self.DEFAULTS.get(key, ""):
                        has = True
                        break
            if not has:
                dm = self.table.cellWidget(r, COL["diamond"])
                rp = self.table.cellWidget(r, COL["report"])
                tp = self.table.cellWidget(r, COL["tpl"])
                has = ((dm is not None and dm.currentData() not in (None, "", "black"))
                       or (rp is not None and rp.currentText().strip().upper() != "CPK")
                       or (tp is not None and tp.currentData()))
            if not has:
                db = self.table.cellWidget(r, COL["data"])
                if db is not None and (db.property("values") or []):
                    has = True
            if has:
                n += 1
        return n

    # ================= 生成 =================
    def _generate(self):
        """收集表单数据交给后台线程；每份报告独立临时目录生成后落位。"""
        if self._busy():
            # 重跑进行中还能点「生成报告」：两个后台线程会同时跑同一个引擎，
            # 争用同一份 LibreOffice 配置目录与临时文件，结果互相覆盖
            Msg.info(self, "正在生成", "上一批报告还在生成中，请等它结束后再点「生成报告」。")
            return
        payload, skipped = self._collect()
        self._skipped = skipped
        if not payload["items"]:
            Msg.warn(self, "生成报告", "尚未填写任何特性的上限或下限。\n"
                                                  "仅填写名称、未填规格的行不予生成。")
            return
        err = validate(payload["items"])
        if err:
            Msg.warn(self, "规格有误", err)
            return
        jobs = expand(payload)
        err = check_total(jobs)
        if err:
            Msg.warn(self, "份数过多", err)
            return
        n_jobs = len(jobs)
        if n_jobs > BATCH_CONFIRM and not Msg.ask(
                self, "生成报告",
                f"本次将生成 {n_jobs} 份报告，耗时较长。是否继续？",
                yes="继续生成", no="取消"):
            return
        self._cancel.clear()
        self.result.setRowCount(0)
        self._results = []
        self.btn_go.setEnabled(False)
        self.btn_cancel.setText("取消")
        self.btn_cancel.setEnabled(True)
        self.btn_open_dir.setEnabled(False)
        self.progress.setVisible(True)
        self.progress_label.setVisible(True)
        self.progress.setValue(0)
        self.progress_label.setText(f"0 / {n_jobs}")
        self.res_summary.setText("生成中…")
        self._set_progress(0, n_jobs, "")
        work = Path(tempfile.mkdtemp(prefix="pmwb_cpk_run_"))
        self._thread = Worker(run, payload, self._engine_ready(), work,
                              progress=None, cancelled=self._cancel.is_set).bind_progress()
        self._thread.progress.connect(self._on_progress)
        # 回调必须接到绑定方法并排队到主线程：接到 lambda 等同直接连接，回调会在子线程里
        # 直接改界面（弹窗、改表格），窗口销毁后还会从子线程抛错。
        self._run_work = work
        self._thread.done.connect(self._on_done, Qt.ConnectionType.QueuedConnection)
        self._thread.start()

    def _request_cancel(self, _checked: bool = False):
        """点「取消」：置取消事件（后台 run() 每份开始前检查），按钮进入等待态。"""
        self._cancel.set()
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setText("正在取消…")
        self.res_summary.setText("正在取消…（当前这份做完后停止）")

    def _set_progress(self, done: int, total: int, current: str):
        self.progress.setRange(0, total or 1)
        self.progress.setValue(done)
        self.progress_label.setText(f"{done} / {total}" + (f"　{current}" if current else ""))

    def _on_progress(self, done: int, total: int, current: str):
        self._set_progress(done, total, current)

    def _on_done(self, results, err):
        """生成结束回调：回填结果表、刷新历史、恢复按钮状态。"""
        if not alive(self):                  # 窗口已销毁：什么都不碰
            return
        work = getattr(self, "_run_work", None) or Path(tempfile.gettempdir())
        self.btn_go.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setText("取消")
        self.progress.setVisible(True)
        if err is not None:
            shutil.rmtree(work, ignore_errors=True)      # 失败同样要清掉临时目录
            self.res_summary.setText("生成失败")
            self.progress.setVisible(False)
            self.progress_label.setVisible(False)
            self.result.setRowCount(0)
            self._toggle_res_empty()
            self._fit_result_split()
            Msg.warn(self, "生成失败", explain(err))
            return
        self._results = results
        for r in results:                       # 主线程归档（要用数据库连接）
            if r.ok:
                final, _proj = self.archiver.archive(r.file, r.part_no, "cpk",
                                                meta=_archive_meta(r))
                try:
                    r.archived_to = str(final.relative_to(self.archiver.root))
                except ValueError:
                    r.archived_to = str(final)
                r.file = final
        ok = sum(r.ok for r in results)
        skipped = getattr(self, "_skipped", None) or []
        note = f"　跳过 {len(skipped)} 行未填规格" if skipped else ""
        cancelled = sum(r.error == "已取消" for r in results)
        note = (f"　取消 {cancelled} 份" if cancelled else "") + note
        self.res_summary.setText(f"成功 {ok} / {len(results)} 份{note}")
        # 生成结束后进度条要收起来：以前一直停在「N/N」满格，看起来像还在跑
        hide_later(self.progress, self.progress_label, ms=1200)
        self.res_summary.setToolTip("未填规格，已跳过：" + "、".join(skipped) if skipped else "")
        self._fill_results()
        self._toggle_res_empty()
        self._fit_result_split()
        self.btn_open_dir.setEnabled(ok > 0)
        self._load_history(force=True)
        if ok:
            self.archived.emit()
        shutil.rmtree(work, ignore_errors=True)

    def _sort_results(self):
        """按判定结果重排：不合格 → 已生成* → 合格，同类按零件号 / 特性名。

        报告几十份时，合格的混在中间，找需要返工的得一行行看。
        """
        if not self._results:
            Msg.info(self, "排序", "还没有生成结果。")
            return

        def rank(r):
            if not r.ok:
                return 0 if r.error != "已取消" else 1
            if r.acceptable is False:
                return 0
            if r.source == "python":
                return 1
            return 2 if r.acceptable else 1

        self._results.sort(key=lambda r: (rank(r), r.part_no or "", r.char or "", r.cavity, r.copy))
        self._fill_results()
        bad = sum(1 for r in self._results if r.ok and r.acceptable is False)
        self.res_summary.setText(f"{len(self._results)} 份 · 不合格 {bad} 份")

    def _fill_results(self):
        """把生成结果写进结果表，判定列按合格 / 部分合格 / 不合格着色。"""
        self.result.setRowCount(0)
        for r in self._results:
            row = self.result.rowCount()
            self.result.insertRow(row)
            v1, v2 = r.metrics()
            name = r.name or f"{r.char}（{r.part_no or '未指定零件号'}）"
            if r.source == "manual":
                name += "（实测数据）"
            if not r.ok:
                vals = [name, r.report, "—", "—"]
                colors = [C["danger"], None, None, None]
            else:
                vals = [name, r.report, _num(v1), _num(v2)]
                colors = [None] * 4
            for c, (v, color) in enumerate(zip(vals, colors)):
                self.result.setItem(row, c, _cell(v, color, bold=(c == 0 and not r.ok)))
            verdict, color = self._verdict(r)
            self.result.setItem(row, 4, _cell(verdict, color, bold=True))
            self.result.item(row, 4).setToolTip(self._verdict_tip(r))
            note = r.dec_note or r.decimals_note or r.warning
            if note:
                self.result.item(row, 0).setToolTip(note)
                if r.dec_note:
                    self.result.item(row, 0).setText(name + " *")
            self.result.setItem(row, 5, _cell(_short_place(r.archived_to) if r.archived_to else r.error,
                                              C["danger"] if not r.ok else None))
            if r.archived_to:
                self.result.item(row, 5).setToolTip(str(self.archiver.root / r.archived_to))
                self.result.item(row, 5).setData(Qt.ItemDataRole.UserRole, r.archived_to)
            self.result.setCellWidget(row, 6, self._open_buttons(r))

    @staticmethod
    def _verdict(r: JobResult) -> tuple[str, str]:
        if not r.ok:
            return ("已取消", C["text_faint"]) if r.error == "已取消" else ("生成失败", C["danger"])
        if r.acceptable is False:
            return "不合格", C["danger"]
        if r.source == "python":
            return "已生成*", C["warn"]
        if r.key_metric() is None:
            return "仅正态检验", C["warn"]
        if r.acceptable and r.dec_upgraded:
            return "合格·升位", C["success"]
        return ("合格" if r.acceptable else "已生成"), C["success"] if r.acceptable else C["warn"]

    @staticmethod
    def _verdict_tip(r: JobResult) -> str:
        if r.ok and r.dec_upgraded:
            return (f"{r.dec_note}\n\n"
                    f"说明：设定的 {r.dec_display} 位小数下，取值格点太少，"
                    f"125 个点分布呈阶梯状，正态性检验必然不通过；"
                    f"提高精度到 {r.dec_used} 位后数据才连续，报告才能合格。"
                    f"表内数值按 {r.dec_display} 位显示，与图纸标注一致。")
        if not r.ok:
            return "用户已取消，该份报告未生成" if r.error == "已取消" else r.error
        if r.source == "manual" and r.manual_by_python:
            return ("实测数据报告：当前未开启「LibreOffice 重算校验」，能力值由内置算法按模板口径计算；"
                    "Excel 打开后模板按公式重算。可在「设置」中开启重算校验")
        if r.source == "builtin":
            return ("能力值由内置算法按模板口径计算（已与模板重算逐项核对，结果一致）；"
                    "Excel 打开后模板按公式重算")
        if r.source == "python":
            return "未检测到 LibreOffice，能力值由内置算法按模板口径计算；以 Excel 打开后模板重算结果为准"
        if r.key_metric() is None:
            return r.warning or "点数不足 30，模板按统计惯例不输出能力值"
        if r.acceptable is False:
            lo = (r.target or [None])[0]
            return r.warning or (f"能力值 {r.key_metric():.3f} 低于判定下限 {lo}，或正态检验未通过"
                                 if r.key_metric() is not None else "正态检验未通过")
        if r.acceptable is None:
            return "采用实测数据，不作合格判定"
        lo, hi = r.target or (float("nan"), float("nan"))
        return f"能力值 {r.key_metric():.3f} ≥ 判定下限 {lo}，正态检验通过"

    def _open_buttons(self, r: JobResult) -> QWidget:
        box = QWidget()
        lay = QHBoxLayout(box)
        lay.setContentsMargins(4, 2, 4, 2)
        lay.setSpacing(6)
        if r.ok and r.file:
            b1 = QPushButton("打开")
            b1.clicked.connect(lambda _checked=False, p=r.file: _open(p))
            b2 = QPushButton("位置")
            b2.clicked.connect(lambda _checked=False, p=r.file: _open(Path(p).parent))
            for b in (b1, b2):
                b.setObjectName("tiny")     # 22px 高，塞进 32px 行不会上下被裁
                lay.addWidget(b)
            if r.item:
                b3 = QPushButton("重跑")
                b3.setObjectName("tiny")
                b3.setToolTip("用同样的规格再生成一份（改过设置后可单独重来）")
                b3.clicked.connect(lambda _checked=False, res=r: self._rerun_one(res))
                lay.addWidget(b3)
        lay.addStretch()
        return box

    def _rerun_one(self, r: JobResult):
        """只重跑一份：用该行原始数据重新生成指定的那一份，不重新展开整组特性。"""
        if not r.item:
            return
        # 放到后台线程：开着「重算校验」时一份要 1~3 分钟，放在界面线程会把窗口卡死
        if self._busy():
            Msg.info(self, "正在生成", "请等当前这批报告生成结束后再重跑。")
            return
        out = Path(tempfile.mkdtemp(prefix="pmwb_rr_"))
        self._cancel.clear()
        self.btn_cancel.setText("取消")
        self.btn_cancel.setEnabled(True)
        self.btn_go.setEnabled(False)       # 重跑期间不允许再发起整批生成
        self.progress.setVisible(True)
        self.progress_label.setVisible(True)
        self.res_summary.setText("重新生成中…")
        self._set_progress(0, 1, "重新生成 1 份")
        self._thread = Worker(run, {"base": {}, "items": [r.item]}, self._engine_ready(), out,
                              progress=None, cancelled=self._cancel.is_set,
                              only=(r.cavity, r.copy)).bind_progress()
        # 同 _generate：接到绑定方法并排队到主线程
        self._rerun_ctx = {"r": r, "out": out}
        self._thread.done.connect(self._on_rerun_done, Qt.ConnectionType.QueuedConnection)
        self._thread.start()

    def _busy(self) -> bool:
        """是否已有后台任务在跑（线程对象已销毁时视为空闲）。"""
        t = self._thread
        if t is None:
            return False
        try:
            return bool(t.isRunning())
        except RuntimeError:
            return False

    def _on_rerun_done(self, new, err):
        if not alive(self):                  # 窗口已销毁：什么都不碰
            return
        ctx = getattr(self, "_rerun_ctx", None) or {}
        r = ctx.get("r")
        out = ctx.get("out") or Path(tempfile.gettempdir())
        if r is None:
            shutil.rmtree(out, ignore_errors=True)
            self.btn_cancel.setEnabled(False)
            self.btn_cancel.setText("取消")
            self.btn_go.setEnabled(True)
            return
        self._cancel.clear()
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setText("取消")
        self.btn_go.setEnabled(True)
        if err is not None:
            shutil.rmtree(out, ignore_errors=True)
            Msg.warn(self, "重跑失败", explain(err))
            self.res_summary.setText("重跑失败")
            return
        if not new:
            shutil.rmtree(out, ignore_errors=True)
            return
        got = new[0]
        if got.ok:
            final, _proj = self.archiver.archive(got.file, got.part_no, "cpk",
                                                meta=_archive_meta(got))
            try:
                got.archived_to = str(final.relative_to(self.archiver.root))
            except ValueError:
                got.archived_to = str(final)
            got.file = final
        shutil.rmtree(out, ignore_errors=True)      # 归档是复制，临时目录用完就删
        idx = self._results.index(r) if r in self._results else -1
        if not got.ok and r.ok:
            # 原来成功的那份不能被重跑的失败 / 取消覆盖：保留原报告，只告知原因
            self._fill_results()
            self._fit_result_split()
            self.res_summary.setText("重跑未成功，已保留原报告")
            Msg.warn(self, "重跑未成功",
                     f"原报告已保留，未被覆盖。\n\n原因：{got.error or '生成失败'}")
            return
        if idx >= 0:
            self._results[idx] = got
        self._fill_results()
        self._load_history(force=True)
        self._fit_result_split()
        self.res_summary.setText("已重新生成 1 份")
        if not got.ok:
            Msg.warn(self, "重跑失败", got.error or "生成失败")
        else:
            self.archived.emit()

    def _open_report_dir(self):
        if self._results:
            first = next((r for r in self._results if r.ok), None)
            if first:
                _open(Path(first.file).parent)

    # ================= 历史 =================
    def _refresh_history(self):
        """「刷新」按钮：数据没变也要给出可见反馈（时间 + 份数）。"""
        self._load_history(force=True)
        total = len(self._hist_all or [])
        n = self.history.rowCount()
        scope = f"{n} / {total} 份" if self.his_filter.text().strip() else f"{n} 份"
        self.his_summary.setText(f"已刷新 {time.strftime('%H:%M:%S')} · {scope}")
        # 同一秒内连点两次时摘要文字相同，看不出点击是否生效：按钮本身短暂变成「已刷新」
        self.btn_his_refresh.setText("已刷新")
        self.btn_his_refresh.setEnabled(False)
        QTimer.singleShot(1200, self._reset_refresh_btn)

    def _reset_refresh_btn(self):
        if not alive(self):
            return
        self.btn_his_refresh.setText("刷新")
        self.btn_his_refresh.setEnabled(True)

    def _load_history(self, force: bool = False):
        """列出历史报告。force=True 时重读磁盘，否则沿用内存缓存（筛选只过滤缓存）。"""
        if force or self._hist_all is None:
            self._hist_all = self.archiver.history("cpk")
        hist = list(self._hist_all)
        total = len(hist)
        kw = (self.his_filter.text() if getattr(self, "his_filter", None) else "").strip().lower()
        if kw:
            hist = [h for h in hist if kw in h["name"].lower() or kw in (h["owner"] or "").lower()]
        self.history.setRowCount(0)
        for h in hist:
            row = self.history.rowCount()
            self.history.insertRow(row)
            owner = h["owner"] or ("未归档" if not h["archived"] else "")
            cpk, ppk = h.get("cpk"), h.get("ppk")
            if cpk is None and ppk is None:
                ability = "—"
            elif ppk is None:
                ability = f"{cpk:.2f}"
            elif cpk is None:
                ability = f"Ppk {ppk:.2f}"
            else:
                ability = f"{cpk:.2f} / {ppk:.2f}"
            vals = [h["name"], owner + ("" if h["archived"] else "　· 未归档"),
                    human_size(h["size"]), ability, _fmt_time(h["mtime"])]
            for c, v in enumerate(vals):
                self.history.setItem(row, c, _cell(v, C["danger"] if (c == 1 and not h["archived"]) else None))
            self.history.setCellWidget(row, 5, self._open_buttons(
                JobResult(ok=True, file=Path(h["path"]))))
        self.his_summary.setText(f"{len(hist)} 份" if not kw else f"{len(hist)} / {total} 份")
        self.his_title.setText("历史报告")
        self._toggle_his_empty()
        self._fit_result_split()


def _archive_meta(r) -> dict:
    """写进报告旁边 .meta.json 的摘要：历史列表据此显示能力值。"""
    keep = ("report", "char", "cpk", "ppk", "n")
    return {k: getattr(r, k, None) for k in keep}


def _num(v) -> str:
    return f"{v:.3f}" if isinstance(v, (int, float)) else "—"
