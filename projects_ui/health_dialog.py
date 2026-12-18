"""数据健康中心：只读检查、备份验证、恢复演练与文本报告。

本对话框由调用方自行打开，不在 shell / 设置页注册入口。检查和演练在后台
Worker 线程执行，忙碌时禁用按钮并显示状态文字；对话框先关闭时回调直接丢弃。
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QHBoxLayout, QHeaderView,
    QLabel, QPushButton, QTabWidget, QTableWidget, QTableWidgetItem, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout,
)

from projects_core import health

from . import msg as Msg
from .theme import C
from .widgets import alive, export_dir, human_size, style_table, table_empty_hint
from .worker import Worker


class HealthDialog(QDialog):
    """健康中心独立对话框；root 只用于读取，不持有可写数据库连接。"""

    def __init__(self, root: Path, parent=None):
        super().__init__(parent)
        self.root = Path(root)
        self.report: health.HealthReport | None = None
        self._busy = False          # 后台检查/演练进行中，防重复触发
        self._worker: Worker | None = None
        self.setWindowTitle("数据健康中心")
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.resize(980, 680)
        self.setMinimumSize(720, 480)
        self._build()

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 18)
        outer.setSpacing(12)

        title = QLabel("数据健康中心")
        title.setStyleSheet("font-size: 20px; font-weight: 600; border: none;")
        outer.addWidget(title)
        tip = QLabel("检查数据库、JSON、附件路径、零件号、日期和备份。全程只读，不自动修复；"
                     "恢复演练只在系统临时目录复制并验证，完成后立即删除副本。")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; border: none;")
        outer.addWidget(tip)

        actions = QHBoxLayout()
        self.btn_check = QPushButton("一键检查")
        self.btn_check.setObjectName("accent")
        self.btn_check.clicked.connect(self.run_check)
        self.btn_export = QPushButton("导出文本报告")
        self.btn_export.clicked.connect(self._export)
        self.btn_export.setEnabled(False)
        actions.addWidget(self.btn_check)
        actions.addWidget(self.btn_export)
        actions.addStretch()
        self.summary = QLabel("尚未检查")
        self.summary.setStyleSheet(f"font-size: 13px; color: {C['text_sub']}; border: none;")
        actions.addWidget(self.summary)
        outer.addLayout(actions)

        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(4)
        self.tree.setHeaderLabels(["级别", "类别", "对象与检查结果", "建议"])
        self.tree.setRootIsDecorated(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.tree.setColumnWidth(0, 76)
        self.tree.setColumnWidth(1, 110)
        self.tree.setMinimumHeight(220)
        self.tabs.addTab(self.tree, "检查结果")

        backup_page = QTableWidget(0, 6)
        self.backup_table = backup_page
        self.backup_table.setHorizontalHeaderLabels(
            ["备份时间", "快照", "大小", "文件数", "projects.db", "状态"])
        style_table(self.backup_table, {0: 150, 1: 150, 2: 90, 3: 70, 4: 100, 5: 80})
        self.backup_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.backup_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.backup_table.itemSelectionChanged.connect(self._selection_changed)
        self.tabs.addTab(self.backup_table, "备份列表")
        table_empty_hint(self.backup_table, "检查后在这里显示备份快照")

        bottom = QHBoxLayout()
        self.btn_drill = QPushButton("恢复演练所选备份")
        self.btn_drill.setToolTip("复制到系统临时目录验证并清理，不覆盖正式数据")
        self.btn_drill.clicked.connect(self._drill)
        self.btn_drill.setEnabled(False)
        bottom.addWidget(self.btn_drill)
        bottom.addStretch()
        close = QPushButton("关闭")
        close.clicked.connect(self.reject)
        bottom.addWidget(close)
        outer.addLayout(bottom)

    def run_check(self) -> None:
        if self._busy:
            return
        self._set_busy(True, "检查中…")
        worker = Worker(health.check_health, self.root)
        self._worker = worker
        worker.done.connect(self._on_check_done, Qt.ConnectionType.QueuedConnection)
        worker.start()

    def _on_check_done(self, report, error) -> None:
        if not alive(self):
            return  # 对话框已关闭销毁，回调不碰控件
        if error is not None:
            self._set_busy(False)
            if self.report is None:
                self.summary.setText("检查未完成")
            Msg.error(self, "检查未完成", f"无法完成健康检查：{error}\n正式数据未被修改。")
            return
        self.report = report
        self._set_busy(False)
        self._fill_report()
        self.btn_export.setEnabled(True)

    def _fill_report(self) -> None:
        assert self.report is not None
        report = self.report
        counts = report.counts
        self.summary.setText(
            f"正常 {counts[health.NORMAL]}　提示 {counts[health.WARNING]}　"
            f"需处理 {counts[health.ERROR]}")
        color = C["danger"] if counts[health.ERROR] else C["warn"] if counts[health.WARNING] else C["success"]
        self.summary.setStyleSheet(f"font-size: 13px; color: {color}; font-weight: 600; border: none;")

        self.tree.clear()
        colors = {health.NORMAL: C["success"], health.WARNING: C["warn"], health.ERROR: C["danger"]}
        for severity in health.SEVERITIES:
            rows = report.by_severity(severity)
            group = QTreeWidgetItem([f"{severity}（{len(rows)}）", "", "", ""])
            group.setForeground(0, QBrush(QColor(colors[severity])))
            font = group.font(0)
            font.setBold(True)
            group.setFont(0, font)
            self.tree.addTopLevelItem(group)
            for item in rows:
                child = QTreeWidgetItem([
                    item.severity, item.category, f"{item.target}\n{item.message}", item.suggestion,
                ])
                child.setForeground(0, QBrush(QColor(colors[severity])))
                child.setToolTip(2, f"{item.target}\n{item.message}")
                child.setToolTip(3, item.suggestion)
                group.addChild(child)
            group.setExpanded(severity != health.NORMAL or len(rows) <= 3)
        self.tree.resizeColumnToContents(0)
        self.tree.resizeColumnToContents(1)

        self.backup_table.setRowCount(len(report.backups))
        for row, info in enumerate(report.backups):
            stamp = info.created_at.strftime("%Y-%m-%d %H:%M:%S") if info.created_at else "时间无效"
            db_text = {True: "通过", False: "未通过", None: "缺失"}[info.projects_db_ok]
            cells = [stamp, info.name, human_size(info.size_bytes), str(info.file_count),
                     db_text, "可用" if info.ok else "需处理"]
            for col, text in enumerate(cells):
                cell = QTableWidgetItem(text)
                cell.setData(Qt.ItemDataRole.UserRole, str(info.path))
                if info.problems:
                    cell.setToolTip("\n".join(info.problems))
                if col in (4, 5):
                    cell.setForeground(QBrush(QColor(C["success"] if info.ok else C["danger"])))
                self.backup_table.setItem(row, col, cell)
        table_empty_hint(self.backup_table, "没有自动备份快照")
        # 默认选中第一条备份（及检查结果第一组），恢复演练按钮随之可用；
        # 没有备份时清空选中，按钮保持禁用
        if report.backups:
            self.backup_table.selectRow(0)
        else:
            self.backup_table.clearSelection()
            self.backup_table.setCurrentCell(-1, -1)
        if self.tree.topLevelItemCount():
            self.tree.setCurrentItem(self.tree.topLevelItem(0))
        self._selection_changed()

    def _selected_backup(self) -> health.BackupInfo | None:
        if self.report is None:
            return None
        # 以实际选中行为准：currentRow 在取消选中后仍停在旧行
        model = self.backup_table.selectionModel()
        rows = model.selectedRows() if model else []
        row = rows[0].row() if rows else -1
        return self.report.backups[row] if 0 <= row < len(self.report.backups) else None

    def _selection_changed(self) -> None:
        info = self._selected_backup()
        self.btn_drill.setEnabled(
            not self._busy and info is not None and (self.report is not None))

    def _drill(self) -> None:
        if self._busy:
            return
        info = self._selected_backup()
        if info is None:
            return
        self._set_busy(True, "恢复演练中…")
        worker = Worker(health.rehearse_restore, self.root, info,
                        Path(tempfile.gettempdir()))
        self._worker = worker
        worker.done.connect(self._on_drill_done, Qt.ConnectionType.QueuedConnection)
        worker.start()

    def _on_drill_done(self, result, error) -> None:
        if not alive(self):
            return  # 对话框已关闭销毁，回调不碰控件
        self._set_busy(False)
        if error is not None:  # 参数、复制或清理失败要明确反馈
            Msg.error(self, "恢复演练未完成",
                      f"{error}\n\n正式数据未被修改。若提示清理失败，请检查系统临时目录。")
            return
        problems = result.problems
        details = "\n".join(f"• {x.target}：{x.message}" for x in problems[:12])
        if len(problems) > 12:
            details += f"\n……另有 {len(problems) - 12} 条"
        text = (f"快照：{result.snapshot}\n验证文件：{result.checked_files} 个\n"
                f"临时副本已清理：{'是' if result.cleaned_up else '否'}\n\n{details}")
        if result.ok:
            Msg.success(self, "恢复演练通过", text + "\n\n正式数据未被修改。")
        else:
            Msg.warn(self, "恢复演练发现问题", text + "\n\n不要直接覆盖正式数据；请先选择其他备份验证。")

    def _export(self) -> None:
        # 导出是小文件写，保持同步；忙碌时按钮已禁用，这里再挡一层
        if self._busy or self.report is None:
            return
        default = str(export_dir() / f"PMWorkbench-健康报告-{self.report.checked_at:%Y%m%d-%H%M%S}.txt")
        name, _ = QFileDialog.getSaveFileName(self, "导出文本报告", default, "文本文件 (*.txt)")
        if not name:
            return
        path = Path(name)
        if path.suffix.lower() != ".txt":
            path = path.with_suffix(".txt")
        try:
            path.resolve().relative_to(self.root.resolve())
        except ValueError:
            pass
        else:
            Msg.warn(self, "请选择其他位置", "健康报告不能写入正式数据目录，请选择文档或桌面等位置。")
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(health.format_text_report(self.report), encoding="utf-8")
        except OSError as exc:
            Msg.error(self, "导出失败", str(exc))
            return
        Msg.success(self, "报告已导出", f"文本报告已保存到：\n{path}")

    def _set_busy(self, busy: bool, status: str = "") -> None:
        # 后台执行后不再需要等待光标/processEvents：禁用按钮 + 状态文字即可，
        # 界面保持响应，对话框可先关闭（回调靠 alive 检查丢弃）
        self._busy = busy
        self.btn_check.setEnabled(not busy)
        self.btn_drill.setEnabled(not busy and self._selected_backup() is not None)
        self.btn_export.setEnabled(not busy and self.report is not None)
        if busy:
            self.summary.setText(status or "处理中…")
        elif self.report is not None:
            counts = self.report.counts
            self.summary.setText(
                f"正常 {counts[health.NORMAL]}　提示 {counts[health.WARNING]}　"
                f"需处理 {counts[health.ERROR]}")
        else:
            self.summary.setText("尚未检查")
