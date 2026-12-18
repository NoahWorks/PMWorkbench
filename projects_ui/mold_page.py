"""独立模具开发页：KPI、完成时间轴、台账与启动单 / 邮件快照留档。"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from projects_core.molds import (
    MoldStore, STATUS_ARCHIVED, STATUS_COMPLETED, STATUS_DEVELOPING,
    STATUS_DUE_SOON, STATUS_OVERDUE, STATUSES,
)
from . import msg as Msg
from .theme import C, FONT_DISPLAY, FS, SP
from .widgets import (
    DateInput, DirtyAwareDialog, human_size, maybe_tip, style_table, table_empty_hint,
)

COLUMNS = (
    ("status", "状态", 86), ("mold_no", "模具编号", 120),
    ("mold_name", "模具名称", 140), ("project_name", "关联项目", 160),
    ("part", "零件", 170), ("supplier", "供应商", 130),
    ("start_date", "启动日期", 98), ("planned_date", "计划完成", 98),
    ("actual_date", "实际完成", 98), ("t0_date", "T0日期", 98),
    ("snapshots", "留档", 54), ("remark", "备注", 160),
)


def _status_color(status: str) -> str:
    return {
        STATUS_ARCHIVED: C["text_faint"], STATUS_COMPLETED: C["success"],
        STATUS_OVERDUE: C["danger"], STATUS_DUE_SOON: C["warn"],
        STATUS_DEVELOPING: C["accent"],
    }.get(status, C["text"])


def _cell(text="", color=None, bold=False) -> QTableWidgetItem:
    item = QTableWidgetItem(str(text or "—"))
    if color:
        item.setForeground(QColor(color))
    if bold:
        font = item.font()
        font.setWeight(QFont.Weight.DemiBold)
        item.setFont(font)
    maybe_tip(item, str(text or ""))
    return item


class _KpiCard(QFrame):
    def __init__(self, label: str, color: str | None = None, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        self.setMinimumHeight(82)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(2)
        self.value = QLabel("0")
        self.value.setStyleSheet(
            f"font-family: {FONT_DISPLAY}; font-size: {FS['metric_lg']}px;"
            f"font-weight: 700; color: {color or C['text']}; border: none;")
        self.label = QLabel(label)
        self.label.setStyleSheet(
            f"font-size: {FS['caption']}px; color: {C['text_sub']}; border: none;")
        lay.addStretch()
        lay.addWidget(self.value)
        lay.addWidget(self.label)
        lay.addStretch()


class MoldTimeline(QWidget):
    """每个点表示一个模具的实际完成日（已完成）或计划完成日（其余）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(126)
        self.setMouseTracking(True)
        self._points: list[tuple[QRectF, str]] = []

    def set_data(self, records: list[dict]):
        self.records = [r for r in records if not r.get("archived")]
        self.update()

    def paintEvent(self, _event):  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor(C["card"]))
        painter.setPen(QColor(C["text"]))
        font = painter.font()
        font.setPixelSize(FS["subtitle"])
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.drawText(QRectF(14, 7, self.width() - 28, 22),
                         Qt.AlignmentFlag.AlignLeft, "模具完成时间轴")
        painter.setPen(QColor(C["text_faint"]))
        font.setPixelSize(FS["micro"])
        font.setWeight(QFont.Weight.Normal)
        painter.setFont(font)
        painter.drawText(QRectF(150, 9, self.width() - 164, 20),
                         Qt.AlignmentFlag.AlignRight,
                         "● 计划 / 实际完成　红色为已延误　｜ 今天")
        dated = [r for r in getattr(self, "records", [])
                 if r.get("actual_date") or r.get("planned_date")]
        self._points = []
        if not dated:
            painter.setPen(QColor(C["text_faint"]))
            painter.drawText(QRectF(16, 40, self.width() - 32, self.height() - 48),
                             int(Qt.AlignmentFlag.AlignCenter) | int(Qt.TextFlag.TextWordWrap),
                             "暂无完成日期。新建模具并填写计划完成或实际完成日期后，会在这里显示圆点。")
            painter.end()
            return
        today = date.today()
        days = [date.fromisoformat(r.get("actual_date") or r["planned_date"]) for r in dated]
        start = min(today - timedelta(days=7), min(days) - timedelta(days=3))
        end = max(today + timedelta(days=14), max(days) + timedelta(days=3))
        left, right = 28.0, max(80.0, self.width() - 28.0)
        axis_y = max(76.0, self.height() - 30.0)

        def x_of(day: date) -> float:
            return left + (right - left) * (day - start).days / max(1, (end - start).days)

        painter.setPen(QPen(QColor(C["border_strong"]), 1))
        painter.drawLine(QPointF(left, axis_y), QPointF(right, axis_y))
        font.setPixelSize(FS["micro"])
        painter.setFont(font)
        for day, align in ((start, Qt.AlignmentFlag.AlignLeft),
                           (end, Qt.AlignmentFlag.AlignRight)):
            x = x_of(day)
            painter.setPen(QPen(QColor(C["border_soft"]), 1))
            painter.drawLine(QPointF(x, 42), QPointF(x, axis_y + 5))
            painter.setPen(QColor(C["text_faint"]))
            rect = QRectF(x - 60 if align == Qt.AlignmentFlag.AlignRight else x,
                          axis_y + 8, 60, 18)
            painter.drawText(rect, align, day.isoformat())

        today_x = x_of(today)
        painter.setPen(QPen(QColor(C["danger"]), 1.6))
        painter.drawLine(QPointF(today_x, 35), QPointF(today_x, axis_y + 5))
        painter.drawText(QRectF(today_x - 45, 32, 90, 16),
                         Qt.AlignmentFlag.AlignHCenter, f"今天 {today:%m-%d}")

        lanes: dict[date, int] = {}
        for record in sorted(dated, key=lambda r: r.get("actual_date") or r["planned_date"]):
            day = date.fromisoformat(record.get("actual_date") or record["planned_date"])
            lane = lanes.get(day, 0)
            lanes[day] = lane + 1
            x = x_of(day)
            y = 54 + (lane % 3) * 12
            # 同一天超过 3 个时横向稍微错开，仍能看清每一个点。
            x += (lane // 3) * 5
            status = record["status"]
            color = QColor(_status_color(status))
            radius = 5.5 if status == STATUS_OVERDUE else 4.5
            painter.setPen(QPen(color, 1.5))
            painter.setBrush(color)
            painter.drawEllipse(QPointF(x, y), radius, radius)
            if status == STATUS_OVERDUE:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(QPointF(x, y), radius + 3, radius + 3)
            kind = "实际完成" if record.get("actual_date") else "计划完成"
            name = record.get("mold_no") or record.get("mold_name") or record["id"]
            tip = (f"{name}　{record.get('mold_name', '')}\n{kind}：{day.isoformat()}\n"
                   f"状态：{status}\n供应商：{record.get('supplier') or '未填写'}")
            self._points.append((QRectF(x - 9, y - 9, 18, 18), tip))
        painter.end()

    def mouseMoveEvent(self, event):  # noqa: N802
        for rect, tip in self._points:
            if rect.contains(event.position()):
                self.setToolTip(tip)
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                break
        else:
            self.setToolTip("")
            self.unsetCursor()
        super().mouseMoveEvent(event)


class MoldDialog(DirtyAwareDialog):
    """新建 / 编辑模具；项目与零件只是显示关联，不写项目库。"""

    def __init__(self, store: MoldStore, db, record: dict | None = None, parent=None):
        super().__init__(parent)
        self.store, self.db, self.record = store, db, record
        self.saved: dict | None = None
        self.setWindowTitle("编辑模具" if record else "新建模具")
        self.setModal(True)
        self.setMinimumSize(680, 590)
        self.resize(760, 650)
        self._projects = db.list_projects() if db is not None else []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 18, 24, 18)
        outer.setSpacing(12)
        title = QLabel(self.windowTitle())
        title.setStyleSheet(f"font-size: {FS['title']}px; font-weight: 600; border: none;")
        outer.addWidget(title)
        hint = QLabel("启动日期 = 向供应商发出启动单当天；填写实际完成且 T0 留空时，T0 自动取实际完成日。")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"font-size: {FS['caption']}px; color: {C['text_sub']}; border: none;")
        outer.addWidget(hint)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(9)
        self.edits: dict[str, QLineEdit] = {}
        self.project = QComboBox()
        self.project.setEditable(True)
        self.project.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.project.addItem("", "")
        for project in self._projects:
            self.project.addItem(project.display_name, str(project.id))
        self.project.lineEdit().setPlaceholderText("可选；仅作显示关联，不修改项目库")
        form.addRow("关联项目", self.project)

        self.part_no = QComboBox()
        self.part_no.setEditable(True)
        self.part_no.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        form.addRow("零件号", self.part_no)
        self._add_line(form, "part_name", "零件名称")
        no_edit = self._add_line(form, "mold_no", "模具编号 *")
        no_edit.setToolTip("模具编号、模具名称至少填写一项")
        name_edit = self._add_line(form, "mold_name", "模具名称 *")
        name_edit.setToolTip("模具编号、模具名称至少填写一项")
        self._add_line(form, "supplier", "供应商")
        for key, label in (("start_date", "启动日期"), ("planned_date", "计划完成"),
                           ("actual_date", "实际完成"), ("t0_date", "T0日期")):
            edit = DateInput()
            self.edits[key] = edit
            form.addRow(label, edit)
        self.remark = QPlainTextEdit()
        self.remark.setPlaceholderText("选填")
        self.remark.setMinimumHeight(76)
        self.remark.setMaximumHeight(120)
        form.addRow("备注", self.remark)
        outer.addLayout(form)

        self.error_label = QLabel("")
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)   # 报错里含用户填的日期等原文
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {C['danger']}; border: none;")
        outer.addWidget(self.error_label)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        save = QPushButton("保存")
        save.setObjectName("accent")
        save.clicked.connect(self._save)
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        outer.addLayout(buttons)

        self.project.currentIndexChanged.connect(self._fill_parts)
        self.part_no.currentIndexChanged.connect(self._fill_part_name)
        self.edits["actual_date"].textChanged.connect(self._default_t0)
        self._fill_parts()
        if record:
            self._load(record)
        self.mark_ready()

    def dialog_state(self):
        """表单快照：项目/零件选择 + 所有输入框 + 备注。"""
        return (self.project.currentText().strip(), self.part_no.currentText().strip(),
                tuple((k, e.text()) for k, e in self.edits.items()),
                self.remark.toPlainText())

    def _add_line(self, form: QFormLayout, key: str, label: str) -> QLineEdit:
        edit = QLineEdit()
        self.edits[key] = edit
        form.addRow(label, edit)
        return edit

    def _fill_parts(self, *_):
        current = self.part_no.currentText()
        self.part_no.blockSignals(True)
        self.part_no.clear()
        self.part_no.addItem("", "")
        index = self.project.currentIndex()
        # 按 project_id 查项目，不要按下拉行号推算（行号与项目列表一旦错位就会串零件）
        project_id = self.project.itemData(index) if index >= 0 else ""
        linked = (bool(project_id)
                  and self.project.currentText() == self.project.itemText(index))
        project = next((p for p in self._projects if str(p.id) == str(project_id)),
                       None) if linked else None
        if project is not None:
            for part in project.parts:
                self.part_no.addItem(part.part_no, part.part_name)
        self.part_no.setEditText(current)
        self.part_no.blockSignals(False)

    def _fill_part_name(self, *_):
        index = self.part_no.currentIndex()
        if index > 0 and self.part_no.currentText() == self.part_no.itemText(index):
            self.edits["part_name"].setText(self.part_no.itemData(index) or "")

    def _default_t0(self, text: str):
        if text.strip() and not self.edits["t0_date"].text().strip():
            self.edits["t0_date"].setText(text.strip())

    def _load(self, record: dict):
        # 优先按 project_id 回填：同名项目按名称匹配会选到第一个，零件列表随之串掉
        index = (self.project.findData(record["project_id"])
                 if record.get("project_id") else -1)
        if index < 0:
            index = self.project.findText(record.get("project_name", ""))
        if index >= 0:
            self.project.setCurrentIndex(index)
        else:
            self.project.setEditText(record.get("project_name", ""))
        self._fill_parts()
        for key, edit in self.edits.items():
            edit.setText(record.get(key, ""))
        part_index = self.part_no.findText(record.get("part_no", ""))
        if part_index >= 0:
            self.part_no.setCurrentIndex(part_index)
        else:
            self.part_no.setEditText(record.get("part_no", ""))
        self.edits["part_name"].setText(record.get("part_name", ""))
        self.remark.setPlainText(record.get("remark", ""))

    def payload(self) -> dict[str, str]:
        project_index = self.project.currentIndex()
        linked_project = (project_index >= 0 and
                          self.project.currentText() == self.project.itemText(project_index))
        result = {key: edit.text().strip() for key, edit in self.edits.items()}
        result.update({
            "project_name": self.project.currentText().strip(),
            "project_id": str(self.project.itemData(project_index) or "") if linked_project else "",
            "part_no": self.part_no.currentText().strip(),
            # 零件名称以输入框为准（选零件时已自动填入）：用户改过/清空后不能被下拉数据覆盖回去
            "part_name": self.edits["part_name"].text().strip(),
            "remark": self.remark.toPlainText().strip(),
        })
        return result

    def _save(self):
        try:
            payload = self.payload()
            self.saved = (self.store.update(self.record["id"], payload) if self.record
                          else self.store.create(payload))
        except Exception as exc:  # 留在对话框中，用户输入不会因校验或写盘失败丢失
            self.error_label.setText(str(exc))
            return
        self.accept()


class SnapshotDialog(QDialog):
    """快照清单；双击或按钮只调用系统打开本地副本，不解析邮件。"""

    def __init__(self, store: MoldStore, mold_id: str, snapshots: list[dict], parent=None):
        super().__init__(parent)
        self.store, self.mold_id = store, mold_id
        self.setWindowTitle("启动单与邮件快照")
        self.setMinimumSize(650, 360)
        self.resize(760, 440)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        tip = QLabel("这里仅保留文件副本，不解析邮件，也不会删除或修改源文件。双击用系统默认程序打开。")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"color: {C['text_sub']}; border: none;")
        lay.addWidget(tip)
        self.list = QListWidget()
        for snap in snapshots:
            text = (f"{snap['kind']}　{snap['original_name']}\n"
                    f"{snap['added_at'][:19].replace('T', ' ')}　{human_size(snap['size'])}\n"
                    f"SHA256 {snap['sha256']}")
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, snap["id"])
            self.list.addItem(item)
        self.list.itemDoubleClicked.connect(lambda _: self._open())
        lay.addWidget(self.list, 1)
        row = QHBoxLayout()
        row.addStretch()
        close = QPushButton("关闭")
        close.clicked.connect(self.reject)
        open_btn = QPushButton("打开快照")
        open_btn.setObjectName("accent")
        open_btn.clicked.connect(self._open)
        row.addWidget(close)
        row.addWidget(open_btn)
        lay.addLayout(row)
        if self.list.count():
            self.list.setCurrentRow(0)

    def _open(self):
        item = self.list.currentItem()
        if item is None:
            return
        try:
            path = self.store.get_snapshot_path(self.mold_id, item.data(Qt.ItemDataRole.UserRole))
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                Msg.warn(self, "无法打开", "系统未能打开该文件，请检查是否安装了对应程序。")
        except Exception as exc:
            Msg.warn(self, "无法打开快照", str(exc))


class MoldPage(QWidget):
    """父级集成：page = MoldPage(data_root, db)；切换数据后调用 refresh()。"""

    def __init__(self, root, db, parent=None):
        super().__init__(parent)
        self.root, self.db = Path(root), db
        self.store = MoldStore(self.root)
        self._build_ui()
        self.refresh()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(SP["lg"], SP["md"], SP["lg"], SP["md"])
        layout.setSpacing(SP["sm"])

        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(SP["sm"])
        self.k_total = _KpiCard("模具总数")
        self.k_developing = _KpiCard("开发中", C["accent"])
        self.k_completed = _KpiCard("已完成", C["success"])
        self.k_due = _KpiCard("即将到期（7天）", C["warn"])
        self.k_overdue = _KpiCard("已延误", C["danger"])
        for card in (self.k_total, self.k_developing, self.k_completed, self.k_due, self.k_overdue):
            kpi_row.addWidget(card, 1)
        layout.addLayout(kpi_row)

        self.timeline = MoldTimeline()
        self.timeline.setObjectName("card")
        layout.addWidget(self.timeline)

        actions = QHBoxLayout()
        actions.setSpacing(SP["sm"])
        self.btn_new = QPushButton("＋ 新建模具")
        self.btn_new.setObjectName("accent")
        self.btn_new.clicked.connect(self._new)
        self.btn_edit = QPushButton("编辑")
        self.btn_edit.clicked.connect(self._edit)
        self.btn_start = QPushButton("添加启动单")
        self.btn_start.clicked.connect(lambda: self._add_snapshot("启动单"))
        self.btn_mail = QPushButton("添加邮件快照")
        self.btn_mail.clicked.connect(lambda: self._add_snapshot("邮件快照"))
        self.btn_view = QPushButton("查看留档")
        self.btn_view.clicked.connect(self._view_snapshots)
        self.btn_archive = QPushButton("归档")
        self.btn_archive.setObjectName("dangerText")
        self.btn_archive.clicked.connect(self._archive)
        for button in (self.btn_new, self.btn_edit, self.btn_start, self.btn_mail,
                       self.btn_view, self.btn_archive):
            actions.addWidget(button)
        actions.addStretch()
        layout.addLayout(actions)

        filters = QHBoxLayout()
        filters.setSpacing(SP["sm"])
        self.search = QLineEdit()
        self.search.setObjectName("search")
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("搜索模具 / 项目 / 零件 / 供应商 / 留档文件名")
        # 搜索防抖：连续输入时等停顿约 180ms 再刷新，避免每敲一个字符就全表重填；
        # 状态筛选切换仍立即刷新（见下方 status_filter 的连接）
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(180)
        self._search_timer.timeout.connect(self.refresh)
        self.search.textChanged.connect(self._queue_search_refresh)
        self.status_filter = QComboBox()
        self.status_filter.addItems(["未归档", "全部状态", *STATUSES])
        self.status_filter.currentTextChanged.connect(self.refresh)
        filters.addWidget(self.search, 1)
        filters.addWidget(self.status_filter)
        layout.addLayout(filters)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels([c[1] for c in COLUMNS])
        style_table(self.table, {i: c[2] for i, c in enumerate(COLUMNS)})
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(False)
        self.table.setMinimumHeight(150)
        header = self.table.horizontalHeader()
        header.setMinimumSectionSize(52)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.itemDoubleClicked.connect(lambda _: self._edit())
        self.table.itemSelectionChanged.connect(self._sync_actions)
        self.empty_hint = table_empty_hint(self.table, "")
        layout.addWidget(self.table, 1)

    def _queue_search_refresh(self, *_args):
        """搜索文字变了：重启防抖定时器，停顿后才真正刷新。"""
        self._search_timer.start()

    def refresh(self, *_args, select_id: str | None = None):
        # 本次刷新已按当前搜索文字渲染，待执行的防抖刷新多余，停掉避免重复全表重填。
        # select_mold 清空搜索框会先触发防抖、随后又显式 refresh，靠这里停掉定时器，
        # 选中不会被防抖延迟，也不会在 180ms 后又刷一遍把选中冲掉。
        timer = getattr(self, "_search_timer", None)
        if timer is not None:
            timer.stop()
        selected = select_id or self.selected_id()
        records = self.store.list(include_archived=True)
        summary = self.store.kpis()
        for card, key in ((self.k_total, "total"), (self.k_developing, "developing"),
                          (self.k_completed, "completed"), (self.k_due, "due_soon"),
                          (self.k_overdue, "overdue")):
            card.value.setText(str(summary[key]))
        self.k_total.setToolTip(f"总数包含已归档 {summary['archived']} 套；其余 KPI 不含归档")
        self.timeline.set_data(records)

        query = self.search.text().strip().lower()
        wanted = self.status_filter.currentText()
        rows = [r for r in records if self._match(r, query, wanted)]
        self.table.setRowCount(len(rows))
        selected_row = -1
        for row_index, record in enumerate(rows):
            part = " / ".join(x for x in (record.get("part_no"), record.get("part_name")) if x)
            values = {
                "status": record["status"], "part": part,
                "snapshots": str(len(record.get("snapshots", []))) or "0",
            }
            for col, (key, _label, _width) in enumerate(COLUMNS):
                value = values.get(key, record.get(key, ""))
                item = _cell(value, _status_color(record["status"]) if key == "status" else None,
                             bold=key in ("status", "mold_no"))
                if col == 0:
                    item.setData(Qt.ItemDataRole.UserRole, record["id"])
                self.table.setItem(row_index, col, item)
            if record["id"] == selected:
                selected_row = row_index
        if selected_row >= 0:
            self.table.selectRow(selected_row)
        elif rows:
            self.table.selectRow(0)
        self.empty_hint.setText(
            "暂无模具记录。点击「＋ 新建模具」开始登记。" if not records
            else "当前搜索或状态筛选下没有模具记录。")
        self.empty_hint.setVisible(not rows)
        self._sync_actions()

    @staticmethod
    def _match(record: dict, query: str, wanted: str) -> bool:
        if wanted == "未归档" and record["archived"]:
            return False
        if wanted not in ("未归档", "全部状态") and record["status"] != wanted:
            return False
        if not query:
            return True
        values = [record.get(key, "") for key in (
            "project_name", "part_no", "part_name", "mold_no", "mold_name", "supplier", "remark")]
        values += [s.get("original_name", "") for s in record.get("snapshots", [])]
        haystack = " ".join(values).lower()
        return all(word in haystack for word in query.split())

    def selected_id(self) -> str | None:
        # 以实际选中行为准：currentRow 在取消选中后仍停在旧行，按它取会操作错记录
        model = self.table.selectionModel()
        rows = model.selectedRows() if model else []
        item = self.table.item(rows[0].row(), 0) if rows else None
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def select_mold(self, mold_id: str) -> None:
        """供全局搜索定位：清除筛选后选中指定模具。"""
        self.search.clear()
        self.status_filter.setCurrentText("全部状态")
        self.refresh(select_id=mold_id)

    def _selected(self) -> dict | None:
        mold_id = self.selected_id()
        return self.store.get(mold_id) if mold_id else None

    def _sync_actions(self):
        try:
            record = self._selected()
        except (KeyError, ValueError):
            record = None
        has = record is not None
        for button in (self.btn_edit, self.btn_start, self.btn_mail):
            button.setEnabled(has)
        self.btn_view.setEnabled(has and bool(record.get("snapshots")))
        self.btn_archive.setEnabled(has and not record.get("archived"))

    def _new(self):
        dialog = MoldDialog(self.store, self.db, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.saved:
            self.refresh(select_id=dialog.saved["id"])

    def _edit(self):
        record = self._selected()
        if not record:
            return
        dialog = MoldDialog(self.store, self.db, record, self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.saved:
            self.refresh(select_id=record["id"])

    def _add_snapshot(self, kind: str):
        record = self._selected()
        if not record:
            return
        title = f"选择{kind}源文件"
        filename, _ = QFileDialog.getOpenFileName(self, title, "", "所有文件 (*)")
        if not filename:
            return
        try:
            self.store.add_snapshot(record["id"], filename, kind)
        except Exception as exc:
            Msg.warn(self, "留档失败", str(exc))
            return
        self.refresh(select_id=record["id"])
        Msg.success(self, "留档完成", f"已复制{kind}：{Path(filename).name}\n源文件保持不变。")

    def _view_snapshots(self):
        record = self._selected()
        if record and record.get("snapshots"):
            SnapshotDialog(self.store, record["id"], record["snapshots"], self).exec()

    def _archive(self):
        record = self._selected()
        if not record or record.get("archived"):
            return
        name = record.get("mold_no") or record.get("mold_name") or record["id"]
        if not Msg.ask(
                self, "归档模具",
                f"确认归档模具「{name}」吗？\n\n"
                "记录与全部快照都会保留，不删除任何文件或邮件；归档后不再计入开发中、已完成、即将到期和已延误 KPI。",
                yes="确认归档", no="取消", danger=True):
            return
        try:
            self.store.archive(record["id"])
        except Exception as exc:
            Msg.warn(self, "归档失败", str(exc))
            return
        self.refresh()


__all__ = ["MoldPage", "MoldDialog", "MoldTimeline"]
