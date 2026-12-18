"""发货管理页：台账表格 / 详情（单头 + 零件明细 + 变更历史）/ 新建编辑对话框 / 导出 Excel。"""

from __future__ import annotations

import math
from html import escape

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QPushButton, QScrollArea, QSizePolicy, QSplitter, QStyledItemDelegate,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from projects_core.database import ProjectDatabase
from projects_core.shipping import (CARRIERS, DEST_TYPES, STATUS, ShipStore, auto_status,
                                    date_problem, write_reason)
from . import msg as Msg
from .part_pick import attach_part_completer
from .theme import C
from .widgets import DateInput, field_error, status_colors, table_empty_hint

# 表格列：键 | 标题 | 宽度
COLUMNS = [
    ("status_label", "状态", 76), ("id", "单号", 128), ("project", "项目", 170),
    ("parts", "零件明细", 210), ("customer", "收货工厂", 120), ("carrier", "承运", 84),
    ("plan_date", "计划发货", 100), ("actual_date", "实际发货", 100),
    ("countdown", "倒计时", 84), ("qty_total", "数量", 70), ("tracking", "运单号", 120),
]
# 零件明细表列（对话框 + 详情共用）：键 | 标题
ITEM_COLUMNS = [
    ("part_no", "零件号 *"), ("part_name", "零件名称"), ("name_en", "英文名"),
    ("qty", "数量 *"), ("unit", "单位"), ("box_qty", "箱数"), ("po_no", "订单号"),
    ("sample_status", "样件状态"),
]
STATUS_FILTER = ["全部状态", "已延误", "待发出", "计划中", "已发出"]
DEST_LABEL = dict(DEST_TYPES)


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


class PartCellDelegate(QStyledItemDelegate):
    """零件号单元格：输入时给补全，避免手打错号导致对不上项目 / 门户。"""

    def __init__(self, pool: list[dict], parent=None):
        super().__init__(parent)
        self.pool = pool

    def createEditor(self, parent, option, index):
        ed = QLineEdit(parent)
        attach_part_completer(ed, self.pool)
        return ed


class ShipDialog(QDialog):
    """新建 / 编辑发货记录。实际发货日填写后自动变「已发出」。"""

    def __init__(self, store: ShipStore, db: ProjectDatabase, parent=None,
                 record: dict | None = None, parts_pool: list[dict] | None = None):
        super().__init__(parent)
        self.store, self.db, self.record = store, db, record
        self.parts_pool = parts_pool or []
        self.setWindowTitle("编辑发货" if record else "新建发货")
        self.setModal(True)
        # 初始尺寸按屏幕可用区域收缩：1366×768 + 125% 缩放时可用宽度约 1093，
        # 硬性 1024 下限 + 1240 默认会把「保存/取消」和右侧明细挤出屏幕。
        # 这里只把尺寸压到能放下为止；左右栏用 QSplitter，用户可自行拖动。
        screen = self.screen() or QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else None
        width, height = 1240, 620
        if avail is not None:
            width = min(width, max(880, int(avail.width() * 0.92)))
            height = min(height, max(540, int(avail.height() * 0.90)))
        self.setMinimumSize(min(880, width), min(540, height))
        self.resize(width, height)
        self.setSizeGripEnabled(True)
        self._projects = db.list_projects() if db else []
        self._part_index: dict[str, tuple[str, str]] = {}   # 零件号 → (名称, 项目)
        for p in self._projects:
            for part in p.parts:
                if part.part_no:
                    self._part_index[part.part_no.lower()] = (part.part_name, p.name)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 18, 24, 18)
        layout.setSpacing(10)
        title = QLabel(self.windowTitle())
        title.setStyleSheet("font-size: 17px; font-weight: 600;")
        layout.addWidget(title)

        self.split = QSplitter(Qt.Orientation.Horizontal)
        self.split.setChildrenCollapsible(False)

        # ---- 左：单头 ----
        left = QVBoxLayout()
        left.setSpacing(8)
        self.edits: dict[str, QLineEdit | QComboBox] = {}

        def row(key, label, widget):
            lab = QLabel(label)
            lab.setMinimumWidth(92)        # 最长的「发票/送货单号」要 82；不锁死，字体放大时能撑开
            lab.setStyleSheet(f"font-size: 13px; color: {C['text_sub']};")
            h = QHBoxLayout()
            h.setSpacing(8)
            h.addWidget(lab)
            h.addWidget(widget, 1)
            left.addLayout(h)
            self.edits[key] = widget

        self.combo_project = QComboBox()
        self.combo_project.setEditable(True)
        self.combo_project.addItems([p.name for p in self._projects])
        self.combo_project.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.combo_project.lineEdit().setPlaceholderText("选择或输入项目名称")
        if not record:
            # 新建时留空：默认带出第一个项目容易误发，强制先选一次
            self.combo_project.setCurrentIndex(-1)
        row("project", "项目 *", self.combo_project)

        combo_dest = QComboBox()
        for value, label in DEST_TYPES:
            combo_dest.addItem(label, value)
        combo_dest.setToolTip("国内使用收货单，国外使用箱单发票")
        row("dest_type", "发货地 *", combo_dest)

        for key, label, placeholder in (
                 ("customer", "收货工厂 *", "如：示例客户 / 示例一厂"),):
            edit = QLineEdit()
            edit.setObjectName("field")
            edit.setPlaceholderText(placeholder)
            row(key, label, edit)

        combo_carrier = QComboBox()
        combo_carrier.setEditable(True)
        combo_carrier.addItems(CARRIERS)
        row("carrier", "承运方式", combo_carrier)
        for key, label in (("tracking", "运单号"), ("doc_no", "发票/送货单号")):
            edit = QLineEdit()
            edit.setPlaceholderText("选填")
            row(key, label, edit)

        row("plan_date", "计划发货日 *", DateInput())
        row("actual_date", "实际发货日", DateInput())
        self.edits["actual_date"].setToolTip("填写后状态自动更新为「已发出」")
        self.edits["plan_date"].setToolTip("点右侧日历按钮选择，或直接输入")
        # 签收闭环（O8）：发出后记录客户是否签收，对账不用再翻聊天记录
        combo_recv = QComboBox()
        combo_recv.setEditable(True)
        combo_recv.addItems(["", "已签收", "部分签收", "异常"])
        combo_recv.setToolTip("发出不等于结束：客户签收后在这里登记")
        row("recv_state", "签收状态", combo_recv)
        row("recv_date", "签收日期", DateInput())
        self.edits["recv_date"].setPlaceholderText("yyyy-MM-dd")
        row("recv_by", "签收人", QLineEdit())
        self.edits["recv_by"].setPlaceholderText("客户/物流签收人")
        edit = QLineEdit()
        edit.setPlaceholderText("选填")
        row("remark", "备注", edit)

        left.addSpacing(6)
        self.chk_ready = QCheckBox("已备货（待发出）")
        self.chk_ready.toggled.connect(lambda _: self._update_preview())
        left.addWidget(self.chk_ready)
        self.status_preview = QLabel("")
        self.status_preview.setWordWrap(True)
        self.status_preview.setStyleSheet("font-size: 13px; border: none;")
        left.addWidget(self.status_preview)
        left.addStretch()
        left_w = QWidget()
        left_w.setLayout(left)

        # ---- 右：零件明细 ----
        right = QVBoxLayout()
        right.setSpacing(6)
        head = QHBoxLayout()
        tip = self._h("零件明细")
        tip.setToolTip("每行一个零件；零件号单元格可直接输入，或从门户 / 项目库的零件清单中选择")
        head.addWidget(tip)
        head.addStretch()
        btn_add = QPushButton("＋ 添加零件")
        btn_add.setAutoDefault(False)      # 回车不能被默认按钮抢走（见 keyPressEvent）
        btn_add.clicked.connect(lambda: self._add_item_row())
        btn_del = QPushButton("删除所选行")
        btn_del.setAutoDefault(False)
        btn_del.setObjectName("dangerText")
        btn_del.clicked.connect(self._remove_item_rows)
        head.addWidget(btn_add)
        head.addWidget(btn_del)
        right.addLayout(head)
        self.table = QTableWidget(0, len(ITEM_COLUMNS))
        self.table.setHorizontalHeaderLabels([c[1] for c in ITEM_COLUMNS])
        hdr = self.table.horizontalHeader()
        # 八列全部显示：「英文名」「订单号」是收货单和台账都要用的内容，不能靠隐藏来省宽度。
        # 放不下时表格出现横向滚动条，不隐藏列。
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        # 单位列 44px 会把「PCS」裁成「P...」，零件名称列也需要更多空间
        fixed = {"part_no": 112, "qty": 60, "unit": 54, "box_qty": 50, "sample_status": 80,
                 "name_en": 96, "po_no": 84}
        for col, (key, _) in enumerate(ITEM_COLUMNS):
            if key in fixed:
                hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
                self.table.setColumnWidth(col, fixed[key])
        hdr.setMinimumSectionSize(54)
        name_col = [c for c, (k, _) in enumerate(ITEM_COLUMNS) if k == "part_name"][0]
        self.table.setColumnWidth(name_col, 150)      # Stretch 列的最小需求由初始宽度决定
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        if self.parts_pool:
            self.table.setItemDelegateForColumn(0, PartCellDelegate(self.parts_pool, self.table))
        self.table.itemChanged.connect(self._on_item_changed)
        right.addWidget(self.table, 1)
        right_w = QWidget()
        right_w.setLayout(right)

        # 窄屏时明细表可横向滚动，单头一栏可滚动查看：保证任何窗口宽度下底部按钮都在屏内
        left_scroll = QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        left_scroll.setWidget(left_w)
        left_scroll.setMinimumWidth(360)
        left_scroll.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)

        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        right_scroll.setWidget(right_w)
        right_scroll.setMinimumWidth(420)
        right_w.setMinimumHeight(300)

        self.split.addWidget(left_scroll)
        self.split.addWidget(right_scroll)
        self.split.setStretchFactor(0, 5)
        self.split.setStretchFactor(1, 7)
        self.split.setSizes([480, 700])
        layout.addWidget(self.split, 1)

        btns = QHBoxLayout()
        self.error_label = QLabel("")
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)   # 报错里含用户填的日期等原文
        self.error_label.setStyleSheet(f"color: {C['danger']}; font-size: 12px;")
        btns.addWidget(self.error_label)
        btns.addStretch()
        cancel = QPushButton("取消")
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        ok = QPushButton("保存" if record else "新建")
        ok.setAutoDefault(False)
        ok.setObjectName("accent")
        ok.clicked.connect(self._save)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        layout.addLayout(btns)

        for w in self.edits.values():
            signal = w.currentTextChanged if isinstance(w, QComboBox) else w.textChanged
            signal.connect(lambda _: self._update_preview())
        self.table.itemChanged.connect(lambda _cell: self._update_preview())
        if record:
            self._load(record)
        # 新建时不留预置空行：只填了「件」的残缺行容易被当成表格错位
        table_empty_hint(self.table, "尚未添加零件。点击上方「＋ 添加零件」录入零件号与数量。")
        self._update_preview()
        self._initial = self._snapshot()      # 取消时用来判断「填过东西没有」

    # ---------- 工具 ----------

    @staticmethod
    def _h(text):
        lab = QLabel(text)
        lab.setStyleSheet("font-size: 12px; font-weight: 600; color: %s;" % C["text_sub"])
        return lab

    def _value(self, key) -> str:
        w = self.edits[key]
        if isinstance(w, QComboBox) and key == "dest_type":
            return w.currentData() or "domestic"
        if isinstance(w, QComboBox):
            return w.currentText().strip()
        return w.text().strip()

    def _load(self, r: dict):
        self.combo_project.setEditText(r.get("project", ""))
        from projects_core.shipping import norm_dest
        idx = self.edits["dest_type"].findData(norm_dest(r.get("dest_type")))
        self.edits["dest_type"].setCurrentIndex(max(idx, 0))
        for key in ("customer", "tracking", "plan_date", "actual_date", "doc_no", "remark"):
            self.edits[key].setText(r.get(key, "") or "")
        for key in ("recv_date", "recv_by"):
            self.edits[key].setText(r.get(key, "") or "")
        self.edits["recv_state"].setEditText(r.get("recv_state", "") or "")
        self.edits["carrier"].setEditText(r.get("carrier", "") or "")
        # 「已备货」按库里原样的状态勾选：列表里看到的可能是自动纠正过的「已延误」，
        # 照那个勾会把「待发出」在编辑一次后弄丢
        stored = (r.get("status_stored") or r.get("status") or "").strip()
        self.chk_ready.setChecked(stored == "ready")
        for i, it in enumerate(r["items"]):
            self._add_item_row()
            for col, (key, _) in enumerate(ITEM_COLUMNS):
                v = it.get(key)
                if v in ("", None):
                    txt = ""
                elif isinstance(v, float) and v.is_integer():
                    txt = str(int(v))          # 120.0 → 120，数量不该带小数尾巴
                else:
                    txt = str(v)
                cell = QTableWidgetItem(txt)
                cell.setData(Qt.ItemDataRole.UserRole, it)   # 保留表格里没有的字段
                self.table.setItem(i, col, cell)

    def _add_item_row(self):
        self.table.blockSignals(True)
        r = self.table.rowCount()
        self.table.insertRow(r)
        for c in range(len(ITEM_COLUMNS)):
            self.table.setItem(r, c, QTableWidgetItem(""))
        self.table.item(r, 4).setText("件")
        self.table.blockSignals(False)
        self.table.setCurrentCell(r, 0)
        self._sync_empty_hint()

    def _remove_item_rows(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True)
        for r in rows:
            self.table.removeRow(r)
        self._sync_empty_hint()

    def _sync_empty_hint(self):
        """空态提示跟随表格行数：添加零件后必须收起，否则文字盖在表格上。

        （只调整这里建好的提示，不改 widgets.py 的公共实现。）
        """
        lab = getattr(self.table, "_empty_hint", None)
        if lab is not None:
            lab.setVisible(self.table.rowCount() == 0)

    def _on_item_changed(self, cell):
        if cell.column() != 0:
            return
        no = cell.text().strip().lower()
        hit = self._part_index.get(no)
        if hit:
            self.table.blockSignals(True)
            name_cell = self.table.item(cell.row(), 1)
            if not name_cell.text().strip():
                name_cell.setText(hit[0])
            self.table.blockSignals(False)
            if not self.combo_project.currentText().strip():
                self.combo_project.setEditText(hit[1])

    def _collect(self) -> dict:
        item = {k: self._value(k) for k in self.edits}
        details = []
        for r in range(self.table.rowCount()):
            base = self.table.item(r, 0).data(Qt.ItemDataRole.UserRole) or {}
            row = dict(base) if isinstance(base, dict) else {}
            for col, (key, _) in enumerate(ITEM_COLUMNS):
                row[key] = self.table.item(r, col).text().strip()
            # 只要行里填了任何内容就保留：只填了数量、没填零件号的行不能在这里
            # 静默丢弃（那等于用户填的东西凭空消失），保存前会明确指出是哪一行
            if any(str(v).strip() for k, v in row.items()
                   if k in {c[0] for c in ITEM_COLUMNS}):
                row["_row"] = r + 1
                details.append(row)
        item["items"] = details
        # 状态：勾选 = 显式改成「待发出」；取消勾选 = 显式改回「计划中」；
        # 其余情况沿用库里原样的状态，编辑本身不改变状态
        stored = (self.record or {}).get("status_stored") or (self.record or {}).get("status") or ""
        stored = str(stored).strip()
        if self.chk_ready.isChecked():
            item["status"] = "ready"
        elif stored == "ready":
            item["status"] = "planned"
        elif stored:
            item["status"] = stored
        if self.record:
            item["id"] = self.record["id"]
            item["destination"] = self.record.get("destination", "") or ""   # 界面不再填目的地，编辑时保留原值
        return item

    def _update_preview(self):
        try:
            item = self._collect()
        except Exception:
            return
        status = auto_status(item)
        label = STATUS.get(status, ("未知",))[0]
        reason = {
            "shipped": "已填写实际发货日", "delayed": "计划日期已过，未填写实际发货日",
            "planned": "未到计划发货日", "ready": "已备货",
        }[status]
        self.status_preview.setTextFormat(Qt.TextFormat.RichText)
        self.status_preview.setText(
            f'状态：<span style="color:{status_colors(label)[0]};font-weight:600">{escape(label)}</span>'
            f'&nbsp;&nbsp;<span style="color:{C["text_faint"]}">（{escape(reason)}）</span>')

    def _save(self):
        """校验必填项后写库；零件明细逐行校验零件号、数量与箱数。"""
        item = self._collect()
        errors = []
        marked = 0
        if not item["project"]:
            errors.append("项目")
            field_error(self.edits["project"], "请选择或填写项目名称")
            marked += 1
        if not item["customer"]:
            errors.append("收货工厂")
            field_error(self.edits["customer"], "请填写收货工厂")
            marked += 1
        plan_bad = date_problem(item["plan_date"])
        if plan_bad:
            errors.append(f"计划发货日：{plan_bad}")
            field_error(self.edits["plan_date"], "日期格式应为 yyyy-MM-dd，例如 2026-12-14")
            marked += 1
        if item["actual_date"]:
            actual_bad = date_problem(item["actual_date"])
            if actual_bad:
                errors.append(f"实际发货日：{actual_bad}")
                field_error(self.edits["actual_date"], f"日期格式应为 yyyy-MM-dd：{actual_bad}")
                marked += 1
        if item["recv_date"]:
            recv_bad = date_problem(item["recv_date"])
            if recv_bad:
                errors.append(f"签收日期：{recv_bad}")
                field_error(self.edits["recv_date"], f"日期格式应为 yyyy-MM-dd：{recv_bad}")
                marked += 1
        rows = item["items"]
        if not rows:
            errors.append("至少填写一个零件")
        for row in rows:
            n = row.get("_row") or "?"
            if not (row.get("part_no") or row.get("part_name")):
                errors.append(f"第 {n} 行缺少零件号")
            try:
                qty = float(row.get("qty") or 0)
                if not math.isfinite(qty) or qty <= 0:   # nan/inf 也不能放行
                    raise ValueError
            except ValueError:
                errors.append(f"第 {n} 行数量需为正数")
            if row.get("box_qty"):
                try:
                    box_qty = float(row["box_qty"])
                    if not math.isfinite(box_qty) or box_qty <= 0:
                        raise ValueError
                except ValueError:
                    errors.append(f"第 {n} 行箱数须为正数")
        if errors:
            prefix = "已标红的字段请修改；" if marked else ""
            self.error_label.setText(prefix + "请检查以下项：" + "、".join(dict.fromkeys(errors)))
            return
        try:
            self.saved = self.store.upsert(item)
        except ValueError as exc:
            self.error_label.setText(str(exc))
            return
        except Exception as exc:                       # noqa: BLE001
            # 保存失败时留在对话框里、填的内容原样保留，并给出中文原因
            self.error_label.setText(f"保存失败：{write_reason(exc)}")
            return
        self.accept()

    # ---------- 未保存确认 / 回车保存 ----------

    def _snapshot(self):
        """当前填写内容的快照，用来判断有没有改过（取消时据此决定要不要确认）。"""
        rows = []
        for r in range(self.table.rowCount()):
            rows.append(tuple(self.table.item(r, c).text().strip()
                              for c in range(len(ITEM_COLUMNS))))
        return (tuple(self._value(k) for k in self.edits),
                self.chk_ready.isChecked(), tuple(rows))

    def _is_dirty(self) -> bool:
        return self._snapshot() != getattr(self, "_initial", None)

    def reject(self):
        """取消 / Esc / 关闭窗口：填过内容时先确认，避免十几分钟的明细一次丢掉。"""
        if self._is_dirty():
            if not Msg.ask(self, "放弃填写",
                           "本次填写的内容还没有保存，确定放弃吗？",
                           yes="放弃", no="继续填写", danger=True):
                return
        super().reject()

    def keyPressEvent(self, event):
        """回车只在普通单行输入框里等同「保存」；校验失败时留在对话框里显示原因。

        焦点在按钮上时回车应触发那个按钮（Tab 到「取消」按回车却保存是最危险的误触发）；
        在下拉框、勾选框、零件表格编辑器里回车是确认当前选择/单元格，也不能整单保存。
        """
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
                event.modifiers() & (Qt.KeyboardModifier.ControlModifier
                                     | Qt.KeyboardModifier.AltModifier)):
            focus = self.focusWidget()
            if isinstance(focus, QPushButton):
                focus.click()
                event.accept()
                return
            in_table = False
            widget = focus
            while widget is not None:
                if widget is self.table:
                    in_table = True
                    break
                widget = widget.parentWidget()
            if (isinstance(focus, QLineEdit) and not in_table
                    and not isinstance(focus.parentWidget(), QComboBox)):
                self._save()
                event.accept()
                return
        super().keyPressEvent(event)
