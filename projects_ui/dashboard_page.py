"""时间线页：顶部 KPI 六块 + 下方时间线（纵轴项目/零件、横轴日期）。

时间线把三类事情放在同一根时间轴上：开发节点、待发货 / 待补资料、手动待办，
一眼能看出每天每个项目要做什么。
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from PySide6.QtCore import QDate, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDateEdit, QDialog, QFrame, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout,
    QWidget,
)

from projects_core.notice import data_error
from projects_core.dashboard import Dashboard, build_dashboard
from projects_core.srm.export import countable, status_cn
from projects_core.srm.store import parse_date, plan_of
from projects_core.database import ProjectDatabase
from projects_core.shipping import ShipStore
from projects_core.todos import TodoStore
from projects_core.version import is_unchanged, stamp_of
from . import msg as Msg
from .theme import C, FONT_DISPLAY, FS
from .timeline_view import Ev, Row, TimelineCanvas


class KpiCard(QFrame):
    clicked = Signal()

    def __init__(self, label: str, value: str = "0", accent: str | None = None, sub: str = ""):
        super().__init__()
        self.setObjectName("card")
        self.setMinimumHeight(88)
        self._clickable = False
        self._label_text = label
        # 有强调色的卡片在左侧加一道 3px 竖条：数字染色不够醒目，
        # 加竖条后六块 KPI 一眼能分出哪两块需要立刻处理
        if accent:
            self.setProperty("tone", "accent" if accent == C["accent"] else "danger")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(2)
        lay.addStretch()
        self.value = QLabel(value)
        # 28px 的大数字用 Display 光学字号（小字号专用字形在大字上会显得过粗）
        self.value.setStyleSheet(
            f"font-family: {FONT_DISPLAY}; font-size: {FS['metric_lg']}px;"
            f" font-weight: 700; letter-spacing: -0.5px;"
            f" border: none; color: {accent or C['text']};")
        self.label = QLabel(label)
        self.label.setStyleSheet(
            f"font-size: 12px; font-weight: 500; letter-spacing: 0.2px;"
            f" color: {C['text_sub']}; border: none;")
        self.sub = QLabel(sub)
        self.sub.setStyleSheet(f"font-size: 11px; color: {C['text_faint']}; border: none;")
        # 「已逾期 18 项 · 7 天内 0 项」在窄窗口下比卡片还宽，允许折两行
        self.sub.setWordWrap(True)
        self.sub.setMinimumWidth(1)
        lay.addWidget(self.value)
        lay.addWidget(self.label)
        lay.addWidget(self.sub)
        lay.addStretch()

    def make_clickable(self):
        self._clickable = True
        # 换成可点卡片的样式名，鼠标悬停时边框会变蓝，提示这里能点
        self.setObjectName("cardClick")
        # 键盘可达：能 Tab 到、读屏能念出名字、Enter/空格触发（见 keyPressEvent）。
        # 焦点边框只能补在卡片本地样式里（全局 cardClick 样式在 theme.py）；
        # danger 竖条是全局 border-left，本地 border 简写会把它冲掉，聚焦时要补回
        focus = f"QFrame#cardClick:focus {{ border: 1px solid {C['accent']};"
        if self.property("tone") == "danger":
            focus += f" border-left: 3px solid {C['danger']};"
        self.setStyleSheet(focus + " }")
        self.style().unpolish(self)
        self.style().polish(self)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(self._label_text)

    def mousePressEvent(self, e):
        if self._clickable:
            self.clicked.emit()
        super().mousePressEvent(e)

    def keyPressEvent(self, e):
        if self._clickable and e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter,
                                            Qt.Key.Key_Space):
            self.clicked.emit()
            e.accept()
            return
        super().keyPressEvent(e)


def _field(row, key: str) -> str:
    """从事项记录里取值：可能是 dict，也可能是 sqlite3.Row（没有 .get）。"""
    try:
        v = row.get(key) if isinstance(row, dict) else row[key]
    except (AttributeError, IndexError, KeyError, TypeError):
        return ""
    return "" if v is None else str(v)


class DayDialog(QDialog):
    """某一天、某个零件的全部事项与待办，一行一条。"""

    def __init__(self, title: str, day: date, evs: list, todos: TodoStore, parent=None):
        super().__init__(parent)
        self.todos = todos
        self.changed = False
        self.setWindowTitle(f"{day:%Y-%m-%d} 事项明细")
        self.setMinimumWidth(600)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 18, 24, 18)
        lay.setSpacing(8)

        head = QLabel(f"{day:%Y 年 %m 月 %d 日}　·　{title}")
        head.setTextFormat(Qt.TextFormat.PlainText)   # 标题含零件名等用户文本，不能当 HTML
        head.setStyleSheet("font-size: 14px; font-weight: 600; border: none;")
        lay.addWidget(head)

        # 逐条展开：门户事项按当天合并前的原始记录列出，待办单独一条
        lines: list[tuple[str, str, str, str]] = []      # (kind, 主文本, 副文本, tid)
        for e in evs:
            if e.tid:
                proj = ""
                t = (e.raw or [None])[0]
                if t is not None and getattr(t, "project_name", ""):
                    proj = f"待办　·　{t.project_name}"
                else:
                    proj = "待办"
                lines.append(("todo", e.text, proj, e.tid))
            else:
                for it in (e.raw or []):
                    sub = "　·　".join(x for x in (_field(it, "stage"),
                                                  status_cn(_field(it, "status"))) if x)
                    lines.append(("item", _field(it, "name") or e.text, sub, ""))

        if not lines:
            empty = QLabel("当天没有事项")
            empty.setStyleSheet(f"color: {C['text_faint']}; border: none; padding: 12px 0;")
            lay.addWidget(empty)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(6)
        for kind, text, sub, tid in lines:
            bl.addWidget(self._row(kind, text, sub, tid))
        bl.addStretch()
        scroll.setWidget(body)
        # 内容少时不留一大块空白：滚动区高度按内容实际高度定
        body.adjustSize()
        content_h = min(430, max(56, body.sizeHint().height()))
        scroll.setFixedHeight(content_h)
        lay.addWidget(scroll)

        bar = QHBoxLayout()
        bar.addStretch()
        btn = QPushButton("关闭")
        btn.clicked.connect(self.reject)
        bar.addWidget(btn)
        lay.addLayout(bar)

        self.resize(640, min(620, content_h + 152))

    def _row(self, kind: str, text: str, sub: str, tid: str) -> QFrame:
        box = QFrame()
        box.setObjectName("card")
        h = QHBoxLayout(box)
        h.setContentsMargins(12, 12, 12, 12)
        h.setSpacing(10)

        dot = QLabel("●")
        dot.setStyleSheet(f"color: {C['warn'] if kind == 'todo' else C['accent']}; border: none;")
        dot.setFixedWidth(12)
        h.addWidget(dot, 0, Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setSpacing(1)
        t = QLabel(text)
        t.setTextFormat(Qt.TextFormat.PlainText)   # 待办/事项文本含 <...> 时按原文显示
        t.setWordWrap(True)
        col.addWidget(t)
        if sub:
            m = QLabel(sub)
            m.setTextFormat(Qt.TextFormat.PlainText)
            m.setStyleSheet(f"color: {C['text_faint']}; font-size: 12px; border: none;")
            col.addWidget(m)
        h.addLayout(col, 1)

        if kind == "todo":
            b = QPushButton("标记完成")
            b.setObjectName("ghost")
            b.clicked.connect(lambda _c=False, i=tid, btn=b, lab=t: self._done(i, btn, lab))
            h.addWidget(b, 0, Qt.AlignmentFlag.AlignTop)
        return box

    def _done(self, tid: str, btn: QPushButton, lab: QLabel):
        t = next((x for x in self.todos.items if x.id == tid), None)
        if t is None or t.done:
            return
        # 用软件自己的消息框：系统的问询框是原生样式，和其他对话框不一致
        if not Msg.ask(self, "完成待办", f"确认将该待办标记为已完成？\n\n{t.text}", yes="标记完成"):
            return
        self.todos.toggle(tid)
        self.changed = True
        # 不强制关闭：当天多条待办可一条条处理完再关。这一行就地变成已完成样子，
        # 调用方在对话框关闭后靠 changed 刷新（_show_day 不看 accept/reject 结果）
        btn.setText("已完成")
        btn.setEnabled(False)
        font = lab.font()
        font.setStrikeOut(True)
        lab.setFont(font)
        lab.setStyleSheet(f"color: {C['text_faint']}; border: none;")


class TodoDialog(QDialog):
    """新增手动待办：选项目、选零件、写内容、定日期。

    项目下拉末尾带「＋ 新建项目」，用于门户数据尚未更新、项目库里还没有的情况。
    """

    NEW_PROJECT = -1

    def __init__(self, projects: list[tuple], parent=None, archiver=None,
                 parts_pool: list[dict] | None = None,
                 pool_errors: list[str] | None = None):
        super().__init__(parent)
        self.archiver = archiver
        self.new_project_id = None      # 弹窗内新建过项目时记下 id，取消待办也要通知刷新
        self.parts_pool = list(parts_pool or [])
        self.pool_errors = list(pool_errors or [])
        self.parts_of: dict[int | None, list[str]] = {}
        self.setWindowTitle("添加待办")
        self.setMinimumWidth(460)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 18)
        lay.setSpacing(10)

        lay.addWidget(QLabel("关联项目"))
        self.cb_project = QComboBox()
        self.cb_project.setAccessibleName("关联项目")
        self.cb_project.setToolTip("待办所属项目；不关联项目时排在时间线最上方的独立行")
        self.cb_project.addItem("未关联项目", None)
        for row in projects:
            pid, label = row[0], row[1]
            parts = list(row[2]) if len(row) > 2 else []
            self.cb_project.addItem(label, pid)
            self.parts_of[pid] = parts
        self.cb_project.addItem("＋ 新建项目…", self.NEW_PROJECT)
        lay.addWidget(self.cb_project)

        lay.addWidget(QLabel("关联零件"))
        self.cb_part = QComboBox()
        self.cb_part.setToolTip("不指定零件时，该待办会显示在关联项目的所有零件行上")
        lay.addWidget(self.cb_part)

        lay.addWidget(QLabel("待办内容 *"))
        self.ed_text = QLineEdit()
        self.ed_text.setPlaceholderText("如：催供应商寄 T0 样件")
        self.ed_text.textChanged.connect(self._sync_ok)
        lay.addWidget(self.ed_text)

        lay.addWidget(QLabel("计划完成日期"))
        self.ed_due = QDateEdit()
        self.ed_due.setCalendarPopup(True)
        self.ed_due.setDisplayFormat("yyyy-MM-dd")
        self.ed_due.setDate(QDate.currentDate().addDays(3))
        lay.addWidget(self.ed_due)

        # 与新建项目 / 发货 / 设置对话框统一：取消在左、主按钮在右
        row = QHBoxLayout()
        self.hint = QLabel("请填写待办内容")
        self.hint.setStyleSheet(f"font-size: 12px; color: {C['text_faint']}; border: none;")
        row.addWidget(self.hint)
        row.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        self.btn_ok = QPushButton("添加")
        self.btn_ok.setObjectName("accent")
        self.btn_ok.setDefault(True)
        self.btn_ok.clicked.connect(self._ok)
        row.addWidget(cancel)
        row.addWidget(self.btn_ok)
        lay.addLayout(row)

        self.cb_project.currentIndexChanged.connect(self._on_project)
        self._on_project()
        self._sync_ok()

    def _on_project(self, *_):
        pid = self.cb_project.currentData()
        if pid == self.NEW_PROJECT:
            self._new_project()
            return
        self.cb_part.clear()
        self.cb_part.addItem("全部零件" if pid is not None else "—", "")
        for pn in self.parts_of.get(pid, []):
            self.cb_part.addItem(pn, pn)
        self.cb_part.setEnabled(pid is not None)

    def _new_project(self):
        """下拉里选「新建项目」：开新建对话框，建好后回填并选中。"""
        if self.archiver is None:
            self.cb_project.setCurrentIndex(0)
            Msg.warn(self, "无法新建项目", "当前窗口未接入项目管理模块，请到「项目库」页新建。")
            return
        from projects_ui.main_window import NewProjectDialog

        def _save(fields, parts, milestones):
            return self.archiver.create_project(
                fields["name"], project_no=fields["project_no"], code=fields["code"],
                plant=fields["plant"], customer=fields["customer"],
                status=fields.get("status", "在研"),
                parts=parts, milestones=milestones,
                mold_supplier=fields["mold_supplier"], mold_po=fields["mold_po"],
                mold_isr=fields["mold_isr"])

        # 零件候选从项目库 + 门户合并得到：不传的话「从门户选择」永远是空的
        dlg = NewProjectDialog(self, parts_pool=self.parts_pool,
                               pool_errors=self.pool_errors, save=_save)
        if dlg.exec() != QDialog.DialogCode.Accepted or dlg.saved_project is None:
            self.cb_project.setCurrentIndex(0)
            return
        p = dlg.saved_project
        parts = [x.part_no for x in (p.parts or []) if getattr(x, "part_no", "")]
        self.parts_of[p.id] = parts
        self.cb_project.insertItem(self.cb_project.count() - 1,
                                   p.display_name, p.id)
        self.cb_project.setCurrentIndex(self.cb_project.count() - 2)
        self.new_project_id = p.id

    def _sync_ok(self):
        """没填内容时按钮置灰，并在左侧说明原因（原来点了没反应，用户不知道为什么）。"""
        has = bool(self.ed_text.text().strip())
        self.btn_ok.setEnabled(has)
        self.hint.setVisible(not has)

    def _ok(self):
        if not self.ed_text.text().strip():
            self.ed_text.setFocus()
            Msg.info(self, "添加待办", "请填写待办内容。")
            return
        self.accept()

    def values(self) -> tuple[int | None, str, str, str, str]:
        pid = self.cb_project.currentData()
        pname = self.cb_project.currentText() if pid is not None else ""
        return (pid, pname, self.ed_text.text().strip(),
                self.ed_due.date().toString("yyyy-MM-dd"),
                self.cb_part.currentData() or "")


class DashboardPage(QWidget):
    open_project_requested = Signal(int)
    open_shipping_requested = Signal(str)
    open_part_requested = Signal(str)
    projects_changed = Signal()

    def __init__(self, db: ProjectDatabase, root: Path, todo_store: TodoStore | None = None):
        super().__init__()
        self.db = db
        self.root = Path(root)
        self.todos = todo_store or TodoStore(self.root)
        self.ship_store: ShipStore | None = None
        self.srm_store = None
        self._srm_stamp = None
        self._srm_cache = (0, 0)
        self._dash: Dashboard | None = None
        self._build_ui()

    def set_ship_store(self, store: ShipStore):
        self.ship_store = store

    def set_srm_store(self, store):
        self.srm_store = store

    # ---------------------------------------------------------------- 门户统计
    def _srm_stats(self) -> tuple[int, int, int]:
        """统计门户未完成事项：(未完成数, 7 天内应完成数, 已逾期数)。

        逾期事项的计划完成时间已早于今天，不能再算进「7 天内应完成」——
        那样卡片上会写「7 天内应完成 18 项」，实际这 18 项早就过期了。
        """
        if self.srm_store is None:
            return 0, 0, 0
        try:
            stamp = (self.srm_store.get_meta("last_fetch", ""), self.srm_store.conn.total_changes)
            if self._srm_stamp != stamp:
                from projects_core.srm import export as srm_export
                from projects_core.srm.store import plan_of
                summary = srm_export.summarize(self.srm_store)
                open_n = sum(a["open_total"] for a in summary)
                today = date.today().toordinal()
                limit = today + 7
                soon = late = 0
                for a in summary:
                    for it in self.srm_store.items(a["process_id"]):
                        if not srm_export.countable(it) or it["status"] == "APPROVED":
                            continue
                        plan = plan_of(it)[0]
                        if plan:
                            try:
                                ord_plan = date.fromisoformat(plan).toordinal()
                                if ord_plan < today:
                                    late += 1
                                elif ord_plan <= limit:
                                    soon += 1
                            except ValueError:
                                pass
                self._srm_stamp = stamp
                self._srm_cache = (open_n, soon, late)
            return self._srm_cache
        except Exception as exc:
            data_error("Valeo 门户事项", exc)
            return 0, 0, 0

    # ---------------------------------------------------------------- 界面
    def _build_ui(self):
        """驾驶舱骨架：六块 KPI、工具栏、时间线画布。"""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 12)
        layout.setSpacing(0)

        bar = QHBoxLayout()
        bar.setContentsMargins(16, 12, 16, 12)
        self.date_label = QLabel("")
        self.date_label.setStyleSheet(f"font-size: 13px; color: {C['text_sub']}; border: none;")
        bar.addWidget(self.date_label)
        bar.addStretch()
        layout.addLayout(bar)

        kpi_row = QHBoxLayout()
        kpi_row.setContentsMargins(16, 0, 16, 10)
        kpi_row.setSpacing(10)
        self.k_active = KpiCard("进行中项目", accent=C["accent"])
        self.k_overdue = KpiCard("节点逾期", accent=C["danger"])
        self.k_due14 = KpiCard("14 天内到期")
        self.k_ship = KpiCard("待发货")
        self.k_todo = KpiCard("待办事项")
        self.k_srm = KpiCard("门户未完成", accent=C["danger"])
        self.k_srm.make_clickable()
        for w in (self.k_active, self.k_overdue, self.k_due14, self.k_ship, self.k_todo, self.k_srm):
            kpi_row.addWidget(w, 1)
        layout.addLayout(kpi_row)

        # 工具条
        tools = QHBoxLayout()
        tools.setContentsMargins(16, 0, 16, 10)
        tools.setSpacing(8)
        self.btn_add = QPushButton("＋ 添加待办")
        self.btn_add.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_add.clicked.connect(self._add_todo)
        tools.addWidget(self.btn_add)

        self.ck_all = QCheckBox("显示全部零件")
        self.ck_all.stateChanged.connect(lambda *_: self._redraw())
        tools.addWidget(self.ck_all)

        tools.addStretch()
        self.lb_range = QLabel("")
        self.lb_range.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        tools.addWidget(self.lb_range)

        self.legend = QLabel("▸ 逾期　● 事项与待办（点击圆点看明细）")
        self.legend.setStyleSheet(f"font-size: 12px; color: {C['text_faint']};")
        # 窄窗口下只把文字缩短，不要整块隐藏：隐藏后圆点的颜色和三角形就没有任何解释
        self.legend.setToolTip("▸ 已逾期的事项（集中标在最左侧）　● 计划完成的事项与待办，点击圆点看当天明细")
        tools.addWidget(self.legend)
        layout.addLayout(tools)

        card = QFrame()
        card.setObjectName("card")
        # 纵向 Expanding：时间线要铺满整页，零件只有两三行时下面不能留半屏空白。
        # 行多时画布最小高度会超过视口，滚动区内部出滚动条，同样不会顶出窗口
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(0, 0, 0, 0)
        self.canvas = TimelineCanvas()
        self.canvas.part_clicked.connect(self.open_part_requested.emit)
        self.canvas.day_clicked.connect(self._show_day)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        scroll.setWidget(self.canvas)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        cl.addWidget(scroll)
        layout.addWidget(card, 1)

    # ---------------------------------------------------------------- 数据
    version = None
    _stamp = None
    _n_parts = 0
    _n_over = 0
    _n_due = 0

    def refresh(self, force: bool = False):
        """按版本号判断是否需要重算 KPI 与时间线。"""
        if self.ship_store is None:
            return
        today = date.today()
        # 计划完成时间可在门户页手改，所以指纹取数据库变更数而不是同步时间
        srm_stamp = (self.srm_store.conn.total_changes if self.srm_store is not None else 0)
        todo_stamp = self._todo_fingerprint()
        if not force and is_unchanged(self.version, self._stamp, today, srm_stamp, todo_stamp):
            return
        self._stamp = stamp_of(self.version, today, srm_stamp, todo_stamp)

        ships = self.ship_store.list()["items"]
        dash = build_dashboard(self.db.list_projects(), ships)
        self._dash = dash
        k = dash.kpi
        self.date_label.setText(
            f"{date.today():%Y 年 %m 月 %d 日}　·　{'一二三四五六日'[date.today().weekday()]}")
        self.k_active.value.setText(str(k["active"]))
        self.k_overdue.value.setText(str(k["overdue"]))
        self.k_due14.value.setText(str(k["due14"]))
        self.k_due14.sub.setText(f'未完成节点 {k["milestones_open"]}')
        self.k_ship.value.setText(str(k["ship_pending"]))
        self.k_todo.value.setText(str(len(self.todos.open_items()) + k["todo"]))
        self.k_todo.sub.setText(f'手动 {len(self.todos.open_items())} · 自动 {k["todo"]}')
        srm_open, srm_soon, srm_late = self._srm_stats()
        self.k_srm.value.setText(str(srm_open) if self.srm_store is not None else "—")
        if self.srm_store is None:
            self.k_srm.sub.setText("未接入门户数据")
        elif srm_late:
            self.k_srm.sub.setText(f"已逾期 {srm_late} 项 · 7 天内 {srm_soon} 项")
        else:
            self.k_srm.sub.setText(f"7 天内应完成 {srm_soon} 项")
        self._redraw()

    def _todo_fingerprint(self) -> tuple:
        """待办的内容指纹：改文字、改日期、改完成状态都算变化。

        只取条目数时，条目数不变就不刷新，时间线上仍是旧文字、旧日期。
        """
        return tuple(sorted(
            (str(t.id), t.text or "", t.due or "", bool(t.done),
             t.project_id if t.project_id is not None else -1, t.part_no or "")
            for t in self.todos.items))

    def _redraw(self):
        """按 SRM 门户的未完成事项重画时间线。"""
        today = date.today()
        end = today + timedelta(days=30)
        daily_end = today + timedelta(days=6 - today.weekday() + 7)
        self.lb_range.setText(f"范围：{today:%Y-%m-%d} 起 30 天")

        rows: list[Row] = []

        # 自建待办：关联了项目的，挂到该项目对应零件那一行上；
        # 未关联项目的才单独列一行。先把待办按零件号归拢。
        todos = [t for t in self.todos.items if not t.done]
        todo_by_part: dict[str, list] = {}
        orphans: list = []
        for t in todos:
            pn = (t.part_no or "").strip()
            if pn:                                  # 指定了零件：只挂这一行
                todo_by_part.setdefault(pn, []).append(t)
                continue
            if t.project_id is not None:            # 未指定零件：项目下所有零件都挂
                proj = self.db.get_project(t.project_id)
                names = [x for x in (proj.part_nos if proj else []) if x]
                if names:
                    for x in names:
                        todo_by_part.setdefault(x.strip(), []).append(t)
                    continue
            orphans.append(t)

        if self.srm_store is not None:
            procs = {p["process_id"]: p for p in self.srm_store.processes()}
            agg: dict[str, dict] = {}
            for it in self.srm_store.items():
                if not countable(it):
                    continue
                if (it["status"] or "").strip().upper() == "APPROVED":
                    continue
                plan, _manual = plan_of(it, today)
                d = parse_date(plan) if plan else None
                if d is None:
                    continue
                a = agg.setdefault(it["process_id"],
                                   {"overdue": 0, "days": {}, "open": 0, "odates": [],
                                    "later": 0})
                a["open"] += 1
                if d < today:
                    a["overdue"] += 1
                    a["odates"].append(d)
                elif d <= end:
                    a["days"].setdefault(d, []).append(it)
                else:
                    a["later"] += 1

            show_all = self.ck_all.isChecked()
            for pid, p in procs.items():
                a = agg.get(pid)
                has_todo = bool(todo_by_part.get((p["part_no"] or "").strip()))
                if a is None and not show_all and not has_todo:
                    continue
                a = a or {"overdue": 0, "days": {}, "open": 0, "odates": [], "later": 0}
                evs = []
                for d, its in sorted(a["days"].items()):
                    its.sort(key=lambda x: (x["stage"], x["seq"] or ""))
                    f = its[0]
                    evs.append(Ev(day=d, text=f["name"], stage=f["stage"],
                                  status=status_cn(f["status"]), count=len(its),
                                  raw=[dict(x) for x in its]))
                part = (p["part_no"] or "").strip()
                name = (p["part_name"] or p["part_desc"] or "").strip()
                label = f"{part} · {name}" if name else part
                sub = f"未完成 {a['open']}"
                if a["later"]:
                    sub += f"　·　期后 {a['later']}"
                sub += f"　·　{p['project'] or '—'}"
                mine = todo_by_part.pop(part, [])
                later_todo = 0
                for t in mine:
                    d = t.due_date or today
                    evs.append(Ev(day=max(d, today), text=t.text, tid=t.id, raw=[t]))
                    if d < today:
                        a["overdue"] += 1
                        a["odates"].append(d)
                    elif d > end:      # 30 天外画不出来，与 SRM 事项一样在行里标注期后数
                        later_todo += 1
                if mine:
                    evs.sort(key=lambda e: e.day)
                    sub += f"　·　待办 {len(mine)}"
                    if later_todo:
                        sub += f"（期后 {later_todo}）"
                od = max(a["odates"]) if a["odates"] else None
                rows.append(Row(label=label, sub=sub, part_no=part, events=evs,
                                overdue_n=a["overdue"], open_total=a["open"],
                                overdue_last=f"{od:%m-%d}" if od else ""))

            def key(r: Row):
                first = min((e.day for e in r.events if not e.tid), default=date.max)
                return (0 if r.overdue_n else 1, first, -r.overdue_n, r.label)
            rows = sorted(rows, key=key)

        # 没落到任何零件行上的待办：
        # 有关联零件号但该零件不在门户里的，按零件号各自建一行（否则用户看不出是哪个零件）；
        # 完全没关联项目的才汇总成一行。
        extra: list[Row] = []
        for pn, ts in todo_by_part.items():
            uniq = list({t.id: t for t in ts}.values())
            if not uniq:
                continue
            evs, over, later_todo = [], 0, 0
            for t in uniq:
                d = t.due_date or today
                evs.append(Ev(day=max(d, today), text=t.text, tid=t.id, raw=[t]))
                if d < today:
                    over += 1
                elif d > end:
                    later_todo += 1
            evs.sort(key=lambda e: e.day)
            sub = f"待办 {len(uniq)} 项" + (f"（期后 {later_todo}）" if later_todo else "")
            extra.append(Row(label=pn, sub=sub, part_no=pn, events=evs,
                             overdue_n=over, open_total=0,
                             overdue_last=f"{max((t.due_date for t in uniq if t.due_date), default=today):%m-%d}"))
        if orphans:
            evs = []
            late: list[date] = []
            later_todo = 0
            for t in orphans:
                d = t.due_date or today
                evs.append(Ev(day=max(d, today), text=t.text, tid=t.id, raw=[t]))
                if d < today:
                    late.append(d)
                elif d > end:
                    later_todo += 1
            evs.sort(key=lambda e: e.day)
            # 未关联项目的待办同样要标出逾期，否则逾期的事在这一行上看不出来
            sub = f"{len(orphans)} 项未完成" + (f"（期后 {later_todo}）" if later_todo else "")
            extra.append(Row(label="未关联项目的待办", sub=sub,
                             events=evs, overdue_n=len(late),
                             overdue_last=f"{max(late):%m-%d}" if late else ""))
        rows = extra + rows

        self.canvas.set_data(rows, today, end, daily_end)
        self._n_parts = len([r for r in rows if r.part_no])
        self._n_over = sum(r.overdue_n for r in rows if r.part_no)
        # 期内时间点只数 30 天内真正画出来的（与 TimelineCanvas 的绘制范围一致）：
        # 期后待办的事件也在 events 里，全数进去会把「期内」虚报
        self._n_due = sum(1 for r in rows if r.part_no
                          for e in r.events if today <= e.day <= end)
        self._update_range_text()

    # ---------------------------------------------------------------- 待办
    def _project_choices(self) -> list[tuple]:
        """[(项目 id, 显示名, [零件号...])]，供待办弹窗联动零件下拉。"""
        out: list[tuple] = []
        for p in self.db.list_projects():
            if p.status == "未登记":
                continue
            parts = " / ".join(p.part_nos)
            out.append((p.id, f"{p.display_name}{('　' + parts) if parts else ''}",
                        list(p.part_nos)))
        return out

    def _add_todo(self):
        from projects_core.archiver import Archiver
        from .part_pick import collect_parts
        errors: list[str] = []
        pool = collect_parts(self.db, self.srm_store, errors)
        dlg = TodoDialog(self._project_choices(), parent=self,
                         archiver=Archiver(self.db, self.root),
                         parts_pool=pool, pool_errors=errors)
        accepted = dlg.exec() == QDialog.DialogCode.Accepted
        # 弹窗里新建的项目已经落盘：即使用户随后取消添加待办，项目库也要刷新，
        # 否则切过去看不到新项目（shell 收到信号后 bump 版本号并刷新项目页）
        if getattr(dlg, "new_project_id", None):
            self.projects_changed.emit()
            self.refresh(force=True)
        if not accepted:
            return
        pid, pname, text, due, part_no = dlg.values()
        self.todos.add(text, project_id=pid, project_name=pname if pid else "",
                       due=due, part_no=part_no)
        self.refresh(force=True)

    def _show_day(self, payload):
        """点时间线上的日期点：列出当天该零件的全部事项与待办。"""
        title, part_no, day, evs = payload
        dlg = DayDialog(title, day, evs, self.todos, self)
        dlg.exec()
        if dlg.changed:
            self.refresh(force=True)

    def _update_range_text(self):
        today = date.today()
        if self.width() >= 1180:
            self.lb_range.setText(
                f"范围：{today:%Y-%m-%d} 起 30 天　·　{self._n_parts} 个零件"
                f"　·　逾期 {self._n_over} 项　·　期内 {self._n_due} 个时间点")
        else:
            self.lb_range.setText(f"30 天　·　{self._n_parts} 个零件　·　逾期 {self._n_over} 项")
        # 图例始终可见，窄窗口只换短文字（完整说明放在悬停提示里）
        if self.width() >= 1180:
            self.legend.setText("▸ 逾期　● 事项与待办（点击圆点看明细）")
        else:
            self.legend.setText("▸ 逾期　● 事项")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_n_parts"):
            self._update_range_text()
        self.canvas.update()

    # ---------------------------------------------------------------- 收尾
    def dispose(self):
        """关窗 / 重建窗口前释放时间线占用的资源。

        时间线没有「输入到一半」的内容（待办在弹窗里点「添加」才落盘），
        所以这里只做释放：清掉画布上的行与统计缓存，避免旧对象继续被持有。
        可重复调用：关窗与切换外观重建两条路径都会调到这里。
        """
        canvas = getattr(self, "canvas", None)
        if canvas is not None:
            try:
                canvas.rows = []
                canvas._rects = []
                canvas._hover = None
                canvas.update()
            except RuntimeError:      # 控件已销毁
                pass
        self._dash = None
        self._srm_stamp = None
        self._srm_cache = (0, 0)
