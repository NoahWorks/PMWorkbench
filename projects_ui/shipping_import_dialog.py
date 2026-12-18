"""发货 Excel 智能导入向导：选择文件、字段映射、预览、结果及撤销入口。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView,
    QLabel, QPushButton, QStackedWidget, QTableWidget, QTableWidgetItem, QVBoxLayout,
    QWidget,
)

from projects_core.shipping_import import (
    IMPORT_KEYS, REQUIRED_KEYS, ImportPreview, SheetInfo, build_preview, commit_preview,
    export_issues, field_label, inspect_workbook, latest_import, preview_undo, undo_import,
)
from . import msg as Msg
from .theme import C
from .widgets import alive, style_table
from .worker import Worker

_STEP_TEXT = "1 选择文件　→　2 字段映射　→　3 导入预览　→　4 结果"


def _undo_check(store):
    """子线程查可撤销批次与影响范围；无批次返回 None。确认弹窗回主线程弹。"""
    batch = latest_import(store)
    if batch is None:
        return None
    return preview_undo(store, batch["batch_id"])


class ShippingImportDialog(QDialog):
    """四步导入向导；确认导入和确认撤销都只在当前台账版本上执行。"""

    imported = Signal()
    undone = Signal()

    def __init__(self, store, parent=None):
        super().__init__(parent)
        self.store = store
        self.path: Path | None = None
        self.sheet_infos: list[SheetInfo] = []
        self.preview: ImportPreview | None = None
        self.result = None
        self.undo_result = None
        self.mapping_combos = {}
        self._busy = False          # 后台文件 IO（读 Excel/写台账等）期间禁止关闭与重复操作
        self._worker: Worker | None = None
        self._busy_snapshot: list[tuple[object, bool]] = []  # 忙碌前各控件可用状态
        self._inspect_path: Path | None = None
        self._undo_preview = None
        self.setWindowTitle("发货 Excel 智能导入")
        self.setModal(True)
        self.setMinimumSize(900, 620)
        self.resize(1060, 720)
        self._build_ui()
        self._go(0)

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        self.step_label = QLabel(_STEP_TEXT)
        self.step_label.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; border: none;")
        layout.addWidget(self.step_label)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages, 1)
        self.pages.addWidget(self._build_file_page())
        self.pages.addWidget(self._build_mapping_page())
        self.pages.addWidget(self._build_preview_page())
        self.pages.addWidget(self._build_result_page())

        buttons = QHBoxLayout()
        self.btn_back = QPushButton("上一步")
        self.btn_back.clicked.connect(self._back)
        buttons.addWidget(self.btn_back)
        buttons.addStretch(1)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self._close)
        self.btn_next = QPushButton("下一步")
        self.btn_next.setObjectName("accent")
        self.btn_next.clicked.connect(self._next)
        buttons.addWidget(self.btn_cancel)
        buttons.addWidget(self.btn_next)
        layout.addLayout(buttons)

    def _build_file_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(12)
        title = QLabel("选择发货 Excel 文件")
        title.setStyleSheet("font-size: 20px; font-weight: 600; border: none;")
        layout.addWidget(title)
        tip = QLabel("支持 .xlsx / .xlsm。既有发货台账导出文件可直接导入；同单号多零件行会合并，无单号时每行独立。")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"font-size: 13px; color: {C['text_sub']}; border: none;")
        layout.addWidget(tip)
        row = QHBoxLayout()
        self.file_label = QLabel("尚未选择文件")
        self.file_label.setTextFormat(Qt.TextFormat.PlainText)   # 文件路径不能按富文本解析
        self.file_label.setStyleSheet(f"color: {C['text_sub']}; border: none;")
        row.addWidget(self.file_label, 1)
        self.btn_browse = QPushButton("浏览…")
        self.btn_browse.clicked.connect(self._choose_file)
        row.addWidget(self.btn_browse)
        layout.addLayout(row)
        sheet_row = QHBoxLayout()
        sheet_row.addWidget(QLabel("工作表"))
        self.sheet_combo = QComboBox()
        self.sheet_combo.setMinimumWidth(320)
        sheet_row.addWidget(self.sheet_combo)
        sheet_row.addStretch(1)
        layout.addLayout(sheet_row)
        layout.addStretch(1)
        undo_row = QHBoxLayout()
        undo_tip = QLabel("导入后可整批撤销。新增记录进入回收站，更新记录恢复原值，后续编辑过的记录默认跳过。")
        undo_tip.setWordWrap(True)
        undo_tip.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; border: none;")
        undo_row.addWidget(undo_tip, 1)
        self.btn_undo_start = QPushButton("撤销上次导入")
        self.btn_undo_start.clicked.connect(self._undo_last)
        undo_row.addWidget(self.btn_undo_start)
        layout.addLayout(undo_row)
        return page

    def _build_mapping_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(12)
        title = QLabel("确认字段映射")
        title.setStyleSheet("font-size: 20px; font-weight: 600; border: none;")
        layout.addWidget(title)
        policy_row = QHBoxLayout()
        policy_row.addWidget(QLabel("台账已有相同单号时"))
        self.policy_combo = QComboBox()
        self.policy_combo.addItem("跳过重复（默认，不覆盖）", "skip")
        self.policy_combo.addItem("更新原记录", "update")
        self.policy_combo.addItem("保留为新单", "keep_new")
        policy_row.addWidget(self.policy_combo)
        policy_row.addStretch(1)
        layout.addLayout(policy_row)
        tip = QLabel("已按表头别名自动匹配，可逐字段调整。「不导入」表示该列不参与本次导入。")
        tip.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; border: none;")
        layout.addWidget(tip)
        self.mapping_table = QTableWidget(len(IMPORT_KEYS), 2)
        self.mapping_table.setHorizontalHeaderLabels(("台账字段", "Excel 列"))
        self.mapping_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        self.mapping_table.setColumnWidth(0, 210)
        self.mapping_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.mapping_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        layout.addWidget(self.mapping_table, 1)
        return page

    def _build_preview_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(12)
        title = QLabel("导入预览")
        title.setStyleSheet("font-size: 20px; font-weight: 600; border: none;")
        layout.addWidget(title)
        self.preview_summary = QLabel("")
        self.preview_summary.setWordWrap(True)
        self.preview_summary.setStyleSheet(f"font-size: 13px; color: {C['text_sub']}; border: none;")
        layout.addWidget(self.preview_summary)
        self.preview_table = QTableWidget(0, 6)
        self.preview_table.setHorizontalHeaderLabels(("来源", "分类", "单号", "项目", "零件明细", "说明"))
        style_table(self.preview_table)
        self.preview_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.preview_table.setColumnWidth(0, 105)
        self.preview_table.setColumnWidth(1, 72)
        self.preview_table.setColumnWidth(2, 130)
        self.preview_table.setColumnWidth(3, 150)
        self.preview_table.setColumnWidth(5, 230)
        layout.addWidget(self.preview_table, 1)
        error_row = QHBoxLayout()
        self.preview_hint = QLabel("确认时还会校验预览指纹和台账版本；若预览后数据变化，将要求重新预览。")
        self.preview_hint.setWordWrap(True)
        self.preview_hint.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; border: none;")
        error_row.addWidget(self.preview_hint, 1)
        self.btn_export_errors = QPushButton("导出错误清单")
        self.btn_export_errors.clicked.connect(self._export_errors)
        error_row.addWidget(self.btn_export_errors)
        layout.addLayout(error_row)
        return page

    def _build_result_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(12)
        title = QLabel("导入结果")
        title.setStyleSheet("font-size: 20px; font-weight: 600; border: none;")
        layout.addWidget(title)
        self.result_label = QLabel("")
        self.result_label.setTextFormat(Qt.TextFormat.PlainText)
        self.result_label.setWordWrap(True)
        self.result_label.setStyleSheet("font-size: 13px; border: none;")
        layout.addWidget(self.result_label)
        layout.addStretch(1)
        self.btn_undo_result = QPushButton("撤销上次导入")
        self.btn_undo_result.clicked.connect(self._undo_last)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self.btn_undo_result)
        layout.addLayout(row)
        return page

    def _go(self, index: int):
        self.pages.setCurrentIndex(index)
        self.btn_back.setEnabled(index in (1, 2))
        self.btn_back.setVisible(index != 3)
        self.btn_cancel.setText("关闭" if index == 3 else "取消")
        self.btn_next.setText(("下一步", "生成预览", "确认导入", "完成")[index])
        if index == 3:
            self.btn_next.setObjectName("accent")
        if index == 0:
            self.btn_next.setEnabled(bool(self.path and self.sheet_infos))
        elif index == 2:
            self.btn_next.setEnabled(bool(self.preview and self.preview.valid_records))
        else:
            self.btn_next.setEnabled(True)

    def _busy_widgets(self):
        widgets = [self.btn_next, self.btn_back, self.btn_cancel,
                   self.btn_undo_start, self.btn_undo_result,
                   self.btn_export_errors, self.btn_browse,
                   self.sheet_combo, self.policy_combo]
        widgets.extend(self.mapping_combos.values())
        return widgets

    def _start_worker(self, fn, args, callback, busy_text, kwargs=None) -> bool:
        """单飞启动后台任务：忙碌期间禁用导航/取消/撤销等按钮，step_label 显示进行中。

        store 是文件台账 + RLock，线程安全；preview 对象跨线程传递也没问题。
        """
        if self._busy:
            return False
        self._busy = True
        self._busy_snapshot = [(w, w.isEnabled()) for w in self._busy_widgets()]
        for widget, _enabled in self._busy_snapshot:
            widget.setEnabled(False)
        self.step_label.setText(busy_text)
        worker = Worker(fn, *args, **(kwargs or {}))
        self._worker = worker
        worker.done.connect(callback, Qt.ConnectionType.QueuedConnection)
        worker.start()
        return True

    def _finish_busy(self) -> None:
        self._busy = False
        for widget, enabled in self._busy_snapshot:
            if alive(widget):
                widget.setEnabled(enabled)
        self._busy_snapshot = []
        self.step_label.setText(_STEP_TEXT)
        self._go(self.pages.currentIndex())   # 导航按钮按当前页状态恢复

    def _choose_file(self):
        if self._busy:
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择发货 Excel", "", "Excel (*.xlsx *.xlsm)")
        if not path:
            return
        self._inspect_path = Path(path)
        self._start_worker(inspect_workbook, (self._inspect_path,),
                           self._on_inspect_done, "正在读取 Excel…")

    def _on_inspect_done(self, infos, error):
        if not alive(self):
            return
        self._finish_busy()
        if error is not None:
            Msg.warn(self, "无法读取 Excel", str(error))
            return
        self.path = self._inspect_path
        self.sheet_infos = infos
        self.file_label.setText(str(self.path))
        self.file_label.setToolTip(str(self.path))
        self.sheet_combo.clear()
        for info in infos:
            self.sheet_combo.addItem(
                f"{info.name}（表头第 {info.header_row} 行，{info.data_rows} 行数据）", info.name)
        best = max(range(len(infos)), key=lambda i: (len(infos[i].mapping), infos[i].data_rows))
        self.sheet_combo.setCurrentIndex(best)
        self._go(0)

    def _show_mapping(self):
        info = self.sheet_infos[self.sheet_combo.currentIndex()]
        self.mapping_combos.clear()
        headers = info.headers
        for row, key in enumerate(IMPORT_KEYS):
            label = field_label(key) + (" *" if key in REQUIRED_KEYS else "")
            item = QTableWidgetItem(label)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.mapping_table.setItem(row, 0, item)
            combo = QComboBox()
            combo.addItem("不导入", None)
            for column, header in enumerate(headers):
                combo.addItem(f"{_column_name(column)}：{header or '（空表头）'}", column)
            selected = info.mapping.get(key)
            if selected is not None:
                combo.setCurrentIndex(combo.findData(selected))
            self.mapping_table.setCellWidget(row, 1, combo)
            self.mapping_combos[key] = combo
        self._go(1)

    def _mapping(self) -> dict[str, int]:
        out = {}
        for key, combo in self.mapping_combos.items():
            column = combo.currentData()
            if column is not None:
                out[key] = column
        return out

    def _make_preview(self):
        if self._busy:
            return
        mapping = self._mapping()
        # 同一 Excel 列映射到多个字段多半是选错了：直接阻止并指出冲突，
        # 否则两个字段会静默读到同一列的值
        seen: dict[int, str] = {}
        dups = []
        for key, column in mapping.items():
            if column in seen:
                dups.append(f"「{field_label(seen[column])}」与「{field_label(key)}」"
                            f"都选了 {_column_name(column)} 列")
            else:
                seen[column] = key
        if dups:
            Msg.warn(self, "字段映射重复",
                     "同一 Excel 列不能同时映射到多个台账字段，请调整：\n"
                     + "\n".join(dups))
            return
        self._start_worker(
            build_preview, (self.store, self.path, mapping),
            self._on_preview_done, "正在生成导入预览…",
            kwargs={"sheet_name": self.sheet_combo.currentData(),
                    "duplicate_policy": self.policy_combo.currentData()})

    def _on_preview_done(self, preview, error):
        if not alive(self):
            return
        self._finish_busy()
        if error is not None:
            Msg.warn(self, "无法生成预览", str(error))
            return
        self.preview = preview
        self._fill_preview()
        self._go(2)

    @staticmethod
    def _parts_text(record) -> str:
        parts = []
        for item in record.payload.get("items", []):
            parts.append(f"{item.get('part_no') or '—'} ×{item.get('qty') or ''}{item.get('unit') or ''}")
        return "；".join(parts)

    def _fill_preview(self):
        preview = self.preview
        counts = preview.counts()
        self.preview_summary.setText(
            f"新增 {counts['new']}　·　更新 {counts['update']}　·　重复跳过 {counts['duplicate']}　·　错误 {counts['error']}。"
            "错误行不会导入；没有任何有效记录时不会写文件。")
        rows = []
        for record in preview.records:
            kind = {"new": "新增", "update": "更新", "duplicate": "重复"}[record.kind]
            source = f"{record.sheet}!{','.join(map(str, record.source_rows))}"
            rows.append((source, kind, record.doc_no, record.payload.get("project", ""),
                         self._parts_text(record), record.note))
        for issue in preview.issues:
            rows.append((f"{issue.sheet}!{issue.row}", "错误", "",
                         field_label(issue.field), issue.value, issue.reason))
        self.preview_table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setToolTip(str(value))
                if values[1] == "错误":
                    item.setForeground(QColor(C["danger"]))
                elif values[1] == "重复":
                    item.setForeground(QColor(C["text_faint"]))
                self.preview_table.setItem(row, column, item)
        self.btn_export_errors.setEnabled(bool(preview.issues))
        self.preview_hint.setText(
            f"预览指纹：{preview.fingerprint[:12]}…　确认时会再次校验台账版本，防止盲写。")

    def _commit(self):
        if self._busy or self.preview is None:
            return
        self._start_worker(
            commit_preview, (self.store, self.preview, self.preview.fingerprint),
            self._on_commit_done, "正在导入发货台账…")

    def _on_commit_done(self, result, error):
        if not alive(self):
            return
        self._finish_busy()
        if error is not None:
            Msg.warn(self, "导入未执行", str(error))
            return
        self.result = result
        self.result_label.setText(
            f"导入完成：新增 {self.result.created}，更新 {self.result.updated}，"
            f"跳过重复 {self.result.skipped_duplicates}，错误 {self.result.errors}。\n\n"
            f"撤销批次：{self.result.batch_id or '（无有效记录，未写入）'}\n"
            "如需撤销，可点击下方按钮；系统会先列出影响范围，后续编辑过的记录不会被覆盖。")
        # 新批次可撤销一次；没有写入批次时按钮保持禁用
        self.btn_undo_result.setEnabled(bool(self.result.batch_id))
        self.imported.emit()
        self._go(3)

    def _export_errors(self):
        if self._busy or not self.preview or not self.preview.issues:
            return
        path, _ = QFileDialog.getSaveFileName(self, "导出导入错误", "发货导入错误.xlsx", "Excel (*.xlsx)")
        if not path:
            return
        self._start_worker(export_issues, (self.preview.issues, Path(path)),
                           self._on_export_done, "正在导出错误清单…")

    def _on_export_done(self, out, error):
        if not alive(self):
            return
        self._finish_busy()
        if error is not None:
            Msg.warn(self, "错误清单导出失败", str(error))
            return
        Msg.info(self, "导出完成", f"错误清单已保存到：\n{out}")

    def _undo_last(self):
        if self._busy:
            return
        # latest_import + preview_undo 是文件 IO，后台查；确认弹窗回主线程弹
        self._start_worker(_undo_check, (self.store,),
                           self._on_undo_check_done, "正在检查撤销范围…")

    def _on_undo_check_done(self, preview, error):
        if not alive(self):
            return
        self._finish_busy()
        if error is not None:
            Msg.warn(self, "无法检查撤销范围", str(error))
            return
        if preview is None:
            Msg.info(self, "撤销导入", "没有可撤销的发货导入批次。")
            return
        trash_count = sum(entry.action == "trash" for entry in preview.actionable)
        restore_count = sum(entry.action == "restore" for entry in preview.actionable)
        conflict_lines = [f"{entry.ship_id}：{entry.conflict}" for entry in preview.conflicts]
        shown = conflict_lines[:8]
        if len(conflict_lines) > len(shown):
            shown.append(f"……另 {len(conflict_lines) - len(shown)} 条")
        text = (
            f"批次：{preview.batch_id}\n"
            f"将撤销新增 {trash_count} 条（移入回收站），恢复更新 {restore_count} 条；"
            f"冲突跳过 {len(conflict_lines)} 条。\n"
            "此操作不会覆盖导入后的后续编辑。"
            + ("\n\n冲突：\n" + "\n".join(shown) if shown else ""))
        if not Msg.ask(self, "确认撤销上次发货导入", text,
                       yes="确认撤销", no="取消", danger=True):
            return
        self._undo_preview = preview
        self._start_worker(
            undo_import, (self.store, preview, preview.fingerprint),
            self._on_undo_done, "正在撤销上次导入…", kwargs={"confirmed": True})

    def _on_undo_done(self, undo_result, error):
        if not alive(self):
            return
        self._finish_busy()
        if error is not None:
            Msg.warn(self, "撤销未执行", str(error))
            return
        self.undo_result = undo_result
        # 撤销成功后禁用两个入口：再点会撤销到更早的批次，容易误撤
        self.btn_undo_start.setEnabled(False)
        self.btn_undo_result.setEnabled(False)
        self.undone.emit()
        Msg.info(self, "撤销完成",
                 f"新增记录已移入回收站 {self.undo_result.trashed} 条，"
                 f"更新记录已恢复 {self.undo_result.restored} 条，"
                 f"冲突跳过 {len(self.undo_result.conflicts)} 条。")
        if self.pages.currentIndex() == 3:
            self.result_label.setText(self.result_label.text() + "\n\n该批次已执行撤销。")

    def reject(self):
        if self._busy:      # 后台 IO 途中 Esc/关闭不能把对话框先销毁
            return
        super().reject()

    def closeEvent(self, event):  # noqa: N802  Qt 接口名
        if self._busy:
            event.ignore()
            return
        super().closeEvent(event)

    def _close(self):
        if self._busy:
            return
        if self.result is not None or self.undo_result is not None:
            self.accept()
        else:
            self.reject()

    def _next(self):
        if self._busy:
            return
        index = self.pages.currentIndex()
        if index == 0:
            self._show_mapping()
        elif index == 1:
            self._make_preview()
        elif index == 2:
            self._commit()
        else:
            self.accept()

    def _back(self):
        if self._busy:
            return
        index = self.pages.currentIndex()
        if index in (1, 2):
            self._go(index - 1)


def _column_name(index: int) -> str:
    """从 0 开始的列号转 Excel 列名。"""
    out = ""
    value = index + 1
    while value:
        value, remainder = divmod(value - 1, 26)
        out = chr(65 + remainder) + out
    return out
