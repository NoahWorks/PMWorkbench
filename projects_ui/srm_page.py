"""Valeo 门户页：同步 SRM 数据、按零件查看 DESV/PROV/SISV 完成情况、导出 Excel。"""

from __future__ import annotations

import re
import json
from html import escape
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QProgressBar, QPushButton, QSizePolicy, QSplitter, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget
from PySide6.QtWidgets import QAbstractItemDelegate, QHeaderView

from projects_core.errtext import explain
from projects_core.notice import notify
from projects_core.jsonstore import dump_json, load_json
from projects_core.srm import ValeoClient, Store, export_mod
from projects_core.srm.uis_import import UisRow, load_uis
from projects_core.srm.client import (DELIVERABLE_URL, DETAIL_URL, STAGE_URL, LoginExpired,
                                      PortalParseError, PortalSyncError, SyncCancelled,
                                      reason_text)
from projects_core.srm.store import StoreWriteError, parse_date, plan_of
from projects_core.srm.settings import SrmConfig
from . import msg as Msg
from .theme import C, FS
from .widgets import HiddenColsBar, alive, maybe_tip, style_table, table_empty_hint
from .worker import Worker


def _fmt_date(text: str) -> str:
    """把门户的 2026/01/10 与自动推算的 2026-01-10 统一成同一写法，表格里不混着两种格式。"""
    d = parse_date(text)
    return d.strftime("%Y-%m-%d") if d else (text or "")


def _drop_raw_tail(text: str) -> str:
    """explain() 会在中文说明后面附上系统原文（纯英文）；给用户看时去掉这一段。

    只去掉「英文报错」那种尾巴：中文说明、纯数字（如 429）、纯路径都原样保留。
    """
    m = re.match(r"^(.*?)（([^（）]*)）$", text, re.S)
    if not m:
        return text
    head, tail = m.group(1).strip(), m.group(2)
    if not tail.isascii() or not any(ch.isalpha() for ch in tail):
        return text                       # 中文说明或纯数字：保留
    if ("/" in tail or "\\" in tail) and " " not in tail:
        return text                       # 是路径不是英文报错：保留
    return head or text


def _err_text(exc: BaseException) -> str:
    """给用户看的原因：门户自己的异常本身就是中文，其余统一走 errtext.explain。

    任何情况下都不把英文原文或堆栈直接展示给用户。
    """
    if isinstance(exc, (LoginExpired, PortalParseError, SyncCancelled, PortalSyncError,
                        StoreWriteError)):
        return str(exc) or type(exc).__name__
    # requests 的超时 / 连接类异常：explain 只认得内置类型，这里补一句门户语境的中文
    if type(exc).__module__.split(".")[0] == "requests":
        return reason_text(exc)
    return _drop_raw_tail(explain(exc))


def _read_error(what: str, exc: BaseException) -> None:
    """「读取 XX 失败」的提示：与 notice.data_error 同一句式，但不夹带英文原文。"""
    detail = _err_text(exc)
    text = f"{what}读取失败（{detail}），相关内容当前显示为空；如原数据仍在，请先备份再操作"
    notify(text[:200])

# 固定列合计 1026px（除「零件名称」）：1440 窗口视口 1224、1366 窗口 1150，
# 零件名称留出 196 / 122，两档都不出横向滚动条（原 13 列固定合计 1367 会裁掉右侧两列）
PART_COLUMNS = [
    ("project", "项目", 130), ("part_no", "零件号", 96), ("part_name", "零件名称", 144),
    ("rev_level", "图纸版本", 72), ("state", "状态", 62), ("desv", "DESV", 76), ("prov", "PROV", 76),
    ("sisv", "SISV", 76), ("open_total", "未完成合计", 82),
    # 日期列 100：单元格左右各 8px 内边距，「2026-01-20」在鸿蒙黑体下要 76+16，92 会截成 2026-01…
    ("valeo_fpdr", "Valeo FDPR", 100), ("fdpr", "供应商 FDPR", 100),
    ("rate", "完成率", 58), ("next_plan", "下一步计划完成", 108),
]
#: 列名 → 列号（插列后不用改一堆数字）
COL = {c[0]: i for i, c in enumerate(PART_COLUMNS)}
ITEM_COLUMNS = [
    # 单元格左右各 8px 内边距，列宽要按「文字宽 + 16」留，否则 DESV 会被截成 DE…
    ("stage", "阶段", 68), ("seq", "序号", 46), ("name", "事项", 262),
    ("status", "状态", 80), ("action_date", "动作日", 96), ("deadline", "截止日", 96),
    ("plan", "计划完成", 100), ("deviation", "偏差(天)", 82),
    ("performed_at", "执行地点", 108),
    ("link", "门户链接", 84),
]
PLAN_COL = 6          # 计划完成时间所在列，双击可改
DEV_COL = 7           # 计划完成 - 门户截止的偏差（正数=计划晚于门户要求）
LINK_COL = 9          # 门户链接列：单击把该事项所在阶段页地址复制到剪贴板
ITEM_STATUS_CN = {"APPROVED": "已批准", "OPEN": "未提交", "SUBMITTED": "待批准", "REJECTED": "已退回"}
SUM_COLUMNS = [
    ("stage", "阶段", 68), ("name", "事项", 300), ("total", "涉及零件", 80),
    ("done", "已完成", 76), ("open", "未完成", 76),
    ("earliest_deadline", "最早截止日", 104), ("earliest_plan", "计划完成时间", 116),
]


def _cell(text, color=None, bold=False, align_center=False):
    it = QTableWidgetItem(str(text))
    maybe_tip(it, text)
    if color:
        it.setForeground(QColor(color))
    if bold:
        f = it.font()
        f.setBold(True)
        it.setFont(f)
    if align_center:
        it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
    return it


NB = "\u00a0"          # 不换行空格：用它连起来的几个词在界面上作为一个整体换行


def fdpr_html(fpdr: str, d, color: str) -> str:
    """明细标题里的 FDPR 片段。

    日期用状态色，天数说明用灰字：整段标红会和右侧「未提交」抢注意力。
    「FDPR 日期 · 逾期 N 天」整体不拆行：零件名一长标题就会折行，按普通空格折的话
    第二行常常只剩「325 天」几个字。
    """
    tail = ""
    if d is not None:
        tail = (" · 逾期 %d 天" % -d) if d < 0 else (" · 今天" if d == 0 else " · 还有 %d 天" % d)
    join = lambda text: text.replace(" ", NB)
    return (f' {NB}·{NB}<span style="color:{C["text_sub"]}">FDPR{NB}</span>'
            f'<span style="color:{color}; font-weight:700">{escape(str(fpdr))}</span>'
            f'<span style="color:{C["text_sub"]}">{join(tail)}</span>')


class SrmSettingsDialog(QDialog):
    """门户账号 / 同步间隔。保存前可先「测试登录」，确认账号密码可用。"""

    # 同步间隔的常用档位；下拉比数字框的上下小箭头直观
    INTERVAL_CHOICES = [
        (1, "每天"), (2, "每 2 天"), (3, "每 3 天"), (7, "每周"),
    ]
    INTERVAL_SUFFIX = {1: "（1 天）", 7: "（7 天）"}

    def __init__(self, cfg: SrmConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.setWindowTitle("Valeo 门户设置")
        self.setMinimumWidth(460)
        self._test_worker = None
        d = cfg.data
        form = QFormLayout(self)
        form.setContentsMargins(24, 20, 24, 18)
        form.setSpacing(12)

        self.ed_user = QLineEdit(d.user)
        self.ed_user.setPlaceholderText("门户登录账号（邮箱）")
        self.ed_pwd = QLineEdit(cfg.secret())
        self.ed_pwd.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_pwd.setPlaceholderText("登录密码，仅保存在本机")

        # 间隔：下拉选择，右侧显示换算后的说明
        self.cb_interval = QComboBox()
        for days, text in self.INTERVAL_CHOICES:
            self.cb_interval.addItem(text + self.INTERVAL_SUFFIX.get(days, ""), days)
        if d.interval_days not in [x[0] for x in self.INTERVAL_CHOICES]:
            self.cb_interval.addItem(f"每 {d.interval_days} 天", d.interval_days)
        idx = self.cb_interval.findData(d.interval_days)
        self.cb_interval.setCurrentIndex(max(0, idx))

        form.addRow("账号", self.ed_user)
        form.addRow("密码", self.ed_pwd)

        test_row = QWidget()
        tl = QHBoxLayout(test_row)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(8)
        self.btn_test = QPushButton("测试登录")
        self.btn_test.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_test.clicked.connect(self._test_login)
        self.lb_test = QLabel("")
        self.lb_test.setTextFormat(Qt.TextFormat.PlainText)   # 报错原文不能按富文本解析
        self.lb_test.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        tl.addWidget(self.btn_test)
        tl.addWidget(self.lb_test, 1)
        form.addRow("", test_row)

        # 并发数：门户响应慢时的主要提速手段
        self.cb_workers = QComboBox()
        for n, text in ((1, "1 个（最保守）"), (2, "2 个"), (3, "3 个（推荐）"),
                        (4, "4 个"), (6, "6 个（最快，可能被限流）")):
            self.cb_workers.addItem(text, n)
        idx_w = self.cb_workers.findData(getattr(d, "workers", 3))
        self.cb_workers.setCurrentIndex(max(0, idx_w))
        form.addRow("同时抓取", self.cb_workers)
        tip_w = QLabel("门户响应慢时，提高并发能明显缩短同步时间；若出现抓取失败，请调低。")
        tip_w.setWordWrap(True)
        tip_w.setStyleSheet(f"color:{C['text_faint']}; font-size:12px;")
        form.addRow("", tip_w)

        form.addRow("自动同步间隔", self.cb_interval)
        self.lb_interval = QLabel("")
        self.lb_interval.setStyleSheet(f"color:{C['text_sub']}; font-size:12px;")
        form.addRow("", self.lb_interval)
        self.cb_interval.currentIndexChanged.connect(self._update_interval_tip)
        self._update_interval_tip()

        tip = QLabel("账号密码仅保存在本机 srm_config.json，不上传。")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"color:{C['text_faint']}; font-size:12px;")
        form.addRow("", tip)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("保存")
        ok.setObjectName("accent")
        ok.clicked.connect(self._save)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        form.addRow(btns)

    def _update_interval_tip(self):
        days = self.cb_interval.currentData() or 1
        self.lb_interval.setText(f"距上次同步超过 {days} 天时，打开软件会提示同步。")

    def _test_login(self):
        user = self.ed_user.text().strip()
        pwd = self.ed_pwd.text()
        if not user or not pwd:
            self._set_test("请先填写账号和密码。", C["danger"])
            return
        if self._test_worker is not None:
            return
        self.btn_test.setEnabled(False)
        self._set_test("正在验证账号…", C["text_sub"])
        self._test_worker = Worker(lambda: ValeoClient(user, pwd, 0.2).login())
        # 显式排队到界面线程，不依赖自动连接的推断
        self._test_worker.done.connect(self._on_tested, Qt.ConnectionType.QueuedConnection)
        self._test_worker.finished.connect(self._on_test_finished,
                                           Qt.ConnectionType.QueuedConnection)
        self._test_worker.start()
    def _on_test_finished(self):
        self._test_worker = None
        self.btn_test.setEnabled(True)

    def _on_tested(self, _result, err):
        if err is None:
            self._set_test("登录成功，账号密码可用。", C["success"])
        else:
            msg = _err_text(err)
            if "账号或密码" in msg:
                msg = "登录失败：账号或密码不正确，或账号被锁定。"
            self._set_test(msg, C["danger"])

    def _set_test(self, text: str, color: str):
        self.lb_test.setText(text)
        self.lb_test.setStyleSheet(f"font-size: 12px; color: {color};")

    def _save(self):
        d = self.cfg.data
        d.user = self.ed_user.text().strip()
        d.password = self.ed_pwd.text()
        d.password_enc = ""            # 重新输入过密码：保存时按当前系统重新加密
        d.interval_days = int(self.cb_interval.currentData() or 1)
        d.workers = int(self.cb_workers.currentData() or 3)
        try:
            self.cfg.save()
        except Exception as exc:                      # noqa: BLE001  没写入就不能当成已保存
            self._set_test(f"设置未保存：{_err_text(exc)}", C["danger"])
            return
        self.accept()


FPDR_CACHE = "_valeo_fpdr.json"      # 导入的 Valeo FDPR 缓存（数据根目录，同步/重启都不丢）


class SrmPage(QWidget):
    """左侧导航「Valeo 门户」。"""

    open_project_requested = Signal(str)   # 零件号
    synced = Signal()                      # 同步完成，其他页面可据此刷新

    def __init__(self, db, root: Path, srm_store=None, parent=None):
        super().__init__(parent)
        self.root = Path(root)
        self.cfg = SrmConfig(self.root)
        self.store = srm_store or Store(str(self.root / "valeo_srm.sqlite"))
        self._summary: list[dict] = []
        self._items: list[dict] = []
        self._uis_rows: list[UisRow] = []      # 导入的 UIS 跟踪表
        self._uis_map: dict[str, str] = {}     # 零件号(大写) → Valeo FDPR
        self._uis_path = ""
        self._uis_source = ""                  # 导入的文件名，供状态栏显示
        self._uis_imported_at = ""             # 导入时间
        self._uis_path = ""                    # 导入文件的完整路径（下次导入从这里开始选）
        self._workers: list[Worker] = []
        # 导出 / UIS 导入的后台线程单独登记，不进 _workers：同步靠 _workers 判忙，
        # 导出中不该把同步也挡住
        self._export_worker: Worker | None = None
        self._export_ctx: tuple | None = None      # (路径, 范围说明, 是否事项清单)
        self._uis_worker: Worker | None = None
        self._uis_path_pending = ""                # 正在后台读取的 UIS 文件
        self._filling = False
        self._data_ver = 0            # 库里的数据每变一次 +1（明细表据此判断要不要重建）
        self._items_token = None      # 明细表当前显示的是 (流程号, 数据版本, 阶段筛选)
        self._sync_auto = False       # 本次同步是到点自动发起的（结果走轻提示，不弹窗）
        self._load_fpdr_cache()
        self._build_ui()
        self.refresh()
        # 到点自动同步：每 30 分钟检查一次，启动 8 秒后再看一次
        self._auto_timer = QTimer(self)
        self._auto_timer.setInterval(30 * 60 * 1000)
        self._auto_timer.timeout.connect(self._auto_sync_tick)
        self._auto_timer.start()
        QTimer.singleShot(8000, self._auto_sync_tick)
        # 已保存的密码解不开（数据目录来自其他电脑或其他 Windows 账户）：提示重新输入，不弹窗
        if self.cfg.data.user and self.cfg.data.password_enc and not self.cfg.secret():
            QTimer.singleShot(1500, self._warn_secret)
        # 账号配置读不出来：不能默默当成「没配置」，要说出来
        if self.cfg.load_error:
            QTimer.singleShot(1200, self._warn_config)

    def _warn_secret(self):
        """启动 1.5 秒后的密码提示。页面可能已经销毁，延迟回调要先确认控件还在。"""
        if not alive(self):
            return
        notify(self.cfg.secret_error or "门户密码无法解开，请在「设置」中重新输入")

    def _warn_config(self):
        """账号配置读取失败的提示（不弹窗，走提示通道）。"""
        if not alive(self):
            return
        notify(self.cfg.load_error or "门户账号配置读取失败，请在「设置」中重新填写")

    # ---------- 界面 ----------
    def _build_ui(self):
        """搭页面骨架：顶部工具栏、零件总表、明细表与按事项汇总两个标签页。"""
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(10)

        head = QHBoxLayout()
        title = QLabel("Valeo 门户")
        title.setStyleSheet(f"font-size:17px; font-weight:600; color:{C['text']};")
        head.addWidget(title)
        # 「建议同步」单独做成红色徽章、固定在标题右侧：写进状态行会被窗口宽度裁掉，
        # 而它恰恰是这一行里最需要被看到的内容
        self.lb_sync = QLabel("建议同步")
        self.lb_sync.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lb_sync.setStyleSheet(
            f"background:{C['danger_soft']}; color:{C['danger']}; border-radius:9px;"
            f"padding:2px 10px; font-size:12px; font-weight:600; border:none;")
        self.lb_sync.ensurePolished()
        self.lb_sync.setFixedHeight(max(20, self.lb_sync.sizeHint().height()))
        self.lb_sync.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.lb_sync.setVisible(False)
        head.addWidget(self.lb_sync)
        # 「未完成 N 项」单独占一块：它随零件数增长而变长，混在状态行里时窄窗口下
        # 会被整段省略号吃掉（1100 宽只剩「未完成 19…」），而它恰恰是这一行里最该看到的数
        self.lb_open = QLabel("")
        self.lb_open.setStyleSheet(
            f"color:{C['text']}; font-size:12px; font-weight:600; margin-left:10px;")
        self.lb_open.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.lb_open.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.lb_open)
        self.lb_state = QLabel("")
        self.lb_state.setTextFormat(Qt.TextFormat.PlainText)
        self.lb_state.setStyleSheet(f"color:{C['text_sub']}; font-size:12px; margin-left:10px;")
        # 这行文字随同步数据变长（零件数、事项数、未完成数），窄窗口下会顶到进度条上。
        # 让布局按可用宽度分配，再按实际宽度截断加省略号，完整内容放悬停。
        self.lb_state.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lb_state.setMinimumWidth(120)
        self._state_full = ""
        head.addWidget(self.lb_state, 1)
        head.addStretch()
        # 同步进度：细长条 + 百分比，平时隐藏
        self.pb = QProgressBar()
        self.pb.setFixedSize(160, 10)
        self.pb.setTextVisible(False)
        self.pb.setVisible(False)
        self.pb.setStyleSheet(
            f"QProgressBar {{ border: none; border-radius: 6px; background: {C['border']}; }}"
            f"QProgressBar::chunk {{ border-radius: 6px; background: {C['accent']}; }}")
        self.lb_pct = QLabel("")
        self.lb_pct.setStyleSheet(f"color:{C['accent']}; font-size:12px; font-weight:600;")
        self.lb_pct.setFixedWidth(36)
        self.lb_pct.setVisible(False)
        head.addWidget(self.pb)
        head.addWidget(self.lb_pct)
        head.addSpacing(6)
        self.btn_sync = QPushButton("立即同步")
        self.btn_sync.setObjectName("primary")
        self.btn_sync.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sync.clicked.connect(self.start_sync)
        self.btn_full = QPushButton("全量重抓")
        self.btn_full.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_full.setToolTip("忽略缓存，重新抓取全部零件的明细（平时不需要）")
        self.btn_full.clicked.connect(lambda: self.start_sync(force_full=True))
        # 同步进行中主按钮直接禁用，取消做成独立按钮：否则「全量重抓」被点中时
        # 实际执行的是取消（旧实现把取消语义塞进了 start_sync 的第一行）。
        self.btn_retry = QPushButton("重试失败项")
        self.btn_retry.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_retry.setToolTip("只重新抓取上次同步失败的零件，成功后自动清除")
        self.btn_retry.setVisible(False)
        self.btn_retry.clicked.connect(self._retry_failed)
        self.btn_cancel = QPushButton("取消同步")
        self.btn_cancel.setObjectName("dangerText")
        self.btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cancel.setVisible(False)
        self.btn_cancel.clicked.connect(self.cancel_sync)
        self.btn_export = QPushButton("导出 Excel")
        self.btn_export.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_export.clicked.connect(self.export_excel)
        self.btn_set = QPushButton("设置")
        self.btn_set.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_set.clicked.connect(self.open_settings)
        for b in (self.btn_full, self.btn_retry, self.btn_sync, self.btn_cancel,
                  self.btn_export, self.btn_set):
            head.addWidget(b)
        outer.addLayout(head)

        filt = QHBoxLayout()
        filt.setSpacing(8)
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("搜索项目 / 零件号 / 零件名称")
        self.ed_search.setClearButtonEnabled(True)
        self.ed_search.setMaximumWidth(300)
        self.ed_search.setMinimumWidth(220)
        self.ed_search.textChanged.connect(self._fill_parts)
        self.cb_stage = QComboBox()
        self.cb_stage.addItems(["全部阶段", "DESV", "PROV", "SISV"])
        self.cb_stage.setAccessibleName("按阶段筛选事项")
        self.cb_stage.setToolTip("按阶段筛选事项：DESV 设计验证 / PROV 生产验证 / SISV 现场验证")
        self.cb_stage.currentIndexChanged.connect(self._fill_parts)
        self.ck_open = QCheckBox("只看有未完成的零件")
        self.ck_open.setChecked(True)
        self.ck_open.stateChanged.connect(self._fill_parts)
        self.lb_stat = QLabel("")
        self.lb_stat.setTextFormat(Qt.TextFormat.PlainText)   # 状态文字含零件号等用户数据
        self.lb_stat.setStyleSheet(f"color:{C['text_sub']}; font-size:12px;")
        self.lb_stat.setFixedWidth(230)          # 定宽 + 省略号，长文字不会把搜索框挤扁或溢出窗口
        self.lb_stat.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.btn_uis_import = QPushButton("导入 Excel")
        self.btn_uis_import.setToolTip("导入项目经理的 UIS 跟踪表，把 Valeo FDPR 填进零件表")
        self.btn_uis_import.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_uis_import.clicked.connect(self.import_uis_excel)
        self.btn_changes = QPushButton("变更中心")
        self.btn_changes.setToolTip("查看同步批次、字段变更与近四周门户趋势")
        self.btn_changes.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_changes.clicked.connect(self.open_changes)
        filt.addWidget(self.ed_search)
        filt.addWidget(self.cb_stage)
        filt.addWidget(self.ck_open)
        filt.addWidget(self.btn_uis_import)
        filt.addWidget(self.btn_changes)
        # Valeo FDPR 的来源文件与导入时间：这一列不是门户数据，得能看出它是哪份表、什么时候导的
        self.lb_uis_src = QLabel("")
        self.lb_uis_src.setTextFormat(Qt.TextFormat.PlainText)   # 含导入文件名
        self.lb_uis_src.setStyleSheet(f"color:{C['text_faint']}; font-size:12px; border:none;")
        self.lb_uis_src.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lb_uis_src.setMaximumWidth(300)
        filt.addWidget(self.lb_uis_src)
        filt.addStretch()
        filt.addWidget(self.lb_stat)
        outer.addLayout(filt)
        split = QSplitter(Qt.Orientation.Vertical)
        split.setChildrenCollapsible(False)

        self.tb_parts = QTableWidget(0, len(PART_COLUMNS))
        self.tb_parts.setHorizontalHeaderLabels([c[1] for c in PART_COLUMNS])
        for col in (COL["desv"], COL["prov"], COL["sisv"]):
            self.tb_parts.horizontalHeaderItem(col).setToolTip("单元格为「未完成/总数」")
        self.tb_parts.horizontalHeaderItem(COL["rev_level"]).setToolTip(
            "零件图纸版本号，来自 Valeo 门户")
        self.tb_parts.horizontalHeaderItem(COL["valeo_fpdr"]).setToolTip(
            "来自项目经理的 UIS 跟踪表，按零件号匹配")
        self._update_uis_hint()
        self.tb_parts.horizontalHeaderItem(COL["fdpr"]).setToolTip(
            "Full Day Production Run：供应商量产日，来自门户")
        style_table(self.tb_parts, {i: c[2] for i, c in enumerate(PART_COLUMNS)})
        # 零件名称吸收剩余宽度：窗口变宽时它变长，变窄时先压它，避免整表出横滚
        self.tb_parts.horizontalHeader().setSectionResizeMode(
            COL["part_name"], QHeaderView.ResizeMode.Stretch)
        self.tb_parts.horizontalHeader().setMinimumSectionSize(58)
        self.tb_parts.horizontalHeader().setStretchLastSection(False)
        # 13 列固定宽合计 1186px，1200 宽窗口下右侧「供应商 FDPR」「下一步计划完成」会被裁出横滚条。
        # 按可用宽度从次要到主要依次隐藏，保证任何时候都能一眼看完关键列
        # 最小窗口（960×600）下也要露出表头 + 3 行，否则看不出有几条零件。
        # 必须关掉换行：项目名一长就折成两行，行高从 25 变 59，三行只剩两行
        self.tb_parts.setWordWrap(False)
        self.tb_parts.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.tb_parts.verticalHeader().setDefaultSectionSize(30)
        self.tb_parts.setMinimumHeight(36 + 3 * 30 + 8)
        self._fitting = False
        self._user_widths = False       # 用户拖过列宽后，估算改用真实宽度
        self.tb_parts.installEventFilter(self)
        # 表头可点击排序：供应商 FDPR、下一步计划完成等日期列点一下按时间升/降序
        hdr = self.tb_parts.horizontalHeader()
        hdr.setSectionsClickable(True)
        hdr.setSortIndicatorShown(True)
        hdr.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)   # 未排序时不显示箭头
        hdr.sectionClicked.connect(self._on_header_clicked)
        hdr.sectionResized.connect(self._on_parts_col_resized)
        self._sort_col: int | None = None
        self._sort_desc = False
        self.tb_parts.itemSelectionChanged.connect(self._on_part_selected)
        self.tb_parts.cellDoubleClicked.connect(self._open_project)
        self.col_hint = HiddenColsBar(self.tb_parts)
        self.col_hint.showAll.connect(self._show_all_cols)
        self.col_hint.autoFit.connect(self._auto_cols)
        outer.addWidget(self.col_hint)
        split.addWidget(self.tb_parts)

        bottom = QWidget()
        bl = QVBoxLayout(bottom)
        bl.setContentsMargins(0, 8, 0, 0)
        bl.setSpacing(6)
        self.tabs = QTabWidget()
        # 页签：主题里没有 QTabWidget 规则，默认走系统画法（直角灰底、无强调色），
        # 与整站「卡片 + 1px 边框 + 强调色」的语言不一致。这里按 token 补一套：
        # 去掉系统底线，选中页签用强调色下划线 + 正文色，未选中用次要文字色。
        self.tabs.setStyleSheet(f"""
            QTabWidget::pane {{ border: none; background: transparent; top: -1px; }}
            QTabBar {{ qproperty-drawBase: 0; }}
            QTabBar::tab {{
                background: transparent; border: none;
                border-bottom: 2px solid transparent;
                padding: 6px 14px; margin-right: 4px;
                color: {C['text_sub']}; font-size: {FS['body']}px;
            }}
            QTabBar::tab:hover {{ color: {C['text']}; }}
            QTabBar::tab:selected {{
                color: {C['accent']}; font-weight: 600;
                border-bottom: 2px solid {C['accent']};
            }}
            QTabBar::tab:disabled {{ color: {C['text_faint']}; }}
        """)
        bl.addWidget(self.tabs, 1)

        tab_a = QWidget()
        la = QVBoxLayout(tab_a)
        la.setContentsMargins(0, 8, 0, 0)
        la.setSpacing(6)
        det_head = QHBoxLayout()
        self.lb_detail = QLabel("事项明细")
        self.lb_detail.setStyleSheet(f"color:{C['text']}; font-size:13px; font-weight:600;")
        # 标题里带零件名和 FDPR，窄窗口下一行放不下；允许换行，宁可两行也不裁字
        self.lb_detail.setWordWrap(True)
        # 不能用 Ignored 水平策略：那样 sizeHint 宽度按 0 算，wordwrap 会把标题折成好几行，
        # 把这一行撑到 130 多像素高（按钮和阶段筛选被垂直居中，表头上方一片空白）
        self.lb_detail.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.lb_detail.setMinimumWidth(160)
        det_head.addWidget(self.lb_detail)
        det_head.addStretch()
        self.btn_proc_link = QPushButton("复制流程页链接")
        self.btn_proc_link.setToolTip("复制该零件在 Valeo 门户的流程详情页地址，"
                                      "粘贴到浏览器可查看全部阶段")
        self.btn_proc_link.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_proc_link.clicked.connect(self._copy_process_link)
        det_head.addWidget(self.btn_proc_link)
        self.cb_item_stage = QComboBox()
        self.cb_item_stage.addItem("全部阶段", "")
        for st in ("DESV", "PROV", "SISV"):
            self.cb_item_stage.addItem(st, st)
        self.cb_item_stage.setFixedWidth(104)
        self.cb_item_stage.currentIndexChanged.connect(self._on_item_stage_changed)
        det_head.addWidget(self.cb_item_stage)
        la.addLayout(det_head)
        self.tb_items = QTableWidget(0, len(ITEM_COLUMNS))
        self.tb_items.setHorizontalHeaderLabels([c[1] for c in ITEM_COLUMNS])
        style_table(self.tb_items, {i: c[2] for i, c in enumerate(ITEM_COLUMNS)})
        # 剩余宽度给「事项」列（名称最长），执行地点保持固定宽度，右边不留空条
        self.tb_items.horizontalHeader().setStretchLastSection(False)
        self.tb_items.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.tb_items.setEditTriggers(QTableWidget.EditTrigger.DoubleClicked
                                      | QTableWidget.EditTrigger.EditKeyPressed)
        self.tb_items.itemChanged.connect(self._on_item_edited)
        self.tb_items.cellClicked.connect(self._on_item_clicked)
        self.tb_items.setWordWrap(False)
        # 最小高度 = 表头 + 3 行：窗口拖到最小时明细区也至少能看清三行
        self.tb_items.setMinimumHeight(36 + 3 * 25 + 8)
        la.addWidget(self.tb_items, 1)
        self.tabs.addTab(tab_a, "零件 · 事项明细")

        tab_b = QWidget()
        lb = QVBoxLayout(tab_b)
        lb.setContentsMargins(0, 8, 0, 0)
        lb.setSpacing(6)
        bar_b = QHBoxLayout()
        tip = QLabel("同一事项通常由同一人负责：选中一行可导出该事项的全部未完成零件清单")
        tip.setStyleSheet(f"color:{C['text_sub']}; font-size:12px;")
        bar_b.addWidget(tip)
        bar_b.addStretch()
        self.cb_sum_stage = QComboBox()
        self.cb_sum_stage.addItem("全部阶段", "")
        for st in ("DESV", "PROV", "SISV"):
            self.cb_sum_stage.addItem(st, st)
        self.cb_sum_stage.setFixedWidth(104)
        self.cb_sum_stage.currentIndexChanged.connect(self._on_sum_stage_changed)
        bar_b.addWidget(self.cb_sum_stage)
        self.btn_export_item = QPushButton("导出选中事项清单")
        self.btn_export_item.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_export_item.clicked.connect(self.export_selected_item)
        bar_b.addWidget(self.btn_export_item)
        lb.addLayout(bar_b)
        self.tb_summ = QTableWidget(0, len(SUM_COLUMNS))
        self.tb_summ.setHorizontalHeaderLabels([c[1] for c in SUM_COLUMNS])
        style_table(self.tb_summ, {i: c[2] for i, c in enumerate(SUM_COLUMNS)})
        self.tb_summ.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Stretch)      # 事项名最长，占满剩余宽度
        self.tb_summ.itemSelectionChanged.connect(self._on_summary_selected)
        lb.addWidget(self.tb_summ, 1)
        self.tabs.addTab(tab_b, "按事项汇总")

        split.addWidget(bottom)
        self.split = split
        self._user_split = False
        split.splitterMoved.connect(lambda *_: setattr(self, "_user_split", True))
        split.setSizes([400, 300])
        outer.addWidget(split, 1)

    @staticmethod
    def _fdpr_days(value: str) -> int | None:
        """距 FDPR 还有多少天：负数表示已过去。空值或格式不对返回 None。"""
        if not value or value == "—":
            return None
        try:
            d = datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            return None
        return (d - datetime.now().date()).days

    def _fdpr_color(self, value: str) -> str:
        d = self._fdpr_days(value)
        if d is None:
            return C["text_faint"]
        if d < 0:
            return C["danger"]        # 已过 FDPR
        if d <= 30:
            return C["warn"]          # 一个月内
        return C["text_sub"]

    def _set_state(self, text: str) -> None:
        """顶部状态行：按实际可用宽度截断，完整内容放悬停。"""
        self._state_full = text
        self._elide_state()

    def _set_open(self, n: int) -> None:
        """顶部「未完成 N 项」：单独一块、不参与省略，窗口再窄也能看到。"""
        self.lb_open.setText(f"未完成 {n} 项")
        self.lb_open.setToolTip(f"门户里未完成的事项合计 {n} 项（含待批准），按零件汇总")
        self.lb_open.setVisible(True)

    def _elide_state(self) -> None:
        text = getattr(self, "_state_full", "")
        if not text:
            self.lb_state.setText("")
            return
        fm = self.lb_state.fontMetrics()
        avail = max(80, self.lb_state.width() - 14)   # 减掉 QSS 的 margin-left 与留白
        self.lb_state.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, avail))

    def resizeEvent(self, event):  # noqa: N802  Qt 接口名
        super().resizeEvent(event)
        self._elide_state()

    def _set_stat(self, text: str):
        """状态栏文字定宽显示，超长用省略号（完整内容放悬停提示）。"""
        self.lb_stat.setToolTip(text)
        fm = self.lb_stat.fontMetrics()
        self.lb_stat.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, 224))

    # ---------- 数据 ----------
    def _safe_stats(self) -> dict:
        """读同步状态：读不出来时不能让整页停在旧内容或空白。"""
        try:
            return self.store.stats()
        except Exception as exc:                  # noqa: BLE001  库被占用 / 文件损坏
            _read_error("Valeo 门户同步状态", exc)
            return {"processes": 0, "items": 0, "last_fetch": "读取失败"}

    def refresh(self):
        try:
            self._update_retry_btn()
        except AttributeError:
            pass
        """重建页面数据。零件表与事项表只读一遍库，两张汇总都用这份快照算。"""
        try:
            snap = export_mod.snapshot(self.store)
            self._summary = export_mod.summarize(self.store, snap)
            self._items = export_mod.summarize_items(self.store, snap)
        except Exception as exc:
            self._summary, self._items = [], []
            _read_error("Valeo 门户事项汇总", exc)
        stats = self._safe_stats()
        last = stats.get("last_fetch") or "从未同步"
        if last and last != "从未同步":
            try:
                last = datetime.fromisoformat(last).strftime("%Y-%m-%d %H:%M")
            except ValueError:
                pass
        open_n = sum(a["open_total"] for a in self._summary)
        overdue = False
        tip = ""
        raw = stats.get("last_fetch") or ""
        if raw and raw != "从未同步":
            try:
                dt = datetime.fromisoformat(raw)
                if dt.tzinfo is not None:          # 带时区的时间戳转成本地时间再比
                    dt = dt.astimezone().replace(tzinfo=None)
                days = (datetime.now() - dt).days
                limit = self.cfg.data.interval_days
                if days >= limit:
                    overdue = True
                    tip = f"距上次同步已 {days} 天，超过设定的 {limit} 天间隔"
            except ValueError:
                pass
        self._set_open(open_n)
        self._set_state(
            f"上次同步 {last}　·　{stats['processes']} 个零件　·　{stats['items']} 条事项")
        self.lb_state.setToolTip(self._state_full)
        self.lb_sync.setVisible(overdue)
        self.lb_sync.setToolTip(tip or "距上次同步时间较久，请点击「同步」更新门户数据")
        self._fill_parts()
        self._fill_summary()

    def _export_scope(self) -> tuple[set[str] | None, str]:
        """导出范围与说明文字。

        导出只跟随搜索词与阶段筛选；「只看有未完成的零件」不参与导出 —— 导出的表是给
        项目跟踪用的，已完成的零件被静默丢掉会让人以为项目里没有这个零件。
        返回 (零件号集合或 None, 范围说明)。
        """
        q = self.ed_search.text().strip().lower()
        stage = self.cb_stage.currentText()
        if not q and stage == "全部阶段":
            return None, (f"导出范围：全部 {len(self._summary)} 个零件（含已完成与未完成）。"
                          f"「只看有未完成的零件」不参与导出。")
        parts = set()
        for a in self._summary:
            if stage != "全部阶段" and a["stages"].get(stage, {}).get("open", 0) <= 0 \
                    and a["stages"].get(stage, {}).get("total", 0) <= 0:
                continue
            if q and q not in (a["project"] + a["part_no"] + a["part_name"]).lower():
                continue
            parts.add(a["part_no"])
        cond = []
        if q:
            cond.append(f"搜索词「{self.ed_search.text().strip()}」")
        if stage != "全部阶段":
            cond.append(f"阶段 {stage}")
        return parts, (f"导出范围：按{'、'.join(cond)}筛选出的 {len(parts)} 个零件"
                      f"（含已完成与未完成）。「只看有未完成的零件」不参与导出。")

    def _filtered(self) -> list[dict]:
        q = self.ed_search.text().strip().lower()
        stage = self.cb_stage.currentText()
        rows = []
        for a in self._summary:
            if self.ck_open.isChecked() and a["open_total"] <= 0:
                continue
            if stage != "全部阶段" and a["stages"].get(stage, {}).get("open", 0) <= 0:
                continue
            if q and q not in (a["project"] + a["part_no"] + a["part_name"]).lower():
                continue
            rows.append(a)
        return rows

    def _on_header_clicked(self, col: int):
        """点表头排序：同一列再点一次切换升/降序。"""
        if self._sort_col == col:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col = col
            self._sort_desc = False
        hdr = self.tb_parts.horizontalHeader()
        hdr.setSortIndicator(col, Qt.SortOrder.DescendingOrder if self._sort_desc
                             else Qt.SortOrder.AscendingOrder)
        self._fill_parts()

    def _sort_value(self, a: dict, key: str):
        if key == "rev_level":
            return a.get("rev_level") or ""
        if key == "state":
            # 状态列只有「未完成 / 已完成」两种值：不给出排序值的话，点了表头顺序不会变
            return 1 if a["open_total"] else 0
        if key == "valeo_fpdr":
            v = self._valeo_fpdr(a.get("part_no") or "")
            return "" if v == "—" else v
        if key == "fdpr":
            return a.get("supplier_fpdr") or ""
        if key == "next_plan":
            return a.get("next_plan") or ""
        if key == "open_total":
            return a["open_total"]
        if key == "rate":
            return a["rate"]
        if key in ("project", "part_no", "part_name"):
            return a.get(key) or ""
        if key in ("desv", "prov", "sisv"):
            c = a["stages"].get(key.upper()) or {}
            return c.get("open", 0)
        return ""

    def _fit_split(self, n_rows: int) -> None:
        """按零件行数分配上下两区高度：零件只有几行时上半区收缩，把空间让给事项明细。"""
        if getattr(self, "_user_split", False):
            return                       # 用户手动拖过分隔条：刷新不再重算比例
        total = max(320, self.split.height() or 700)
        head = self.tb_parts.horizontalHeader().height() or 36
        row_h = self.tb_parts.verticalHeader().defaultSectionSize() or 30
        want = head + (min(n_rows, 12) + 1) * row_h + 8
        top = max(160, min(want, int(total * 0.62)))
        self.split.setSizes([top, max(160, total - top)])

    #: 窄窗口按这个顺序收起次要列。
    #: 两个 FDPR 列不能同时收起：Valeo FDPR 先收，供应商 FDPR（与截止时间直接相关）
    #: 任何时候都保留；实在放不下就让表格横向滚动，而不是把 FDPR 整列藏掉。
    HIDE_ORDER = ("rate", "next_plan", "valeo_fpdr")
    STRETCH_COL = "part_name"       # 唯一会伸缩的列，判断宽度时要按它的最小宽算
    MIN_STRETCH_W = 58              # 与 setMinimumSectionSize 一致
    _all_cols = False            # 用户点了「显示全部列」后为 True，不再按窗口宽度收起列

    def eventFilter(self, obj, ev):
        if obj is self.tb_parts and ev.type() == QEvent.Type.Resize:
            # 事件里读到的 viewport 宽度还是上一轮的，延后一拍再算
            QTimer.singleShot(0, self._fit_parts_cols)
        return super().eventFilter(obj, ev)

    def _on_parts_col_resized(self, col: int, _old: int, _new: int) -> None:
        """用户拖动列宽后，按真实宽度重新决定隐藏哪些次要列。"""
        if self._fitting or col == COL[self.STRETCH_COL]:
            return
        self._user_widths = True
        QTimer.singleShot(0, self._fit_parts_cols)

    def _fit_parts_cols(self):
        """按可用宽度隐藏次要列，避免窄窗口下出现横向滚动条。"""
        t = self.tb_parts
        if not alive(self, t):
            return
        if self._all_cols:            # 用户点了「显示全部列」：不再收起，靠横向滚动查看
            self._fitting = True
            try:
                for k in self.HIDE_ORDER:
                    t.setColumnHidden(COL[k], False)
            finally:
                self._fitting = False
            self.col_hint.update_hint()
            return
        avail = t.viewport().width()
        if avail < 200 or self._fitting:
            return
        self._fitting = True          # setColumnHidden 会再发 Resize，不拦住会来回抖
        try:
            # 注意不能拿 header().length() 判断：零件名称是 Stretch，永远填满视口，
            # length 恒等于 avail，会一路把列全隐藏掉。用配置宽度估算。
            # 但「零件名称」自身也不能按配置宽度 144 算进固定合计：它会先被压到
            # 最小宽 58 来让出空间，按 144 算会多收掉一列（实测 1100 宽下
            # 明明放得下，却把两个 FDPR 都收起来了）。
            # 用户拖过列宽后不能再按配置宽度估算，否则拖动后收起/展开的判断是错的
            width_of = {
                k: (t.columnWidth(COL[k]) if self._user_widths and not t.isColumnHidden(COL[k]) else w)
                for k, _, w in PART_COLUMNS
            }
            total = sum(w for k, w in width_of.items() if k != self.STRETCH_COL)
            total += self.MIN_STRETCH_W
            hide = set()
            for k in self.HIDE_ORDER:
                if total <= avail - 2:
                    break
                hide.add(k)
                total -= width_of[k]
            for k in self.HIDE_ORDER:
                c = COL[k]
                if t.isColumnHidden(c) != (k in hide):
                    t.setColumnHidden(c, k in hide)
        finally:
            self._fitting = False
        self.col_hint.update_hint()

    def _show_all_cols(self):
        self._all_cols = True
        self._fit_parts_cols()

    def _auto_cols(self):
        self._all_cols = False
        self._fit_parts_cols()

    def _fill_parts(self):
        """填充零件总表：进度计数、状态色、未完成合计、下一步计划完成时间。"""
        rows = self._filtered()
        self._fit_split(len(rows))
        if self._sort_col is not None:
            key = PART_COLUMNS[self._sort_col][0]
            filled = [a for a in rows if self._sort_value(a, key) not in ("", None)]
            blank = [a for a in rows if self._sort_value(a, key) in ("", None)]
            filled.sort(key=lambda a: self._sort_value(a, key), reverse=self._sort_desc)
            rows = filled + blank      # 空值恒排最后，不随升降序翻转
        self.tb_parts.setUpdatesEnabled(False)
        self.tb_parts.setRowCount(len(rows))
        for r, a in enumerate(rows):
            vals = [a["project"], a["part_no"], a["part_name"],
                    a.get("rev_level") or "—",
                    "未完成" if a["open_total"] else "已完成"]
            for s in ("DESV", "PROV", "SISV"):
                c = a["stages"][s]
                vals.append(f"{c['open']}/{c['total']}")
            vals += [a["open_total"], self._valeo_fpdr(a["part_no"]),
                     a.get("supplier_fpdr") or "—",
                     f"{a['rate'] * 100:.0f}%", a["next_plan"] or "—"]
            for col, v in enumerate(vals):
                if col == COL["state"]:
                    it = _cell(v, C["danger"] if v == "未完成" else C["success"], align_center=True)
                elif col in (COL["desv"], COL["prov"], COL["sisv"]):
                    n_open = int(str(v).split("/")[0])
                    it = _cell(v, C["danger"] if n_open else C["text_faint"],
                               bold=n_open > 0, align_center=True)
                elif col == COL["open_total"]:
                    it = _cell(v, C["danger"] if v else C["text_sub"], bold=bool(v), align_center=True)
                elif col == COL["valeo_fpdr"]:
                    it = self._valeo_cell(v)
                elif col == COL["fdpr"]:
                    it = _cell(v, self._fdpr_color(v), bold=(self._fdpr_days(v) is not None
                                                             and self._fdpr_days(v) <= 30),
                               align_center=True)
                    if v and v != "—":
                        d = self._fdpr_days(v)
                        if d is None:
                            it.setToolTip(f"供应商 FDPR：{v}")
                        elif d < 0:
                            it.setToolTip(f"供应商 FDPR：{v}（已过去 {-d} 天）")
                        elif d == 0:
                            it.setToolTip(f"供应商 FDPR：{v}（今天）")
                        else:
                            it.setToolTip(f"供应商 FDPR：{v}（还有 {d} 天）")
                elif col == COL["rev_level"]:
                    it = _cell(v, C["text_sub"] if v != "—" else C["text_faint"], align_center=True)
                elif col in (COL["rate"], COL["next_plan"]):
                    it = _cell(v, align_center=True)
                else:
                    it = _cell(v)
                    if col == COL["part_name"]:   # 零件名称列宽够，再弹一遍没意义
                        it.setToolTip("")
                it.setData(Qt.ItemDataRole.UserRole, a["process_id"])
                self.tb_parts.setItem(r, col, it)
        table_empty_hint(self.tb_parts,
                         "暂无零件数据　请通过右上角「立即同步」从 Valeo 门户抓取"
                         if not rows else "")
        self.tb_parts.setUpdatesEnabled(True)
        self._set_stat(f"共 {len(rows)} 个零件")
        if rows:
            # 排序 / 刷新后尽量保持原来选中的零件，明细区跟着走。
            # selectRow 会发 itemSelectionChanged，再手动调一次明细就会填两遍：
            # 这里先挡住信号，只在数据确实变了的时候重建明细表。
            prev = getattr(self, "_sel_part", None)
            idx = next((i for i, a in enumerate(rows) if a["part_no"] == prev), 0)
            self._sel_part = rows[idx]["part_no"]
            self.tb_parts.blockSignals(True)
            try:
                self.tb_parts.selectRow(idx)
            finally:
                self.tb_parts.blockSignals(False)
            self._on_part_selected(force=False)
        else:
            self._items_token = None
            self.tb_items.setRowCount(0)
            table_empty_hint(self.tb_items, "在上方零件列表中选择一个零件，查看它的事项明细")
            self.lb_detail.setText("事项明细")

    def select_part(self, part_no: str):
        """时间线点零件：放开会把目标行藏起来的筛选，选中该零件并滚动到可见位置。"""
        target = (part_no or "").strip()
        if not target or not hasattr(self, "ed_search"):
            return
        # 搜索词与阶段筛选会把这行藏起来：先清掉，否则只能落到第一行
        for w in (self.ed_search, self.cb_stage):
            w.blockSignals(True)
        try:
            self.ed_search.setText("")
            self.cb_stage.setCurrentIndex(0)
        finally:
            for w in (self.ed_search, self.cb_stage):
                w.blockSignals(False)
        a = next((x for x in self._summary
                  if (x["part_no"] or "").strip().upper() == target.upper()), None)
        if a is None:
            # 可能是本机库刚同步过、页面还没重建：重建一次再找
            self.refresh()
            a = next((x for x in self._summary
                      if (x["part_no"] or "").strip().upper() == target.upper()), None)
        if a is None:
            # 门户数据里没有这个零件：说清楚，而不是悄悄选中第一行
            self._set_stat(f"门户数据里没有零件 {target}")
            self._light(f"门户数据里没有零件 {target}（可能尚未同步，或该零件没有任何事项），"
                        f"请先同步后再试", "warn")
            return
        if self.ck_open.isChecked() and a["open_total"] <= 0:
            # 已完成的零件被「只看有未完成的零件」筛掉了：自动放开该筛选
            self.ck_open.blockSignals(True)
            self.ck_open.setChecked(False)
            self.ck_open.blockSignals(False)
        self._sel_part = a["part_no"]
        self.refresh()
        for r in range(self.tb_parts.rowCount()):
            it = self.tb_parts.item(r, COL["part_no"])
            if it and it.text().strip().upper() == target.upper():
                self.tb_parts.blockSignals(True)
                try:
                    self.tb_parts.selectRow(r)
                finally:
                    self.tb_parts.blockSignals(False)
                self.tb_parts.scrollToItem(it, QAbstractItemView.ScrollHint.PositionAtCenter)
                self._on_part_selected(force=False)
                break

    def focus_item(self, location: dict):
        """全局搜索定位到零件及其具体事项；找不到事项时仍保留零件定位。"""
        part_no = str(location.get("part_no") or "")
        self.select_part(part_no)
        item_id = str(location.get("item_id") or "")
        if not item_id:
            return
        stage, seq = str(location.get("stage") or ""), str(location.get("seq") or "")
        for row in range(self.tb_items.rowCount()):
            cell = self.tb_items.item(row, 3)
            key = cell.data(Qt.ItemDataRole.UserRole) if cell is not None else None
            if key and tuple(str(x or "") for x in key) == (stage, item_id, seq):
                self.tb_items.selectRow(row)
                self.tb_items.scrollToItem(cell, QAbstractItemView.ScrollHint.PositionAtCenter)
                return
        self._set_stat(f"已定位零件 {part_no}，当前数据中未找到对应事项")

    def _fill_summary(self):
        """按事项汇总：每个事项涉及多少零件、还剩多少没做、最近该什么时候完成。

        数据由 refresh() 一次算好（self._items），这里只做阶段筛选与渲染，
        切换筛选时不再重扫整库。
        """
        stage = self.cb_sum_stage.currentData() if hasattr(self, "cb_sum_stage") else ""
        rows = [a for a in self._items if not stage or a["stage"] == stage]
        self.tb_summ.setUpdatesEnabled(False)
        self.tb_summ.setRowCount(len(rows))
        for r, a in enumerate(rows):
            vals = [a["stage"], a["name"], a["total"], a["done"], a["open"],
                    a["earliest_deadline"] or "—", a["earliest_plan"] or "—"]
            for col, v in enumerate(vals):
                if col == 4:
                    it = _cell(v, C["danger"] if v else C["text_sub"], bold=bool(v), align_center=True)
                elif col in (2, 3):
                    it = _cell(v, align_center=True)
                elif col == 6:
                    it = _cell(v, align_center=True)
                else:
                    it = _cell(v)
                it.setData(Qt.ItemDataRole.UserRole, (a["stage"], a["name"]))
                self.tb_summ.setItem(r, col, it)
        self.tb_summ.setUpdatesEnabled(True)

    def _on_sum_stage_changed(self, _index: int = 0):
        """事项汇总的阶段筛选变了：只重渲染，不重读库。"""
        self._fill_summary()

    def _on_summary_selected(self):
        r = self.tb_summ.currentRow()
        if r < 0:
            return
        it = self.tb_summ.item(r, 1)
        key = it.data(Qt.ItemDataRole.UserRole) if it else None
        if not key:
            return
        stage, name = key
        a = next((x for x in self._items if x["stage"] == stage and x["name"] == name), None)
        if a:
            # 事项名是门户数据：切回纯文本，避免沿用明细标题的富文本格式被当标签解析
            self.lb_detail.setTextFormat(Qt.TextFormat.PlainText)
            self.lb_detail.setText(f"{name}（未完成 {a['open']} 个零件）")

    def export_selected_item(self):
        """导出当前选中事项的零件清单（含未完成数与完成时间）。"""
        if self._export_busy():
            return
        r = self.tb_summ.currentRow()
        if r < 0:
            Msg.info(self, "导出事项清单", "请先在「按事项汇总」里选中一个事项。")
            return
        it = self.tb_summ.item(r, 1)
        key = it.data(Qt.ItemDataRole.UserRole) if it else None
        if not key:
            return
        stage, name = key
        safe = "".join(c for c in name if c not in '\\/:*?"<>|')[:40]
        default = str(self.root / f"{stage}-{safe}_{datetime.now():%Y%m%d}.xlsx")
        path, _ = QFileDialog.getSaveFileName(self, "导出事项清单", default, "Excel 文件 (*.xlsx)")
        if not path:
            return
        keep, scope = self._export_scope()
        self._start_export(path, scope, keep, stage=stage, name=name)

    def _on_item_stage_changed(self, _index: int = 0):
        """明细区的阶段筛选变了：必须重建明细表。"""
        self._on_part_selected()

    def _on_part_selected(self, force: bool = True):
        """选中零件后刷新下方明细表，并同步详情区的统计。

        force=False 时只在「流程 / 数据版本 / 阶段筛选」变了才重建，避免零件表每次
        填充都把明细表填两遍（搜索时每敲一个字符都卡一下）。
        """
        r = self.tb_parts.currentRow()
        if r >= 0 and self.tb_parts.item(r, 1):
            self._sel_part = self.tb_parts.item(r, 1).text()
        if r < 0:
            return
        item = self.tb_parts.item(r, 1)
        pid = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not pid:
            return
        want = self.cb_item_stage.currentData() if hasattr(self, "cb_item_stage") else ""
        token = (pid, self._data_ver, want)
        if not force and token == self._items_token:
            return
        try:
            rows = self.store.items(pid)
            ids = self.store.stage_ids(pid)
        except Exception as exc:                  # noqa: BLE001  读不出来不能停在旧内容
            _read_error("Valeo 门户事项明细", exc)
            self._items_token = None
            self.tb_items.setRowCount(0)
            table_empty_hint(self.tb_items, "事项明细读取失败，请稍后重试或重新同步")
            self.lb_detail.setText("事项明细")
            return
        self._items_token = token
        a = next((x for x in self._summary if x["process_id"] == pid), None)
        name = f"{a['part_no']} {a['part_name']}" if a else ""
        total_n = len(rows)
        if want:
            rows = [it for it in rows if it["stage"] == want]
        # 标题是富文本（带 FDPR 彩色片段）：零件名/阶段等用户数据拼入前先转义
        title = escape(name)
        if want:
            title += f" · {escape(want)}（{len(rows)}/{total_n} 项）"
        else:
            title += f"（{total_n} 项）"
        if a and a.get("supplier_fpdr"):
            title += fdpr_html(a["supplier_fpdr"], self._fdpr_days(a["supplier_fpdr"]),
                               self._fdpr_color(a["supplier_fpdr"]))
        self.lb_detail.setToolTip("供应商 FDPR 为项目经理确认的量产日；逾期天数按今天计算")
        self.lb_detail.setTextFormat(Qt.TextFormat.RichText)
        self.lb_detail.setText(title)
        self.lb_detail.setStyleSheet(
            f"color:{C['text']}; font-size:13px; font-weight:600;")
        self.tb_items.setUpdatesEnabled(False)
        self._filling = True
        self.tb_items.setRowCount(len(rows))
        for i, it in enumerate(rows):
            st = export_mod.status_cn(it["status"])
            color = {"已批准": C["success"], "未提交": C["danger"], "待批准": C["warn"],
                     "已退回": C["danger"], "未开始": C["text_sub"]}.get(st, C["text_sub"])
            if not it["item_id"]:
                color = C["text_faint"]      # 门户里不可点击的事项：淡化，不计入统计
            plan, manual = plan_of(it)
            # O7：计划完成 vs 门户截止的偏差，正数=我方计划晚于门户要求
            dev_text, dev_tip, dev_kind = "—", "缺门户截止日或计划完成时间，算不出偏差", 0
            _d_dead = parse_date(str(it["deadline"] or ""))
            _d_plan = parse_date(str(plan or ""))
            if _d_dead and _d_plan:
                _delta = (_d_plan - _d_dead).days
                dev_text = f"+{_delta}" if _delta > 0 else str(_delta)
                dev_kind = 1 if _delta > 0 else (-1 if _delta < 0 else 0)
                dev_tip = ("我方计划晚于门户截止 %d 天（需说明或压缩计划）" % _delta if _delta > 0
                           else "提前 %d 天" % -_delta if _delta < 0 else "与门户截止同一天")
            vals = [it["stage"], it["seq"], it["name"], st, _fmt_date(it["action_date"]) or "—",
                    _fmt_date(it["deadline"]) or "—", plan or "—", dev_text,
                    it["performed_at"] or "—"]
            for col, v in enumerate(vals):
                if col == DEV_COL:
                    cell = _cell(v, C["danger"] if dev_kind > 0 else
                                 (C["success"] if dev_kind < 0 else C["text_faint"]),
                                 bold=dev_kind > 0)
                    cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    cell.setToolTip(dev_tip)
                elif col == PLAN_COL:
                    pdd = parse_date(str(v))
                    p_over = bool(pdd and pdd < datetime.now().date()
                                  and st not in ("已批准", "未开始", "不适用") and it["item_id"])
                    cell = _cell(v, C["danger"] if p_over else (C["text"] if manual else C["text_sub"]),
                                 bold=manual)
                    cell.setFlags(cell.flags() | Qt.ItemFlag.ItemIsEditable)
                    cell.setToolTip("手动设置（双击可修改，清空后按截止日自动计算）" if manual
                                    else "按截止日自动推算（双击可手动修改）")
                else:
                    overdue = False
                    if col in (5, PLAN_COL) and st not in ("已批准", "未开始", "不适用") and it["item_id"]:
                        dd = parse_date(str(v))
                        overdue = bool(dd and dd < datetime.now().date())
                    cell = _cell(v, color if col == 3 else (C["danger"] if overdue else None),
                                 bold=(col == 3 and st in ("未提交", "已退回") and bool(it["item_id"])))
                    cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if col == 3 and (st in ("未开始", "不适用") or not it["item_id"]):
                        cell.setToolTip("门户中尚未开始或不可点击的事项，不计入完成率和未完成数")
                if col == 3:
                    cell.setData(Qt.ItemDataRole.UserRole, (it["stage"], it["item_id"], it["seq"]))
                self.tb_items.setItem(i, col, cell)
            # 门户链接：优先事项自己的页面，其次按 itemId 拼，最后退回阶段页
            keys = it.keys()
            item_url = ((it["url"] or "").strip() if "url" in keys else "")
            iid = str(it["item_id"] or "")
            if not item_url and iid.isdigit():
                item_url = DELIVERABLE_URL.format(iid=iid)
            stage_url = ""
            sid = ids.get(f"{str(it['stage'] or '').lower()}_id", "")
            if sid:
                stage_url = STAGE_URL.format(sid=sid)
            url = item_url or stage_url
            if url:
                link = _cell("复制链接", C["accent"], align_center=True)
                if item_url:
                    link.setToolTip(f"单击复制「{it['name']}」的门户页面地址，"
                                    f"粘贴到浏览器即可上传该事项的文件：\n{url}")
                else:
                    link.setToolTip(f"该事项没有独立页面地址，复制的是所在阶段页"
                                    f"（{it['stage']}）：\n{url}")
                link.setData(Qt.ItemDataRole.UserRole, url)
            else:
                link = _cell("—", C["text_faint"], align_center=True)
                link.setToolTip("未抓取到该事项的门户地址")
            link.setFlags(link.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.tb_items.setItem(i, LINK_COL, link)
        self._filling = False
        table_empty_hint(self.tb_items, "该零件在此阶段没有事项" if not rows else "")
        self.tb_items.setUpdatesEnabled(True)

    def _copy_process_link(self):
        """复制当前零件的门户流程详情页地址。"""
        pid = self._current_pid()
        if not pid:
            self._set_stat("请先在零件列表中选择一个零件")
            return
        url = DETAIL_URL.format(pid=pid)
        QApplication.clipboard().setText(url)
        self._set_stat(f"已复制流程页地址：{url}")
        btn = self.btn_proc_link
        btn.setText("已复制")
        def restore():
            try:
                btn.setText("复制流程页链接")
            except RuntimeError:
                pass
        QTimer.singleShot(1200, restore)

    def _on_item_clicked(self, row: int, col: int):
        """单击「门户链接」列：把阶段页地址复制到剪贴板。"""
        if col != LINK_COL:
            return
        cell = self.tb_items.item(row, col)
        url = cell.data(Qt.ItemDataRole.UserRole) if cell is not None else ""
        if not url:
            return
        QApplication.clipboard().setText(url)
        self._set_stat(f"已复制门户链接：{url}")
        cell.setText("已复制")
        def restore():
            try:
                cell.setText("复制链接")
            except RuntimeError:      # 表格已重建，控件已销毁
                pass
        QTimer.singleShot(1200, restore)

    def _on_item_edited(self, item):
        """计划完成时间被手动修改：校验日期后写库。"""
        if self._filling or item.column() != PLAN_COL:
            return
        r = item.row()
        key_item = self.tb_items.item(r, 3)
        key = key_item.data(Qt.ItemDataRole.UserRole) if key_item else None
        if not key:
            return
        stage, item_id, seq = key
        raw = item.text().strip()
        if raw in ("", "—"):
            value = ""
        else:
            d = parse_date(raw)              # 支持 2026/12/1、2026-12-01、20261201
            value = d.isoformat() if d else ""
            if not value:
                Msg.info(self, "计划完成时间", "日期格式不正确，请按 2026-12-01 填写；留空表示自动计算。")
                self._on_part_selected()
                return
        pid = self._current_pid()
        if not pid:
            return
        self.store.set_plan_date(pid, stage, item_id, seq, value)
        # 手填值会改变「下一步计划完成」与「按事项汇总」：两处都要跟着刷新
        self._after_data_change()

    def _after_data_change(self):
        """库里的数据被改过（手填计划时间等）：重算汇总并刷新两张表。"""
        self._data_ver += 1
        try:
            snap = export_mod.snapshot(self.store)
            self._summary = export_mod.summarize(self.store, snap)
            self._items = export_mod.summarize_items(self.store, snap)
        except Exception as exc:                  # noqa: BLE001
            _read_error("Valeo 门户事项汇总", exc)
        self._fill_parts()
        self._fill_summary()

    # ---------- UIS 跟踪表（Valeo FDPR） ----------
    def _load_fpdr_cache(self):
        """启动时读回上次导入的 Valeo FDPR，门户同步和软件重启都不会丢。"""
        d, _err = load_json(self.root / FPDR_CACHE, None, label="导入的 Valeo FDPR 记录（_valeo_fpdr.json）")
        if not isinstance(d, dict):
            return
        raw = d.get("map")
        if isinstance(raw, dict):
            self._uis_map = {str(k).strip().upper(): str(v)
                             for k, v in raw.items() if v}
        self._uis_source = str(d.get("source") or "") if isinstance(d, dict) else ""
        self._uis_imported_at = str(d.get("imported_at") or "") if isinstance(d, dict) else ""
        self._uis_path = str(d.get("path") or "") if isinstance(d, dict) else ""

    def _save_fpdr_cache(self):
        try:
            dump_json(self.root / FPDR_CACHE, {
                "source": self._uis_source,
                "path": self._uis_path,
                "imported_at": self._uis_imported_at or datetime.now().isoformat(timespec="seconds"),
                "map": self._uis_map,
            })
        except OSError:
            pass

    def fpdr_source_text(self) -> str:
        """「Valeo FDPR」列的来源说明：文件名 + 导入时间；没导入过就直说。"""
        if not self._uis_map:
            return "尚未导入：Valeo FDPR 列暂无数据"
        when = self._uis_imported_at
        try:
            when = datetime.fromisoformat(when).strftime("%Y-%m-%d %H:%M") if when else ""
        except ValueError:
            pass
        name = self._uis_source or Path(self._uis_path).name
        return f"Valeo FDPR 来源：{name}{f'　导入于 {when}' if when else ''}"

    def _update_uis_hint(self):
        """把来源说明写到筛选行的小字和两处悬停提示上。"""
        text = self.fpdr_source_text()
        lab = getattr(self, "lb_uis_src", None)
        if lab is not None:
            lab.setText(text)
            lab.setVisible(bool(self._uis_map))
            lab.setToolTip(text)
        self.btn_uis_import.setToolTip(
            "导入项目经理的 UIS 跟踪表，把 Valeo FDPR 填进零件表\n" + text)
        self.tb_parts.horizontalHeaderItem(COL["valeo_fpdr"]).setToolTip(
            "来自项目经理的 UIS 跟踪表，按零件号匹配\n" + text)

    def _auto_sync_tick(self):
        """到设定的间隔就自动同步一次。

        只在「已配置账号 + 距上次同步达到间隔天数 + 当前没有在同步」时执行；
        从未同步过的不自动抓，交给用户手动点第一次。
        """
        if getattr(self, "_disposed", False) or getattr(self, "_syncing", False) \
                or not self.cfg.data.configured:
            return
        raw = self._safe_stats().get("last_fetch") or ""
        if not raw or raw == "读取失败":
            return
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
        except ValueError:
            return
        if (datetime.now() - dt).days < self.cfg.data.interval_days:
            return
        self._set_stat("已到同步间隔，正在自动同步…")
        self.start_sync(auto=True)

    def _valeo_fpdr(self, part_no: str) -> str:
        """零件对应的 Valeo FDPR（来自导入的 Excel）；没有就返回「—」。"""
        return self._uis_map.get(str(part_no or "").strip().upper(), "") or "—"

    def _valeo_cell(self, value: str):
        """Valeo FDPR 单元格：原样显示，没有就是「—」。红色在本软件里专表「已过期」。"""
        if not value or value == "—":
            return _cell("—", C["text_faint"], align_center=True)
        return _cell(value, align_center=True)

    def _rebuild_uis_map(self):
        """把 Excel 行转成 {零件号: FDPR}，按零件号与门户数据对应。"""
        m: dict[str, str] = {}
        for r in self._uis_rows:
            key = r.part_no.strip().upper()
            if key:
                m[key] = r.fpdr
        self._uis_map = m

    def open_changes(self):
        """打开只读变更中心，不影响当前零件筛选和同步状态。"""
        from projects_ui.srm_changes_dialog import SrmChangesDialog
        SrmChangesDialog(self.store, self).exec()

    def import_uis_excel(self):
        """选择并读取项目经理发的 UIS 跟踪表，把 Valeo FDPR 填进零件表。

        读 Excel 放后台线程（大表解析会卡界面）；赋值、存缓存、刷新、缺失报告
        都要碰界面和主线程数据，留在完成回调里做。
        """
        w = getattr(self, "_uis_worker", None)
        if w is not None and w.isRunning():
            return
        start = str(Path(self._uis_path).parent) if self._uis_path else str(self.root)
        path, _ = QFileDialog.getOpenFileName(
            self, "导入 UIS 跟踪表", start, "Excel 文件 (*.xlsx *.xlsm)")
        if not path:
            return
        self._uis_path_pending = path
        self.btn_uis_import.setEnabled(False)
        w = Worker(load_uis, path)
        w.done.connect(self._on_uis_loaded, Qt.ConnectionType.QueuedConnection)
        self._uis_worker = w
        w.start()

    def _on_uis_loaded(self, result, err):
        if not alive(self):
            return
        self.btn_uis_import.setEnabled(True)
        path = self._uis_path_pending
        if err is not None:                         # 文件损坏、不是 Excel 等
            Msg.warn(self, "导入失败", f"读取 Excel 出错：\n{_err_text(err)}")
            return
        rows, warn = result
        if not rows:
            Msg.warn(self, "导入失败", warn[0] if warn else "没有读到有效数据行。")
            return
        self._uis_rows = rows
        self._uis_path = path
        self._uis_source = Path(path).name
        self._uis_imported_at = datetime.now().isoformat(timespec="seconds")
        self._rebuild_uis_map()
        self._save_fpdr_cache()          # 存到数据目录，之后同步、重启都不用再导入
        self._update_uis_hint()
        self._fill_parts()
        self._set_stat(f"已导入 {len(rows)} 行，{len(self._uis_map)} 个零件"
                       f"（已保存，同步或重启后仍在）")
        self._report_missing_parts()

    def _report_missing_parts(self):
        """Excel 里有、门户里没有的零件：弹框列出来。"""
        try:
            procs = self.store.processes()
        except Exception as exc:                      # noqa: BLE001
            _read_error("Valeo 门户零件清单", exc)
            return
        if not procs:
            Msg.info(self, "提示", "门户数据还是空的，请先点「立即同步」抓取，再导入 Excel。")
            return
        portal = {str(p["part_no"] or "").strip().upper() for p in procs}
        missing = [r.part_no for r in self._uis_rows
                   if r.part_no.strip().upper() not in portal]
        uniq = list(dict.fromkeys(missing))
        if not uniq:
            return
        if len(uniq) == 1:
            body = f"门户里没有该零件：{uniq[0]}"
        else:
            show = "、".join(uniq[:15])
            more = f"\n…… 共 {len(uniq)} 个" if len(uniq) > 15 else ""
            body = f"门户里没有这些零件：\n{show}{more}"
        Msg.warn(self, "门户里无该零件", body)

    def _current_pid(self) -> str | None:
        r = self.tb_parts.currentRow()
        if r < 0:
            return None
        it = self.tb_parts.item(r, 1)
        return it.data(Qt.ItemDataRole.UserRole) if it else None

    # ---------- 同步 ----------
    def _light(self, text: str, level: str = "error") -> None:
        """不打断操作的轻提示：优先走外壳底部的提示条，没有外壳时退回提示通道。

        level：error / warn / ok，透传给外壳；外壳不接受时退回只传文字。
        """
        win = self.window()
        fn = getattr(win, "show_notice", None)
        if callable(fn):
            try:
                fn(text, level)
                return
            except TypeError:                       # 外壳不支持 level：退回只传文字
                try:
                    fn(text)
                    return
                except Exception:                  # noqa: BLE001
                    pass
            except Exception:                      # noqa: BLE001  外壳已销毁时退回提示通道
                pass
        notify(text)

    def start_sync(self, force_full: bool = False, auto: bool = False,
                   only_parts: set[str] | None = None):
        """启动后台抓取。force_full 忽略缓存全量重抓；auto 表示到点自动发起；
        only_parts 非空时只抓这些零件（「重试失败项」用）。"""
        if getattr(self, "_syncing", False):
            return                       # 同步中主按钮已禁用，重复点击不再改变语义
        d = self.cfg.data
        if not d.configured:
            if auto:
                self._light("门户自动同步已跳过：尚未配置账号或密码，请在「设置」中填写。")
                return
            Msg.info(self, "Valeo 门户", "请先在「设置」里填写门户账号和密码。")
            self.open_settings()
            return
        self._workers = [t for t in self._workers if t.isRunning()]
        if self._workers:
            return
        self._set_stat("正在登录…")
        self.pb.setRange(0, 0)          # 不确定进度：登录、读清单阶段不知道总量
        self.pb.setVisible(True)
        self.lb_pct.setText("")
        self.lb_pct.setVisible(True)
        ev = threading.Event()
        self._sync_ev = ev
        self._syncing = True
        self._sync_auto = bool(auto)
        self.btn_sync.setEnabled(False)
        self.btn_full.setEnabled(False)
        self.btn_cancel.setVisible(True)
        self.btn_cancel.setEnabled(True)
        reuse = {}
        if not force_full:
            try:
                reuse = self.store.signatures()
                # 老版本同步的数据没有事项页地址：补抓一次（只补一次，补完打标记）
                if self.store.get_meta("url_backfill") != "1":
                    for pid in self.store.processes_without_item_url():
                        reuse.pop(pid, None)
            except Exception as exc:              # noqa: BLE001  读不出指纹就当全量抓
                _read_error("Valeo 门户增量同步索引", exc)
                reuse = {}
        w = Worker(self._fetch, d.user, self.cfg.secret(), d.delay_seconds,
                   reuse, d.workers, cancel=ev, only_parts=only_parts)
        w.bind_progress()
        # 回调接绑定方法并显式排队到界面线程：接 lambda/闭包等同直接连接，
        # 回调会留在子线程里改界面
        w.progress.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        w.done.connect(self._on_fetched, Qt.ConnectionType.QueuedConnection)
        w.finished.connect(self._drop_worker, Qt.ConnectionType.QueuedConnection)
        self._workers.append(w)
        w.start()

    def cancel_sync(self):
        """同步中点击「取消同步」：只发取消信号，不改变主按钮的含义。"""
        if not getattr(self, "_syncing", False):
            return
        ev = getattr(self, "_sync_ev", None)
        if ev is not None:
            ev.set()
        self.btn_cancel.setEnabled(False)
        self._set_stat("正在取消…")

    def _drop_worker(self) -> None:
        """后台线程结束后把它从登记表里移除（在主线程执行）。"""
        w = self.sender()
        if isinstance(w, Worker) and w in self._workers:
            self._workers.remove(w)

    @staticmethod
    def _fetch(user, password, delay, reuse=None, workers=3, cancelled=None,
               only_parts=None, progress=None):
        c = ValeoClient(user, password, delay)
        try:
            c.login()
            if progress:
                progress(0, 0, "登录成功，正在读取零件清单…")
            return c.fetch_all(progress=progress, cancelled=cancelled,
                               reuse=reuse, workers=workers, only_parts=only_parts)
        except (LoginExpired, PortalParseError, SyncCancelled):
            raise                                   # 这三种异常的说明本身就是中文
        except Exception as e:                      # noqa: BLE001  网络 / 超时等：一律转成中文原因
            raise PortalSyncError(reason_text(e)) from e

    def _on_progress(self, done, total, current):
        if not total:
            # 阶段提示（登录、读总表），总量未知，进度条保持滚动
            self._set_stat(current)
            self.pb.setRange(0, 0)
            return
        self.pb.setRange(0, total)
        self.pb.setValue(done)
        self.lb_pct.setText(f"{int(done / total * 100)}%")
        self._set_stat(f"{done}/{total}　{current}")

    def _report(self, kind: str, title: str, text: str) -> None:
        """同步结果：手动发起的弹窗，自动发起的走轻提示（不打断用户正在做的事）。"""
        if self._sync_auto:
            level = {"error": "error", "warn": "warn"}.get(kind, "ok")
            self._light(f"{title}：{text.splitlines()[0] if text else ''}", level)
            return
        if kind == "error":
            Msg.error(self, title, text)
        elif kind == "warn":
            Msg.warn(self, title, text)
        else:
            Msg.info(self, title, text)

    def _on_fetched(self, result, err):
        self._syncing = False
        self.btn_sync.setEnabled(True)
        self.btn_full.setEnabled(True)
        self.btn_cancel.setVisible(False)
        self.pb.setVisible(False)
        self.lb_pct.setVisible(False)
        if err is not None:
            # 取消不是失败：不统计、不写库、不给「重新登录」之类的建议
            if isinstance(err, SyncCancelled):
                self._set_stat("已取消同步")
                self._report("info", "已取消同步",
                             "已取消，本次未写入任何数据，本机库保持原样。")
                return
            self._set_stat("同步失败")
            self._report("warn", "同步失败",
                         f"抓取未完成，本次未写入任何数据。\n\n原因：{_err_text(err)}")
            return
        rows = result.rows
        details = result.details
        items = result.items
        skipped = result.skipped
        skipped_ids = set(result.skipped_ids or [])
        errors = list(result.errors or [])
        unconfirmed = list(getattr(result, "unconfirmed", []) or [])
        list_complete = bool(getattr(result, "list_complete", True))
        # 抓取失败的零件不会出现在 details 里，store 会跳过它们（保留上次明细）；
        # 无变化被跳过的零件也不在 details 里，但它们不是失败 —— 必须按名单区分开
        failed = [r.part_no for r in rows
                  if r.process_id not in details and r.process_id not in skipped_ids]
        # 写入是「全有或全无」的：任何一步失败都会整体回滚，原有数据与手填计划时间保持不变
        try:
            pn, inn = self.store.save(rows, details, items)
        except Exception as exc:                      # noqa: BLE001  磁盘满、库被占用、结构变化
            self._set_stat("保存未完成")
            self._report("error", "保存未完成",
                         "抓取到的数据没有写入本地库，原有数据与手填的计划完成时间保持不变。\n\n"
                         f"原因：{_err_text(exc)}\n\n"
                         "可尝试：关闭占用该文件的程序后重新同步；仍失败请查看数据目录下的备份。")
            return
        self._data_ver += 1
        # 门户里已删除的零件：只在「总表完整 + 总表非空 + 没有任何失败」的前提下清理，
        # 否则会把本机库误删。清理结果在下面的提示里告知用户（已进回收站，可恢复）。
        pruned = {"removed": 0, "recoverable": 0}
        if rows and list_complete and not failed and not errors:
            try:
                pruned = self.store.prune_missing([r.process_id for r in rows], root=str(self.root))
            except Exception as exc:                  # noqa: BLE001  清理失败不影响本次同步
                _read_error("门户已删除零件的清理", exc)
        # O6：记住失败零件，顶部出现「重试失败项」；下次成功后自动清空
        try:
            self.store.set_meta("sync_failed", json.dumps(failed) if failed else "")
        except Exception as exc:                  # noqa: BLE001  记录失败不影响同步结果
            _read_error("失败零件清单", exc)
        self._set_stat("")
        self.refresh()
        if not pn and failed:
            self._report("warn", "同步未完成",
                         f"{len(failed)} 个零件全部抓取失败，已保留原有数据。\n\n"
                         + self._why_text(errors)
                         + "\n\n可尝试：点「立即同步」重试；仍失败请把并发数调为 1。")
            return
        # 只有全部成功才标记「事项 URL 已补齐」，否则下次同步会继续补
        if not failed:
            try:
                self.store.set_meta("url_backfill", "1")
            except Exception as exc:                  # noqa: BLE001  打标记失败不影响本次结果
                _read_error("Valeo 门户同步标记", exc)
        msg = f"已同步 {pn} 个零件、{inn} 条事项。"
        if skipped:
            msg += f"\n\n其中 {skipped} 个零件数据没有变化，已跳过明细抓取（沿用上次结果）。"
        if failed:
            msg += (f"\n\n以下 {len(failed)} 个零件本次抓取失败，已保留上次数据：\n"
                    + "、".join(failed[:10]) + ("…" if len(failed) > 10 else ""))
            msg += "\n\n" + self._why_text(errors)
            if any("无权打开" in r or "无权限" in r for _p, r in errors):
                msg += ("\n\n「无权打开」的零件需要门户管理员为该账号开通对应 PQA 流程的权限；"
                        "开通后点「重试失败项」即可补齐，不需要全量重抓。")
            # 失败多于成功，基本是会话或限流问题，直接给可操作的建议
            if len(failed) >= max(1, pn):
                msg += ("\n\n建议：① 重新登录后再同步；"
                        "② 在「设置」里把「同时抓取」调为 1；③ 确认门户能正常打开。")
        if unconfirmed:
            stages = "、".join(sorted({s for _p, s in unconfirmed}))
            msg += (f"\n\n有 {len(unconfirmed)} 个阶段未抓取（{stages}）：门户未提供页面地址，"
                    f"或页面未能确认事项；已保留这些阶段原有的事项，未做清空。")
        if pruned.get("removed"):
            msg += (f"\n\n门户里已删除 {pruned['removed']} 个零件，"
                    f"已从本机库移出并放进回收站（可恢复）。")
        self._report("info", "同步完成", msg)
        self.synced.emit()

    def _update_retry_btn(self) -> None:
        """按库里记录的失败零件更新按钮文字与可见性。"""
        try:
            raw = self.store.get_meta("sync_failed") or ""
            parts = [p for p in json.loads(raw)] if raw else []
        except (ValueError, TypeError):
            parts = []
        n = len(parts)
        self.btn_retry.setVisible(bool(n))
        self.btn_retry.setText(f"重试失败项 ({n})" if n else "重试失败项")

    def _retry_failed(self) -> None:
        """只重新抓取上次失败的零件；节点到期/其它零件保持原样。"""
        try:
            raw = self.store.get_meta("sync_failed") or ""
            parts = set(json.loads(raw)) if raw else set()
        except (ValueError, TypeError):
            parts = set()
        if not parts:
            self._update_retry_btn()
            return
        self.start_sync(only_parts={str(p) for p in parts})

    @staticmethod
    def _why_text(errors: list[tuple[str, str]]) -> str:
        """把失败原因按类型归并，列出各类次数与几个例子。"""
        if not errors:
            return "未能获取具体原因。"
        from collections import Counter
        cnt = Counter(reason for _pn, reason in errors)
        lines = ["失败原因："]
        for reason, n in cnt.most_common(4):
            sample = [p for p, r in errors if r == reason][:3]
            lines.append(f"· {reason}（{n} 个，如：{'、'.join(sample)}）")
        return "\n".join(lines)

    # ---------- 导出 / 设置 ----------
    def export_excel(self):
        if self._export_busy():
            return
        if not self._summary:
            Msg.info(self, "导出", "还没有数据，请先同步。")
            return
        default = str(self.root / f"Valeo_PQA_{datetime.now():%Y%m%d_%H%M}.xlsx")
        path, _ = QFileDialog.getSaveFileName(self, "导出 Excel", default, "Excel 文件 (*.xlsx)")
        if not path:
            return
        keep, scope = self._export_scope()
        if keep is not None and not keep:
            Msg.info(self, "导出", "当前筛选条件下没有零件，请先调整筛选。")
            return
        self._start_export(path, scope, keep)

    def _export_busy(self) -> bool:
        w = getattr(self, "_export_worker", None)
        return w is not None and w.isRunning()

    @staticmethod
    def _export_bg(store_path, path, keep, stage="", name=""):
        """子线程导出：新建独立 Store 连接（主线程的 sqlite 连接不能跨线程用），用完即关。"""
        store = Store(store_path)
        try:
            if stage:
                export_mod.export_item_list(store, stage, name, path, keep=keep)
            else:
                export_mod.export(store, path, keep=keep)
        finally:
            store.close()

    def _start_export(self, path, scope, keep, stage="", name=""):
        """后台导出：两个导出按钮一起禁用防重复，成功/失败弹窗在完成回调里照旧弹。"""
        if self._export_busy():
            return
        self._export_ctx = (path, scope, bool(stage))
        self.btn_export.setEnabled(False)
        self.btn_export_item.setEnabled(False)
        w = Worker(self._export_bg, self.store.path, path, keep, stage, name)
        w.done.connect(self._on_export_done, Qt.ConnectionType.QueuedConnection)
        self._export_worker = w
        w.start()

    def _on_export_done(self, _result, err):
        if not alive(self):
            return
        self.btn_export.setEnabled(True)
        self.btn_export_item.setEnabled(True)
        path, scope, is_item = self._export_ctx or ("", "", False)
        self._export_ctx = None
        if err is not None:
            Msg.warn(self, "导出失败", _err_text(err))
            return
        if is_item:
            Msg.info(self, "导出完成", f"已导出：\n{path}\n\n本表只列该事项未完成的零件。\n{scope}")
        else:
            Msg.info(self, "导出完成", f"已导出到：\n{path}\n\n{scope}")

    def open_settings(self):
        dlg = SrmSettingsDialog(self.cfg, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.refresh()

    def _open_project(self, row, _col=0):
        item = self.tb_parts.item(row, 1)
        if item:
            self.open_project_requested.emit(item.text())

    # ---------- 关窗收尾 ----------
    def _commit_cell_edit(self) -> None:
        """把明细表里正在编辑的单元格写回。

        双击「计划完成」直接改日期时，输入还没按回车就被关窗，委托不会自己提交，
        手填的值就丢了。这里显式提交一次，走与回车相同的校验与写库路径。
        """
        view = getattr(self, "tb_items", None)
        if view is None or view.state() != QAbstractItemView.State.EditingState:
            return
        editor = QApplication.focusWidget()
        if not isinstance(editor, QLineEdit) or not view.isAncestorOf(editor):
            return
        delegate = view.itemDelegate()
        try:
            delegate.commitData.emit(editor)          # 触发 itemChanged → _on_item_edited 写库
            delegate.closeEditor.emit(editor, QAbstractItemDelegate.EndEditHint.NoHint)
        except RuntimeError:                          # 控件已销毁：没什么可提交的
            pass

    def dispose(self):
        """关窗 / 重建窗口前收尾：提交未完成的编辑，停掉定时器与后台抓取。

        与其它页的 dispose 约定一致（外壳拆窗口前逐个调用）。本页要收的东西：
        1）明细表里双击后未按回车的「计划完成时间」；
        2）到点自动同步的定时器（窗口拆了它还在跑就会碰已销毁的控件）；
        3）正在进行的后台抓取（发取消信号，线程本身由 worker 模块统一等待）。
        """
        self._disposed = True
        self._commit_cell_edit()
        timer = getattr(self, "_auto_timer", None)
        if timer is not None:
            try:
                timer.stop()
            except RuntimeError:
                pass
        ev = getattr(self, "_sync_ev", None)
        if ev is not None:
            ev.set()                                  # 让抓取线程尽快收尾，本次不写库
        self._syncing = False
