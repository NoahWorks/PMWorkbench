"""Valeo 门户变更中心对话框（独立、只读，不自动接入 shell）。"""
from __future__ import annotations

from datetime import date
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFileDialog, QGroupBox, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from projects_core.srm.changes import CHANGE_TYPE_LABELS, FIELD_LABELS
from .theme import C, FS


class SrmChangesDialog(QDialog):
    """按同步批次查看门户变化，支持筛选和本周/批次 Excel 导出。"""

    def __init__(self, store, parent: QWidget | None = None):
        super().__init__(parent)
        self.store = store
        self._events: list[dict] = []
        self.setWindowTitle("Valeo 门户变更中心")
        self.resize(1240, 780)
        self.setMinimumSize(960, 620)
        self.setFont(QFont("Segoe UI Variable", 10))
        # 不再写死浅色配色：对话框继承全局主题，深色模式下标题/表格才不会糊成一片
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        title = QLabel("门户变更中心")
        title.setStyleSheet(f"font-size: {FS['display']}px; font-weight: 650; color: {C['text']};")
        subtitle = QLabel("仅展示本机同步历史，不会修改 Valeo 门户数据")
        subtitle.setStyleSheet(f"color: {C['text_sub']};")
        root.addWidget(title)
        root.addWidget(subtitle)

        trend_box = QGroupBox("近 4 周门户趋势（按自然周）")
        trend_layout = QHBoxLayout(trend_box)
        self.trend_labels = []
        for _ in range(4):
            label = QLabel("—")
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setStyleSheet("font-size: 13px; font-weight: 400; padding: 5px;")
            trend_layout.addWidget(label, 1)
            self.trend_labels.append(label)
        root.addWidget(trend_box)

        filters = QHBoxLayout()
        filters.addWidget(QLabel("同步批次"))
        self.batch_combo = QComboBox()
        self.batch_combo.setMinimumWidth(260)
        filters.addWidget(self.batch_combo, 1)
        self.type_combo = QComboBox()
        self.type_combo.addItem("全部类型", "")
        for value, label in CHANGE_TYPE_LABELS.items():
            self.type_combo.addItem(label, value)
        filters.addWidget(self.type_combo)
        self.stage_combo = QComboBox()
        self.stage_combo.addItem("全部阶段", "")
        for stage in ("SoCo", "SVRF", "DESV", "PROV", "SISV", "PQAG", "SL"):
            self.stage_combo.addItem(stage, stage)
        filters.addWidget(self.stage_combo)
        self.part_edit = QLineEdit()
        self.part_edit.setPlaceholderText("按零件号筛选")
        self.part_edit.setClearButtonEnabled(True)
        self.part_edit.setMaximumWidth(180)
        filters.addWidget(self.part_edit)
        root.addLayout(filters)

        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(
            ("类型", "阶段", "零件号", "事项", "字段", "旧值", "新值", "同步时间"))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        root.addWidget(self.table, 1)
        self.empty_label = QLabel("还没有可显示的门户变更；旧数据库首次同步只建立基线。")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # 用主题色而非写死浅灰：深色主题下写死的颜色几乎看不见
        self.empty_label.setStyleSheet(f"color: {C['text_faint']}; padding: 8px;")
        root.addWidget(self.empty_label)

        buttons = QHBoxLayout()
        self.summary_label = QLabel("")
        self.summary_label.setStyleSheet(f"color: {C['text_sub']};")   # 主题色，深色下可读
        buttons.addWidget(self.summary_label)
        buttons.addStretch(1)
        refresh_button = QPushButton("刷新")
        refresh_button.clicked.connect(self.refresh_batches)
        buttons.addWidget(refresh_button)
        week_button = QPushButton("导出本周")
        week_button.clicked.connect(self.export_week)
        buttons.addWidget(week_button)
        batch_button = QPushButton("导出所选批次")
        batch_button.setObjectName("primary")
        batch_button.clicked.connect(self.export_batch)
        buttons.addWidget(batch_button)
        close_button = QPushButton("关闭")
        close_button.clicked.connect(self.accept)
        buttons.addWidget(close_button)
        root.addLayout(buttons)

        self.batch_combo.currentIndexChanged.connect(self.reload_events)
        self.type_combo.currentIndexChanged.connect(self.apply_filters)
        self.stage_combo.currentIndexChanged.connect(self.apply_filters)
        self.part_edit.textChanged.connect(self.apply_filters)
        self.refresh_batches()

    def refresh_batches(self):
        selected = self.batch_combo.currentData()
        batches = self.store.change_batches()
        self.batch_combo.blockSignals(True)
        self.batch_combo.clear()
        for batch in batches:
            stamp = batch["synced_at"].replace("T", " ")
            self.batch_combo.addItem(
                f"批次 {batch['id']} · {stamp} · {batch['change_count']} 项", batch["id"])
        self.batch_combo.blockSignals(False)
        if selected is not None:
            index = self.batch_combo.findData(selected)
            if index >= 0:
                self.batch_combo.setCurrentIndex(index)
        self.reload_events()
        self.refresh_trends()

    def refresh_trends(self):
        data = self.store.change_trends()
        for label, week in zip(self.trend_labels, data.get("weeks", [])):
            label.setText(
                f"{week['week_start'][5:]} ~ {week['week_end'][5:]}\n"
                f"新增 {week['added']}  ·  完成 {week['completed']}  ·  逾期 {week['overdue']}")
            label.setToolTip("新增/完成来自变更事件；逾期为该周末最近同步快照，本周为当前数据")

    def reload_events(self):
        batch_id = self.batch_combo.currentData()
        self._events = self.store.changes(batch_id=batch_id) if batch_id is not None else []
        self.apply_filters()

    @staticmethod
    def _item(text: str) -> QTableWidgetItem:
        item = QTableWidgetItem(text or "—")
        item.setToolTip(text)
        return item

    def apply_filters(self):
        change_type = self.type_combo.currentData()
        stage = self.stage_combo.currentData()
        part = self.part_edit.text().strip().upper()
        rows = [e for e in self._events
                if (not change_type or e["change_type"] == change_type)
                and (not stage or e["stage"] == stage)
                and (not part or part in e["part_no"].upper())]
        self.table.setRowCount(len(rows))
        for row, e in enumerate(rows):
            values = (
                CHANGE_TYPE_LABELS.get(e["change_type"], e["change_type"]), e["stage"],
                e["part_no"], e["item_name"] or e["part_name"],
                FIELD_LABELS.get(e["field"], e["field"]), e["old_value"], e["new_value"],
                e["synced_at"].replace("T", " "),
            )
            for col, value in enumerate(values):
                item = self._item(value)
                if col in (5, 6):
                    item.setToolTip(value or "（空）")
                self.table.setItem(row, col, item)
        self.summary_label.setText(f"显示 {len(rows)} / {len(self._events)} 项")
        self.empty_label.setVisible(not rows)
        if rows:
            self.empty_label.setText("")
        elif self._events:
            self.empty_label.setText("当前筛选条件下没有变更")
        else:
            self.empty_label.setText("还没有可显示的门户变更；旧数据库首次同步只建立基线。")

    def _default_path(self, name: str) -> str:
        return str(Path.home() / f"{name}_{date.today().isoformat()}.xlsx")

    def _export_result(self, path: str, count: int):
        QMessageBox.information(self, "导出完成", f"已导出 {count} 条变更：\n{path}")

    def export_week(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "导出本周门户变更", self._default_path("Valeo门户本周变更"), "Excel 文件 (*.xlsx)")
        if not path:
            return
        try:
            count = self.store.export_week_changes(path)
        except Exception as exc:  # 界面只给错误结果，不改变只读语义
            QMessageBox.warning(self, "导出失败", str(exc))
            return
        self._export_result(path, count)

    def export_batch(self):
        batch_id = self.batch_combo.currentData()
        if batch_id is None:
            QMessageBox.information(self, "没有变更批次", "当前还没有可导出的变更批次。")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出所选批次", self._default_path(f"Valeo门户变更_批次{batch_id}"),
            "Excel 文件 (*.xlsx)")
        if not path:
            return
        try:
            count = self.store.export_change_batch(batch_id, path)
        except Exception as exc:
            QMessageBox.warning(self, "导出失败", str(exc))
            return
        self._export_result(path, count)
