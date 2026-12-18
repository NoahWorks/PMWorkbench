"""主窗口：搜索栏 + 三区布局（项目列表 | 详情 | 文件面板）。"""

from __future__ import annotations

import html
import json
import shutil
import sqlite3
import time

from pathlib import Path

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QAbstractItemView, QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget

from projects_core.errtext import explain
from projects_core.archiver import Archiver
from projects_core.dashboard import pdate
from projects_core.database import ProjectDatabase
from projects_core.jsonstore import dump_json
from projects_core.models import PROJECT_STATUSES, Milestone, Part, Project
from projects_core.notice import data_error, notify
from projects_core import trash as Trash
from projects_core.trash import entries as trash_entries
from projects_core.trash import put as trash_put
from projects_core.scanner import Scanner
from projects_core.version import is_unchanged, stamp_of
from projects_core.search import SearchService
from .part_pick import (PartPickDialog, collect_parts, merge_picked_lines,
                        parse_part_lines, part_key, split_part_line)
from . import msg as Msg
from .theme import C, H
from .worker import Worker
from .widgets import EmptyState, DetailPanel, ProjectCard, explain_cn

ALL_STATUS = "全部状态"


def _split_row(line: str, n: int) -> list[str]:
    """按竖线（半角 | 或全角 ｜）或空白（≥2 空格）拆行，不足补空。

    与零件选择弹窗共用同一套规则（见 part_pick.split_part_line）。
    """
    return split_part_line(line, n)


def parse_parts(text: str) -> list[Part]:
    return [Part(no, name, size) for no, name, size in parse_part_lines(text)]


def _first_duplicate(nos: list[str]) -> str:
    """返回第一个重复出现的零件号（按去重键比较）；没有重复返回空串。"""
    seen: set[str] = set()
    for no in nos:
        key = part_key(no)
        if not key:
            continue
        if key in seen:
            return no.strip()
        seen.add(key)
    return ""


def _save_error_text(exc: BaseException) -> str:
    """保存失败时给使用者看的中文说明：零件号冲突要写明是哪个零件号。"""
    msg = str(exc).strip()
    if isinstance(exc, ValueError) and "零件号" in msg:
        return f"{msg}。请调整零件号后重新保存。"
    return explain_cn(exc)


MS_COLUMNS = [("name", "节点 *"), ("date", "日期"), ("note", "备注"),
              ("deliverables", "完成标准/交付物"), ("done", "已完成")]


def _move_files_into_trash(root: Path, entry: dict, rels: list[str]) -> list[str]:
    """把配图移入已经写好的回收站条目，返回没能移走的相对路径。

    回收站记录必须先写成功（trash.put），项目记录才能从数据库删除；配图放在最后搬，
    这样中间任何一步失败都不会出现「图已经搬走、项目却还在」或「项目删了、图留在原处
    却没有任何提示」。这里不直接动主数据，只补登条目里登记的附带文件。

    每搬一张图就立刻把登记写回 meta.json：如果只在最后写一次，中途写失败（磁盘满、
    文件被杀软锁住）就会出现「图已经不在原位置、回收站登记里却没有」——恢复后配图
    永久丢失。先写待搬清单，逐张搬、逐张登记；某次登记失败就把刚搬的那张放回原处，
    并停止继续搬，已经登记成功的保持不动。
    """
    if not rels:
        return []
    folder = Path(root) / Trash.TRASH_DIR / str(entry.get("id") or "")
    meta_path = folder / "meta.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            raise ValueError("回收站记录格式不正确")
    except (OSError, ValueError):
        return list(rels)                    # 条目读不出来：原样保留图片，不冒险搬动
    files = list(meta.get("files") or [])
    not_moved = list(meta.get("files_not_moved") or [])
    pending = [str(r).replace("\\", "/") for r in rels]
    meta["files_pending"] = list(pending)
    try:
        dump_json(meta_path, meta)           # 先把待搬清单落盘，崩溃后也能对账
    except OSError:
        return list(pending)
    remaining = list(pending)
    for rel in pending:
        rel = str(rel).replace("\\", "/")
        src = Path(root) / rel
        if not src.is_file():
            remaining.remove(rel)
            continue                          # 文件本来就不在：按已丢失处理，不算失败
        dst = folder / "files" / f"{len(files):02d}-{src.name}"
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            files.append([rel, str(dst.relative_to(folder))])
            remaining.remove(rel)
            meta["files"], meta["files_not_moved"] = files, not_moved
            meta["files_pending"] = list(remaining)
            dump_json(meta_path, meta)        # 每搬一张就登记一张
        except OSError:
            # 登记失败：把刚搬走的那张放回原处，保留在 remaining 里提示用户
            if files and files[-1][0] == rel:
                files.pop()
                try:
                    shutil.move(str(dst), str(src))
                except OSError:
                    pass                      # 放不回去时至少还在回收站 files/ 里
            not_moved.append(rel)
            meta["files"], meta["files_not_moved"] = files, not_moved
            meta["files_pending"] = list(remaining)
            try:
                dump_json(meta_path, meta)
            except OSError:
                pass
            break                             # 写入环境已经不可靠，剩下的不再搬
    try:
        meta["files_pending"] = []
        meta["files"], meta["files_not_moved"] = files, not_moved
        dump_json(meta_path, meta)
    except OSError:
        pass
    return [r for r in remaining if r not in not_moved] + not_moved


def _restore_scroll(sb, pos: int, hold_ms: int = 400) -> None:
    """控件重建后把滚动条恢复到原位置。

    重建是分几步完成的（先清空、再填内容、最后布局），中途滚动范围会短暂变成 0，
    直接 setValue 会被夹回顶部。所以在一小段时间内反复校正，布局稳定后自然停手。
    """
    if pos <= 0:
        return
    deadline = time.monotonic() + hold_ms / 1000.0

    def _step():
        try:
            if sb.maximum() >= pos and sb.value() != pos:
                sb.setValue(pos)
        except RuntimeError:            # 控件已随窗口销毁：安静停手，别抛到事件循环
            return
        if time.monotonic() < deadline:
            QTimer.singleShot(16, _step)

    _step()


class PartEditDialog(QDialog):
    """单个零件的补充信息：零件名、材料、模具。"""

    def __init__(self, part: Part, parent=None):
        super().__init__(parent)
        self.setWindowTitle("零件信息")
        self.setMinimumWidth(460)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 18)
        lay.setSpacing(10)

        no = QLabel(part.part_no or "—")
        no.setTextFormat(Qt.TextFormat.PlainText)
        no.setStyleSheet(f"font-size: 14px; font-weight: 600; color: {C['accent']};"
                         f"font-family: 'Consolas', 'Cascadia Mono', 'Menlo', monospace;")
        no.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(no)

        lay.addWidget(QLabel("零件名称"))
        self.ed_name = QLineEdit(part.part_name)
        self.ed_name.setPlaceholderText("如：连杆总成")
        lay.addWidget(self.ed_name)

        lay.addWidget(QLabel("零件尺寸"))
        self.ed_size = QLineEdit(part.part_size)
        self.ed_size.setPlaceholderText("如：120mm")
        lay.addWidget(self.ed_size)

        lay.addWidget(QLabel("材料"))
        self.ed_material = QLineEdit(part.material)
        self.ed_material.setPlaceholderText("如：PA66-GF30")
        lay.addWidget(self.ed_material)

        lay.addWidget(QLabel("模具信息"))
        self.ed_mold = QLineEdit(part.mold)
        self.ed_mold.setPlaceholderText("如：M-2026-013　供应商　1 模 2 穴")
        lay.addWidget(self.ed_mold)

        # 不用 QDialogButtonBox：它在不同平台上按钮顺序不一致，且主按钮没有主色。
        # 全软件统一「取消在左、主操作在右并带主色」
        btns = QHBoxLayout()
        btns.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("保存")
        ok.setObjectName("accent")
        ok.clicked.connect(self.accept)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        lay.addLayout(btns)

    def values(self) -> tuple[str, str, str, str]:
        return (self.ed_name.text().strip(), self.ed_size.text().strip(),
                self.ed_material.text().strip(), self.ed_mold.text().strip())


class NewProjectDialog(QDialog):
    """新建项目对话框。必填：项目名；多零件、开发节点按行填写。"""

    def __init__(self, parent=None, project: Project | None = None,
                 prefill: Project | None = None, parts_pool: list[dict] | None = None,
                 pool_errors: list[str] | None = None, save=None):
        super().__init__(parent)
        self.project = project
        self.prefill = prefill
        self.parts_pool = parts_pool or []
        self.pool_errors = list(pool_errors or [])
        #: save(fields, parts, milestones) -> Project。传入后保存动作在对话框内完成：
        #: 保存失败时对话框保持打开、填的内容原样保留，并在表单下方写明原因。
        self._save = save
        self.saved_project: Project | None = None
        self._orig_status = ""
        self._status_changed = False
        self.setWindowTitle("编辑项目" if project else "新建项目")
        self.setModal(True)
        self.setMinimumWidth(700)
        self.result_project: Project | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(10)

        title = QLabel(self.windowTitle())
        title.setStyleSheet("font-size: 17px; font-weight: 600;")
        layout.addWidget(title)

        grid = QHBoxLayout()
        grid.setSpacing(14)
        col_a, col_b = QVBoxLayout(), QVBoxLayout()
        for col in (col_a, col_b):
            col.setSpacing(8)
        self.edits: dict[str, QLineEdit] = {}

        def add(col, key, label, placeholder, required=False):
            box = QWidget()
            row = QHBoxLayout(box)
            row.setContentsMargins(0, 0, 0, 0)
            lab = QLabel(label + (" *" if required else ""))
            lab.setFixedWidth(64)
            lab.setStyleSheet(f"font-size: 13px; {'color:' + C['danger'] if required else ''}")
            edit = QLineEdit()
            edit.setObjectName("field")
            edit.setPlaceholderText(placeholder)
            self.edits[key] = edit
            if required:
                # 报错后一开始输入就恢复正常边框，错误文案随之清掉
                edit.textChanged.connect(self._clear_name_error)
            row.addWidget(lab)
            row.addWidget(edit, 1)
            col.addWidget(box)
            return box

        add(col_a, "name", "项目名", "如 星海 A1 连杆总成", required=True)
        add(col_a, "project_no", "编号", "内部编号，选填")
        add(col_a, "code", "客户代号", "客户项目代号，如 CMP / X82")
        add(col_a, "plant", "发货工厂", "如 示例一厂 / 示例二厂")
        add(col_b, "customer", "客户", "如：示例客户甲")
        add(col_b, "mold_supplier", "模具开发商", "每行一个，可注明负责范围")
        add(col_b, "mold_po", "模具 PO", "收到模具 PO 后填写编号，未收到留空")
        add(col_b, "mold_isr", "认可时间", "yyyy-MM-dd，选填")
        # FOT 时间与下方节点表里的 FOT 行是同一个日期，两处联动（见 _sync_fot_*）
        add(col_b, "fot", "FOT 时间", "yyyy-MM-dd")
        self.fot_edit_text = self.edits.pop("fot")   # 不是独立字段，数据存在节点表的 FOT 行里
        # 日期可清空：给清除按钮，不必全选删除；清空后保存为无日期（见 _read_milestones）
        self.fot_edit_text.setClearButtonEnabled(True)
        self.edits["mold_isr"].setClearButtonEnabled(True)

        status_row = QHBoxLayout()
        lab = QLabel("状态")
        lab.setFixedWidth(64)
        lab.setStyleSheet("font-size: 13px;")
        self.status_combo = QComboBox()
        self.status_combo.addItems(PROJECT_STATUSES)
        # 只有用户亲自选过才算改了状态；程序回填原值不算
        self.status_combo.activated.connect(lambda *_: setattr(self, "_status_changed", True))
        status_row.addWidget(lab)
        status_row.addWidget(self.status_combo, 1)
        # 「状态」放左列第 5 行：右列也是 5 行，两列底部齐平（原来右列多一行，
        # 「FOT 时间」「状态」悬空在下方，看着像漏排）
        col_a.addLayout(status_row)
        col_a.addStretch()

        grid.addLayout(col_a, 1)
        grid.addLayout(col_b, 1)
        layout.addLayout(grid)

        # 校验提示紧贴表单下方：原来挂在底部按钮行，离输入框远，红边框配远端小字容易漏看
        self.error_label = QLabel("")
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)   # 含用户输入的零件号/日期
        self.error_label.setStyleSheet(f"color: {C['danger']}; font-size: 12px;")
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        part_head = QHBoxLayout()
        part_head.addWidget(self._hint("零件（每行一个：零件号 | 名称 | 尺寸）"))
        part_head.addStretch()
        btn_pick = QPushButton("从门户 / 项目库选择")
        btn_pick.clicked.connect(self._pick_parts)
        part_head.addWidget(btn_pick)
        layout.addLayout(part_head)
        self.parts_edit = self._multiline("P-1001 | 主连杆 | 120mm\nP-1002 | 从连杆 | 98mm")
        layout.addWidget(self.parts_edit)
        ms_head = QHBoxLayout()
        ms_head.addWidget(self._hint("开发节点"))
        ms_tip = QLabel("选填。日期格式 yyyy-MM-dd，可留空；勾选即为完成，不再倒计时")
        ms_tip.setStyleSheet(f"font-size: 12px; color: {C['text_faint']};")
        ms_head.addWidget(ms_tip)
        ms_head.addStretch()
        btn_ms_add = QPushButton("＋ 添加节点")
        btn_ms_add.clicked.connect(lambda: self._add_ms_row())
        btn_ms_del = QPushButton("删除所选行")
        btn_ms_del.setObjectName("dangerText")
        btn_ms_del.clicked.connect(self._remove_ms_rows)
        ms_head.addWidget(btn_ms_add)
        ms_head.addWidget(btn_ms_del)
        layout.addLayout(ms_head)
        self.ms_table = QTableWidget(0, len(MS_COLUMNS))
        self.ms_table.setHorizontalHeaderLabels([c[1] for c in MS_COLUMNS])
        hdr = self.ms_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setHighlightSections(False)
        self.ms_table.setColumnWidth(1, 130)
        self.ms_table.setColumnWidth(3, 200)
        self.ms_table.setColumnWidth(4, 70)
        self.ms_table.verticalHeader().setVisible(False)
        self.ms_table.setShowGrid(False)
        self.ms_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.ms_table.itemChanged.connect(self._sync_table_to_fot)
        self.fot_edit_text.textChanged.connect(self._sync_fot_to_table)
        layout.addWidget(self.ms_table)

        src = project or prefill
        if not src:
            self._add_ms_row()
        if src:
            for k in ("name", "project_no", "code", "plant", "customer",
                      "mold_supplier", "mold_isr"):
                self.edits[k].setText(getattr(src, k))
            # 老数据里 mold_po 存的是「有」，没有编号；原样带出来让用户补编号
            self.edits["mold_po"].setText(src.mold_po)
            # 库里可能有下拉列表以外的状态（如「未登记」）：补进列表，
            # 否则回填不进去，保存时会被改成第一项「在研」
            if src.status and self.status_combo.findText(src.status) < 0:
                self.status_combo.addItem(src.status)
            self.status_combo.setCurrentText(src.status or "在研")
            self._orig_status = self.status_combo.currentText()
            self.parts_edit.setPlainText("\n".join(
                " | ".join(x for x in (p.part_no, p.part_name, p.part_size)) for p in src.parts))
            self.ms_table.setRowCount(0)
            for m in src.milestones:
                self._add_ms_row(m.name, m.date, m.note, m.done, m.deliverables)
            if not src.milestones:
                self._add_ms_row()

        btns = QHBoxLayout()
        btns.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("保存" if project else "新建")
        ok.setObjectName("accent")
        # 回车保存：不指定默认按钮时，Qt 会把对话框里第一个 autoDefault 按钮当成默认，
        # 回车实际点中的是「从门户 / 项目库选择」（弹出一句「无可用零件」），表单没保存。
        ok.setDefault(True)
        ok.setAutoDefault(True)
        ok.clicked.connect(self._create)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        layout.addLayout(btns)
        # 其余按钮一律取消 autoDefault：否则回车在任一输入框里都会触发它们
        for b in self.findChildren(QPushButton):
            if b is not ok:
                b.setAutoDefault(False)
        self._initial = self._snapshot()
        self._confirming = False       # 关闭窗口时正在确认，避免 reject 再问一遍

    # ---------- 未保存内容的保护 ----------
    def _snapshot(self) -> tuple:
        """把当前填的内容拍成一份快照，用来判断「用户改过没有」。"""
        rows = []
        for r in range(self.ms_table.rowCount()):
            rows.append(tuple(self._cell_text(r, c) for c in range(4))
                        + (self._row_checked(r),))
        return (tuple(e.text().strip() for e in self.edits.values()),
                self.status_combo.currentText(),
                self.parts_edit.toPlainText().strip(),
                tuple(rows))

    def _row_checked(self, r: int) -> bool:
        wrap = self.ms_table.cellWidget(r, 4)
        box = wrap.findChild(QCheckBox) if wrap is not None else None
        return bool(box is not None and box.isChecked())

    def _dirty(self) -> bool:
        """有没有还没保存的改动。"""
        try:
            return self._snapshot() != getattr(self, "_initial", None)
        except (AttributeError, RuntimeError):
            return False

    def _confirm_discard(self) -> bool:
        return Msg.ask(self, "放弃已填写的内容",
                       "表单中有尚未保存的内容，关闭后不再保留。\n\n确定放弃并关闭？",
                       yes="放弃修改", no="继续编辑", danger=True)

    def reject(self):  # noqa: N802  Qt 接口名
        """点「取消」或按 Esc：改过内容时先问一句，避免误关丢掉刚填的表单。"""
        if self._confirming:          # 关闭窗口时已经问过一次，不要再问
            super().reject()
            return
        if self._dirty() and not self._confirm_discard():
            return
        super().reject()

    def closeEvent(self, ev):  # noqa: N802  Qt 接口名
        """点窗口关闭按钮：与「取消」同一套确认。

        QDialog 的 closeEvent 内部还会调一次 reject()，这里用 _confirming 标记
        避免同一个问题问两遍。
        """
        if self._dirty() and not self._confirm_discard():
            ev.ignore()
            return
        self._confirming = True
        try:
            super().closeEvent(ev)
        finally:
            self._confirming = False

    def _pick_parts(self):
        """从门户 / 项目库的零件清单里勾选，追加到零件框（已存在的不重复加）。"""
        if self.pool_errors:
            Msg.warn(self, "读取零件清单失败",
                     "未能读取到完整的零件清单，暂时无法选择：\n"
                     + "\n".join(self.pool_errors[:4]))
            return
        if not self.parts_pool:
            Msg.info(self, "无可用零件", "尚未同步 Valeo 门户，也没有已录入的零件。")
            return
        dlg = PartPickDialog(self.parts_pool, self, title="选择零件")
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        chosen = dlg.selected()
        if not chosen:
            return
        text, added = merge_picked_lines(self.parts_edit.toPlainText(), chosen)
        self.parts_edit.setPlainText(text)
        if added == 0:
            Msg.info(self, "提示", "所选零件已在清单中。")

    @staticmethod
    def _hint(text: str) -> QLabel:
        lab = QLabel(text)
        lab.setStyleSheet(f"font-size: 12px; color: {C['text_sub']}; padding-top: 4px;")
        return lab

    @staticmethod
    def _multiline(placeholder: str) -> QPlainTextEdit:
        edit = QPlainTextEdit()
        edit.setObjectName("field")
        edit.setPlaceholderText(placeholder)
        edit.setFixedHeight(64)
        return edit

    # ---------- 开发节点表格 ----------

    def _add_ms_row(self, name="", date_="", note="", done=False, deliv=""):
        r = self.ms_table.rowCount()
        self.ms_table.insertRow(r)
        for c, v in enumerate((name, date_, note, deliv)):
            item = QTableWidgetItem(v)
            item.setToolTip(html.escape(v))   # 提示框也会解析富文本
            self.ms_table.setItem(r, c, item)
        done_item = QTableWidgetItem("")     # 勾选列用 cellWidget
        self.ms_table.setItem(r, 4, done_item)
        check = QCheckBox()
        check.setChecked(done)
        # 按单元格对象定位，不要捕获行号：删掉上面的行后行号变了，会写到别的行
        check.toggled.connect(lambda on, it=done_item: it.setText("1" if on else ""))
        wrap = QWidget()
        lay = QHBoxLayout(wrap)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(check)
        self.ms_table.setCellWidget(r, 4, wrap)
        self.ms_table.setRowHeight(r, 30)
        self._fit_ms_table()

    def _remove_ms_rows(self):
        for r in sorted({i.row() for i in self.ms_table.selectedIndexes()}, reverse=True):
            self.ms_table.removeRow(r)
        self._fit_ms_table()
        self._sync_table_to_fot()

    # ---------- FOT 时间 ⇄ 节点表 ----------
    @staticmethod
    def _is_fot(name: str) -> bool:
        n = (name or "").strip().upper()
        return "FOT" in n or "送样" in n

    def _cell_text(self, r: int, c: int) -> str:
        """加行的过程中名字格先于日期格出现，格子可能还不存在，这时当作空。"""
        it = self.ms_table.item(r, c)
        return it.text().strip() if it is not None else ""

    def _set_cell_text(self, r: int, c: int, text: str):
        it = self.ms_table.item(r, c)
        if it is not None:
            it.setText(text)

    def _fot_rows(self) -> list[int]:
        return [r for r in range(self.ms_table.rowCount()) if self._is_fot(self._cell_text(r, 0))]

    def _sync_fot_to_table(self, text: str):
        """FOT 时间输入框 → 节点表：有 FOT 行就改它的日期；没有就自动加一行。

        清空时：只有节点名、没有备注/交付物且未完成的 FOT 行整行删掉（等于没有 FOT）；
        有其他内容的只清日期、保留整行，保存为无日期节点（见 _read_milestones）。
        """
        rows = self._fot_rows()
        text = text.strip()
        blocked = [self.ms_table.blockSignals(True)]
        try:
            if not text:
                for r in reversed(rows):
                    if not self._cell_text(r, 2) and not self._cell_text(r, 3) \
                            and not self._row_checked(r):
                        self.ms_table.removeRow(r)
                    else:
                        self._set_cell_text(r, 1, "")
                self._fit_ms_table()
                return
            if not rows:
                self._add_ms_row("FOT", text)
            for r in rows:
                self._set_cell_text(r, 1, text)
        finally:
            self.ms_table.blockSignals(blocked[0])

    def _sync_table_to_fot(self, *_):
        """节点表 → FOT 时间输入框：取第一个 FOT 行的日期；没有 FOT 行就清空。"""
        rows = self._fot_rows()
        self.fot_edit_text.blockSignals(True)
        try:
            self.fot_edit_text.setText(self._cell_text(rows[0], 1) if rows else "")
        finally:
            self.fot_edit_text.blockSignals(False)

    def _fit_ms_table(self):
        """节点表高度跟随行数（最多显示 6 行，更多时滚动），对话框随之自适应。"""
        rows = max(1, self.ms_table.rowCount())
        self.ms_table.setFixedHeight(34 + min(rows, 6) * 30 + 2)
        self.adjustSize()

    def _read_milestones(self) -> tuple[list[Milestone], str]:
        """返回 (节点列表, 错误文案)。空行忽略；日期可留空（清空即保存为无日期），
        填了但不合法 → 报错；有内容却没节点名 → 报错（不能静默丢掉备注）。"""
        out, err = [], ""
        for r in range(self.ms_table.rowCount()):
            name = self.ms_table.item(r, 0).text().strip()
            date_ = self.ms_table.item(r, 1).text().strip()
            note = self.ms_table.item(r, 2).text().strip()
            deliv = self.ms_table.item(r, 3).text().strip() if self.ms_table.item(r, 3) else ""
            done = self._row_checked(r)
            if not name and not date_ and not note and not deliv and not done:
                continue
            if not name:
                err = f"开发节点第 {r + 1} 行：请填写节点名称"
                break
            d = pdate(date_) if date_ else None
            if date_ and not d:
                err = f"开发节点第 {r + 1} 行：日期「{date_}」不合法，请按 yyyy-MM-dd 填写或留空"
                break
            out.append(Milestone(name, d.isoformat() if d else "", note, done, deliv))
        return out, err

    def _clear_name_error(self):
        if not hasattr(self, "error_label"):      # 控件还没建完（构造期间触发 textChanged）
            return
        self.edits["name"].setStyleSheet("")
        if self.error_label.text() == "请填写项目名称":
            self.error_label.setText("")
            self.error_label.setVisible(False)

    def _show_error(self, text: str):
        """在表单下方显示校验 / 保存失败的原因，对话框保持打开、内容原样保留。"""
        self.error_label.setText(text)
        self.error_label.setVisible(True)
        self.error_label.setWordWrap(True)

    def _create(self):
        if self.error_label.text():
            self.error_label.setText("")          # 上一次的报错先清掉，免得改了还挂着旧原因
            self.error_label.setVisible(False)
        name = self.edits["name"].text().strip()
        if not name:
            self.edits["name"].setStyleSheet(f"border-color: {C['danger']};")
            self._show_error("请填写项目名称")
            self.edits["name"].setFocus()
            return
        self.parts = parse_parts(self.parts_edit.toPlainText())
        dup = _first_duplicate([p.part_no for p in self.parts])
        if dup:
            self._show_error(f"零件号 {dup} 在零件清单中重复，请删除重复的行后再保存。")
            self.parts_edit.setFocus()
            return
        self.milestones, err = self._read_milestones()
        if err:
            self._show_error(err)
            return
        isr = self.edits["mold_isr"].text().strip()
        if isr and pdate(isr) is None:
            self._show_error(
                f"认可时间「{isr}」不是有效的日期，请按 yyyy-MM-dd 填写（如：2026-12-31），或留空。")
            self.edits["mold_isr"].setFocus()
            return
        fields = {k: e.text().strip() for k, e in self.edits.items()}
        fields["status"] = self.status_combo.currentText()
        if self.project is not None and not self._status_changed:
            # 编辑时用户没动状态：不下发状态字段，库里的原状态（含「未登记」）保持不变
            fields.pop("status", None)
        self.fields = fields
        if self._save is not None:
            try:
                self.saved_project = self._save(fields, self.parts, self.milestones)
            except Exception as exc:      # noqa: BLE001  保存失败不得关掉对话框
                self._show_error(_save_error_text(exc))
                return
        self.accept()


class MainWindow(QWidget):
    """项目库页面（嵌入 ShellWindow）。"""

    project_deleted = Signal(int)          # 项目 id；外壳据此刷新其他页面

    def __init__(self, db: ProjectDatabase, root: Path, srm_store=None, parent=None):
        super().__init__(parent)
        self.db = db
        self.root = Path(root)
        self.srm_store = srm_store      # Valeo 门户数据（同一个库文件，只读）
        self._srm_stamp = None
        self._srm_map: dict[str, dict] = {}
        self.scanner = Scanner(db, self.root)
        self.search = SearchService(db)
        self.archiver = Archiver(db, self.root)
        self.current: Project | None = None
        self._sync_worker: Worker | None = None
        self._sync_again = False       # 同步进行中又来了请求：这一轮做完紧接着再做一轮
        self._list_stamp = None
        self._detail_stamp = None
        self._rebuilding = False          # 正在重建列表卡片：期间忽略 QListWidget 的选中信号
        self._file_hits: dict[int, list[str]] = {}     # 当前搜索词在各项目里命中的文件
        self._save_warned: set[tuple[str, int]] = set()  # 已弹过保存失败提示的（类别, 项目 id）

        self._build_ui()
        self._refresh_list()
        # 启动时不等磁盘：先按现有索引显示，磁盘上的变化在后台同步，有变化再刷新
        QTimer.singleShot(0, self.sync_in_background)

    def _build_ui(self):
        """项目库骨架：左侧项目列表、右侧详情（零件 / 门户进度 / 节点 / 备注）。"""
        body_layout = QVBoxLayout(self)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)

        # ---------- 工具行 ----------
        toolbar = QWidget()
        bar = QHBoxLayout(toolbar)
        bar.setContentsMargins(16, 10, 16, 10)
        bar.setSpacing(10)

        self.btn_new = QPushButton("＋ 新建项目")
        self.btn_new.setObjectName("accent")
        self.btn_new.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_new.clicked.connect(self._new_project)

        self.btn_srm = QPushButton("从门户导入")
        self.btn_srm.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_srm.clicked.connect(self._import_from_srm)

        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("search")
        self.search_edit.setPlaceholderText("搜索项目、零件号、代号、客户…")
        self.search_edit.setFixedHeight(H["lg"])
        self.search_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.search_edit.setClearButtonEnabled(True)

        self.status_filter = QComboBox()
        self.status_filter.addItems([ALL_STATUS, *PROJECT_STATUSES, "未登记"])
        self.status_filter.setFixedHeight(H["lg"])
        self.status_filter.setAccessibleName("按状态筛选项目")
        self.status_filter.setToolTip("按状态筛选项目列表")

        bar.addWidget(self.btn_new)
        bar.addWidget(self.btn_srm)
        bar.addStretch(1)
        bar.addWidget(self.search_edit, 3)
        bar.addStretch(1)
        bar.addWidget(self.status_filter)
        body_layout.addWidget(toolbar)

        self.btn_sync = QPushButton("同步")     # 已不扫描磁盘，仅保留引用
        self.btn_sync.hide()

        # ---------- 两区 ----------
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(8)
        splitter.setStyleSheet("QSplitter::handle { background: transparent; }")
        # 拖动分隔条时要同时重排左侧上百张项目卡片，实时重排每次 20ms+ 会明显卡顿；
        # 改成拖动时只画一条分隔线、松开鼠标再应用宽度（Windows 资源管理器同款行为）。
        splitter.setOpaqueResize(False)

        list_panel = QWidget()
        list_layout = QVBoxLayout(list_panel)
        list_layout.setContentsMargins(0, 0, 0, 0)
        list_layout.setSpacing(6)
        self.list_title = QLabel("")
        self.list_title.setTextFormat(Qt.TextFormat.PlainText)
        self.list_title.setStyleSheet(f"font-size: 12px; font-weight: 600; color: {C['text_sub']}; padding-left: 10px;")
        list_layout.addWidget(self.list_title)
        self.project_list = QListWidget()
        self.project_list.setCursor(Qt.CursorShape.PointingHandCursor)
        # 列表宽度变化后重算卡片高度（防抖，拖动窗口时不做无谓重排）
        self._resnap_timer = QTimer(self)
        self._resnap_timer.setSingleShot(True)
        self._resnap_timer.setInterval(180)
        self._resnap_timer.timeout.connect(self._resnap_cards)
        self.project_list.installEventFilter(self)
        self.project_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.project_list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.project_list.itemClicked.connect(self._on_select)
        # 右键菜单：删除项目。删除前项目的全部资料和备注图片先进回收站，可恢复
        self.project_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.project_list.customContextMenuRequested.connect(self._list_menu)
        # 键盘上下键 / 程序化切换也要更新详情（itemClicked 只在鼠标点击时触发）
        # 重建卡片期间 QListWidget 会把选中行复位到第一行，那个信号不能当成用户的选择，
        # 否则刷新一下详情就跳到别的项目（当前项目的内容与库里对不上）。
        self.project_list.currentItemChanged.connect(
            lambda cur, _prev: self._on_select(cur) if cur and not self._rebuilding else None)
        list_layout.addWidget(self.project_list, 1)
        splitter.addWidget(list_panel)

        self.detail = DetailPanel()
        self.detail.part_edit_requested.connect(self._edit_part)
        self.detail.notes_changed.connect(self._save_notes)
        self.detail.fee_changed.connect(self._save_fees)
        self.detail.milestone_toggled.connect(self._toggle_milestone)
        # 详情内容（零件、门户进度、节点、模具）高度可变：包一层滚动区，
        # 窗口矮时滚动查看，而不是把零件行压扁
        self.detail_scroll = QScrollArea()
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.detail_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.detail_scroll.setWidget(self.detail)
        splitter.addWidget(self.detail_scroll)

        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([320, 880])
        body_layout.addWidget(splitter, 1)

        # ---------- 状态栏 ----------
        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)   # 会拼节点名等用户字段
        self.status_label.setStyleSheet(f"color: {C['text_faint']}; font-size: 12px; padding: 4px 16px;")
        body_layout.addWidget(self.status_label)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(250)
        self._debounce.timeout.connect(self._refresh_list)
        self.search_edit.textChanged.connect(lambda: self._debounce.start())
        self.status_filter.currentTextChanged.connect(lambda _: self._refresh_list())
        self.project_list.itemDoubleClicked.connect(self._on_item_double_clicked)

    # 由外壳挂上（DataVersion）；单独构造时为 None，表示每次都刷新
    version = None
    #: 后台同步改动了索引。其它页面据此立即刷新（版本号已递增，不刷新的话下次切过去也会刷新）
    synced = Signal()

    def refresh(self):
        """页面被切到时调用。

        先按现有索引刷新（不读磁盘，很快）；磁盘上的变化交给后台同步，同步到有变化时再刷新一次。
        """
        self._flush_detail()                   # 重建详情之前先把未落库的输入写掉
        self._sync_isr_status()
        self._refresh_list()
        if self.current is not None:
            self.select_project_by_id(self.current.id, rescan=False)
        self.sync_in_background()

    def select_project_by_id(self, project_id: int, rescan: bool = True):
        if rescan:
            self.search_edit.clear()
            self.status_filter.setCurrentText(ALL_STATUS)
            self._debounce.stop()
            self._refresh_list()
        for i in range(self.project_list.count()):
            widget = self.project_list.itemWidget(self.project_list.item(i))
            if widget.project.id == project_id:
                self.project_list.setCurrentRow(i)
                self._select_project(widget.project)
                return

    # ---------- 数据同步 ----------

    def sync_in_background(self, notify: bool = False):
        """项目不再有文件夹，也不再扫描磁盘；保留方法供按钮与外壳调用。"""
        if notify:
            self.status_label.setText("项目信息保存在数据库，无需扫描磁盘")

    def _sync(self, silent=False):
        """手动同步入口（按钮 / 外部调用）：在后台执行。"""
        self.sync_in_background(notify=not silent)

    # ---------- 数据刷新 ----------

    def _clear_cards(self):
        """清空列表前先销毁挂在 item 上的卡片。

        QListWidget.clear() 只删 item，setItemWidget 挂上去的控件不会跟着销毁，
        每刷新一次就留下几十个孤儿 QLabel。实测连续刷新 60 轮，
        Python 侧累积 6960 个 QLabel、RSS 涨 200 MB（C++ 侧已销毁，
        但 Python wrapper 被闭包引用链拖着不释放）。
        """
        lst = self.project_list
        for i in range(lst.count()):
            item = lst.item(i)
            w = lst.itemWidget(item) if item is not None else None
            if w is not None:
                w.hide()
                w.deleteLater()
        lst.clear()

    def _refresh_list(self):
        """按搜索词和状态筛选重建项目卡片；数据未变时跳过。"""
        query = self.search_edit.text().strip()
        status = "" if self.status_filter.currentText() == ALL_STATUS else self.status_filter.currentText()
        if is_unchanged(self.version, self._list_stamp, query, status):
            return                      # 数据和搜索条件都没变，卡片原样保留
        self._list_stamp = stamp_of(self.version, query, status)
        projects, hits = self.search.search_with_files(query, status=status)
        self._file_hits = {pid: h.paths for pid, h in hits.items()}
        self._rebuilding = True
        try:
            self._clear_cards()
            # 卡片高度统一：先按列表实际宽度算每张卡需要的高度，取最大值作为所有卡片的高度。
            # 直接用 sizeHint 不行——它按「理想宽度」算，长项目名换行数不同，卡片就会高低不齐。
            width = self._card_width()
            cards: list[tuple[ProjectCard, int]] = []
            for p in projects:
                card = ProjectCard(p, hits.get(p.id), query=query)
                cards.append((card, self._card_height(card, width)))
            height = max((h for _, h in cards), default=0)
            for card, _h in cards:
                item = QListWidgetItem(self.project_list)
                item.setSizeHint(QSize(0, height))
                self.project_list.addItem(item)
                self.project_list.setItemWidget(item, card)
            if not projects:
                # 有搜索词时不能说「还没有项目」——项目明明在，只是没匹配上，
                # 会让人以为数据丢了、跑去重复新建
                if query or status:
                    state = EmptyState("🔍", "没有匹配的项目", "请调整搜索词或状态筛选")
                else:
                    state = EmptyState(
                        "📁", "还没有项目",
                        "点击下方按钮新建；若已同步过「Valeo 门户」，也可用「从门户导入」批量建项目",
                        "＋ 新建项目")
                    state.btn.clicked.connect(self._new_project)
                tip = QListWidgetItem(self.project_list)
                tip.setFlags(Qt.ItemFlag.NoItemFlags)
                tip.setSizeHint(QSize(0, 150))
                self.project_list.addItem(tip)
                self.project_list.setItemWidget(tip, state)
        finally:
            self._rebuilding = False
        self.list_title.setText(f"项目（{len(projects)}）")
        self.status_label.setText(f"{len(projects)} 个项目")
        if self.current is None and projects:
            self.project_list.setCurrentRow(0)
            self._select_project(projects[0])
        self._sync_selection(projects)

    def _sync_selection(self, projects: list[Project]):
        """列表重建后处理选中状态，让详情与列表始终一致。

        - 当前项目还在列表里：保持选中；
        - 当前项目不在结果里（搜索词/状态筛选把它过滤掉，或已被删除）：
          自动选中第一个结果，详情不能还显示已过滤掉的项目；
        - 结果为空：清空详情。
        """
        ids = [p.id for p in projects]
        if self.current is not None and self.current.id in ids:
            self.project_list.setCurrentRow(ids.index(self.current.id))
            self._select_project(self.current)
        elif projects:
            self.project_list.setCurrentRow(0)
            self._select_project(projects[0])
        else:
            # 结果为空：详情面板要清掉，否则标题写「项目（0）」右边还显示着上一个项目
            self.current = None
            self._flush_detail()            # 清掉之前先把还没落库的输入写掉
            self.detail.clear_project()

    def _list_menu(self, pos):
        item = self.project_list.itemAt(pos)
        widget = self.project_list.itemWidget(item) if item else None
        project = getattr(widget, "project", None) if widget else None
        if project is None:
            return
        menu = QMenu(self)
        act_open = menu.addAction("打开")
        act_copy = menu.addAction("复制项目…")
        act_del = menu.addAction("删除项目…")
        chosen = menu.exec(self.project_list.mapToGlobal(pos))
        if chosen is act_open:
            self._on_select(item)
        elif chosen is act_copy:
            self._copy_project(project)
        elif chosen is act_del:
            self._delete_project(project)

    def _copy_project(self, project: Project):
        from PySide6.QtWidgets import QInputDialog
        default = f"{(project.name or project.display_name).strip()} - 副本"
        name, ok = QInputDialog.getText(self, "复制项目", "副本名称：", text=default)
        if not ok or not name.strip():
            return
        try:
            new = self.db.copy_project(project.id, name.strip())
        except ValueError as exc:
            Msg.warn(self, "无法复制", str(exc))
            return
        except Exception as exc:      # noqa: BLE001  副本失败不拖垮软件
            Msg.error(self, "复制失败", explain(exc))
            return
        self._list_stamp = None
        self._detail_stamp = None
        self.refresh()
        Msg.info(self, "已复制项目",
                 f"已创建「{new.name}」。项目编号和状态已清空，零件、节点与模具信息沿用原项目。")

    def _delete_project(self, project: Project):
        # 删除前先把还没落库的输入（备注、模具费用比例）写掉：否则从数据库取到的
        # 「最新」也不含刚写的内容，回收站里存的就是缺备注的快照。
        self._flush_detail()
        latest = self.db.get_project(project.id)
        if latest is None:
            # 列表卡片是旧的（项目其实已不在库里）：不删任何东西，只把列表刷新到最新
            self._list_stamp = None
            self._detail_stamp = None
            self.current = None
            self.detail.clear_project()
            self.refresh()
            Msg.info(self, "删除项目", "该项目已不在项目库中，列表已刷新。")
            return
        if not Msg.ask(
                self, "删除项目",
                f"确定删除项目「{latest.name}」？\n\n"
                f"项目资料（{len(latest.parts)} 个零件、{len(latest.milestones)} 个开发节点、"
                f"{len(latest.note_items)} 条备注）会移入回收站，"
                "可以在「设置 → 回收站」中恢复。",
                yes="删除", no="取消", danger=True):
            return
        images = [rel for note in latest.note_items for rel in note.images if rel]
        meta = dict(latest.to_meta)
        meta["id"] = latest.id
        # 顺序：回收站记录写成功 → 删除数据库记录 → 最后搬走配图。
        # 回收站写入失败就什么都不删；数据库删除失败时项目资料仍在回收站里。
        # 上次可能「回收站写成功、数据库删除失败」后用户重试：同 id 的条目已存在，
        # 不能重复写第二条（恢复时任选其一，另一条会成为孤儿），直接复用那一条。
        entry = next((m for m in trash_entries(self.root)
                      if m.get("kind") == "project"
                      and (m.get("data") or {}).get("id") == latest.id), None)
        try:
            if entry is None:
                entry = trash_put(self.root, "project", latest.name, meta, by="项目库")
        except Exception as exc:              # noqa: BLE001  回收站写不进去时必须停下
            Msg.error(self, "删除失败", f"项目没有删除：\n{explain(exc)}")
            return
        try:
            self.db.delete_project(latest.id)
        except (OSError, ValueError, sqlite3.Error) as exc:
            Msg.error(self, "删除失败",
                      f"项目没有从项目库中删除：\n{explain(exc)}\n\n"
                      "项目资料已保存在回收站中，可在「设置 → 回收站」查看。")
            return
        lost = _move_files_into_trash(self.root, entry, images)
        self._list_stamp = None
        self._detail_stamp = None
        self.current = None
        self.detail.clear_project()
        self.refresh()
        self.project_deleted.emit(latest.id)
        if lost:
            tips = "\n".join(lost[:5]) + ("\n……" if len(lost) > 5 else "")
            Msg.warn(self, "删除项目",
                     f"项目「{latest.name}」已删除并移入回收站，"
                     f"但有 {len(lost)} 张备注配图未能移入回收站，仍留在原位置：\n{tips}\n\n"
                     "可稍后手动处理，或从回收站恢复项目后重新删除。")

    def _on_select(self, item):
        widget = self.project_list.itemWidget(item)
        if widget and getattr(widget, "project", None):
            if self.current is not None and self.current.id != widget.project.id:
                self._flush_detail()           # 切走前把还没落库的备注、费用比例写掉
            self._select_project(widget.project)

    def _select_project(self, project: Project):
        if is_unchanged(self.version, self._detail_stamp, project.id):
            self.current = project
        else:
            self._detail_stamp = stamp_of(self.version, project.id)
            self.current = project
            self.detail.show_project(project, self.root)
            self._apply_srm(project)

    # ---------- Valeo 门户联动 ----------

    def _parts_pool(self) -> list[dict]:
        """零件候选：项目库 + 门户合并，缓存到数据版本或门户同步时间变化为止。

        读取失败时把原因记在 self._pool_errors 里，并且不写缓存：
        下次调用会重试，不会因为一次故障就一直是空清单。
        """
        from projects_core.version import stamp_of
        stamp = (stamp_of(self.version),
                 self.srm_store.get_meta("last_fetch", "") if self.srm_store is not None else "")
        if getattr(self, "_pool_stamp", None) != stamp:
            errors: list[str] = []
            self._pool = collect_parts(self.db, self.srm_store, errors)
            self._pool_errors = errors
            self._pool_stamp = None if errors else stamp
        return getattr(self, "_pool", [])

    def _srm_map_cached(self) -> dict[str, dict]:
        """按零件号索引的门户汇总。数据没变就复用，避免每次选中都重算 1800 条。"""
        if self.srm_store is None:
            return {}
        try:
            stamp = (self.srm_store.get_meta("last_fetch", ""),
                     self.srm_store.conn.total_changes)
            if self._srm_stamp != stamp:
                from projects_core.srm import export as srm_export
                from projects_core.srm.status import part_status_map
                self._srm_map = {a["part_no"]: a for a in srm_export.summarize(self.srm_store)}
                self._part_status = part_status_map(self.srm_store)
                self._srm_stamp = stamp
        except Exception as exc:
            self._srm_map = {}
            self._part_status = {}
            data_error("Valeo 门户数据", exc)
        return self._srm_map

    def _sync_isr_status(self):
        """找出「门户显示全部零件都已 IS 认可」、而项目状态还是「在研」的项目。

        软件不替用户改状态：门户的批准情况只作为提示，显示在项目详情里，
        并在窗口底部提示一次，由用户在「编辑」里决定是否改为「已认可」。
        没有零件号的项目不参与判断。
        """
        if self.srm_store is None:
            return
        try:
            stamp = (self.srm_store.get_meta("last_fetch", ""), self.db.conn.total_changes)
        except Exception:
            return
        if getattr(self, "_isr_stamp", None) == stamp:
            return
        self._isr_stamp = stamp
        self._srm_map_cached()
        status_map = getattr(self, "_part_status", {})
        ready: set[int] = set()
        if status_map:
            from projects_core.srm.status import project_is_approved
            for p in self.db.list_projects():
                if p.part_nos and project_is_approved(p.part_nos, status_map):
                    ready.add(p.id)
        fresh = ready - getattr(self, "_isr_ready", set())
        self._isr_ready = ready
        fresh_names = [p.name for p in self.db.list_projects()
                       if p.id in fresh and p.status == "在研"]
        if fresh_names:
            names = "、".join(fresh_names[:3]) + ("等" if len(fresh_names) > 3 else "")
            notify(f"Valeo 门户显示 {len(fresh_names)} 个项目{('（' + names + '）') if names else ''}"
                   "的零件已全部 IS 认可。项目状态没有自动更改，可在项目详情中确认后手动更新")

    def _apply_srm(self, project: Project):
        """把该零件的门户进度与成熟度状态显示到详情面板。"""
        if self.srm_store is None:
            return
        mapping = self._srm_map_cached()
        self.detail.set_part_status(getattr(self, "_part_status", {}))
        summary = None
        for pn in project.part_nos:
            if pn in mapping:
                summary = mapping[pn]
                break
        if summary is None:
            self.detail.show_srm(None)
            return
        # 未完成事项，按计划完成日期排序，取前几条
        try:
            from projects_core.srm.store import plan_of
            rows = [it for it in self.srm_store.items(summary["process_id"])
                    if it["item_id"] and it["status"] != "APPROVED"]
            items = [{"stage": it["stage"], "name": it["name"], "plan": plan_of(it)[0]}
                     for it in rows]
            items.sort(key=lambda x: (x["plan"] or "9999", x["stage"]))
        except Exception as exc:
            items = []
            data_error("项目的 Valeo 门户进度", exc)
        note = None
        if (getattr(self, "_isr_ready", None) and project.id in self._isr_ready
                and project.status == "在研"):
            note = "门户显示本项目全部零件已 IS 认可。项目状态仍为「在研」，确认无误后可在「编辑」中改为「已认可」。"
        part_nos = project.part_nos
        which = f"零件 {summary['part_no']} · " if len(part_nos) > 1 and summary.get("part_no") else ""
        self.detail.show_srm(summary, items, isr_note=note, scope=which)

    # ---------- 卡片高度 ----------
    def _card_width(self) -> int:
        """卡片可用宽度：列表视口宽减去 QSS 里 item 的左右外边距（6 + 6）。"""
        return max(220, self.project_list.viewport().width() - 12)

    @staticmethod
    def _card_height(card: ProjectCard, width: int) -> int:
        lay = card.layout()
        if lay is not None and lay.hasHeightForWidth():
            h = lay.heightForWidth(width)
        else:
            h = card.sizeHint().height()
        return max(h, 60)

    def _resnap_cards(self):
        """列表宽度变化后重算高度，保证所有卡片始终等高。"""
        n = self.project_list.count()
        if n == 0:
            return
        width = self._card_width()
        heights = []
        for i in range(n):
            wdg = self.project_list.itemWidget(self.project_list.item(i))
            if wdg is None:
                continue
            heights.append(self._card_height(wdg, width))
        if not heights:
            return
        height = max(heights)
        for i in range(n):
            it = self.project_list.item(i)
            if self.project_list.itemWidget(it) is not None and it.sizeHint().height() != height:
                it.setSizeHint(QSize(0, height))

    def eventFilter(self, obj, ev):
        if obj is self.project_list and ev.type() == QEvent.Type.Resize:
            self._resnap_timer.start()
            return False
        return super().eventFilter(obj, ev)

    def _flush_detail(self):
        """重建详情面板之前调用：把面板里还没落库的输入（备注、模具费用比例）写掉。"""
        try:
            self.detail.flush()
        except RuntimeError:                 # 面板已随窗口销毁
            pass

    def _save_failed(self, kind: str, project: Project, title: str, text: str,
                     retry: bool = True):
        """自动保存失败：待保存载荷留在详情面板里定时/切走时重试，这里只提示。

        同一项目同一类输入只弹一次窗（重试失败不再刷屏），状态栏每次都更新；
        保存成功后清除标记，下次失败会重新提示。指纹不更新，避免误判已保存。
        """
        self.status_label.setText(
            f"{title}，内容已保留，将自动重试" if retry else title)
        key = (kind, project.id)
        if key not in self._save_warned:
            self._save_warned.add(key)
            suffix = "\n\n内容已保留，稍后会自动重试保存。" if retry else ""
            Msg.warn(self, title, f"{text}{suffix}")

    def _save_ok(self, kind: str, project: Project):
        """自动保存成功：通知面板清掉待保存登记，并同步刷新指纹避免重建打断输入。

        重试的是已切走的项目时不碰指纹：当前详情不是它，同步了反而会让
        下次刷新误判「没变化」而不重建。
        """
        self.detail.mark_saved(kind, project.id)
        self._save_warned.discard((kind, project.id))
        if self.current is not None and self.current.id == project.id:
            from projects_core.version import stamp_of
            status = "" if self.status_filter.currentText() == ALL_STATUS else self.status_filter.currentText()
            self._list_stamp = stamp_of(self.version, self.search_edit.text().strip(), status)
            self._detail_stamp = stamp_of(self.version, project.id)

    def _save_fees(self, project: Project, values: list[str]):
        """模具费用比例自动保存；同步刷新指纹，避免重建详情打断输入。

        基于数据库里的最新对象写入：面板持有的可能是旧快照，拿旧对象整行写回会把
        数据库里更新的字段一并覆盖掉。
        """
        latest = self.db.get_project(project.id)
        if latest is None:
            # 项目已不存在：无从重试，清掉待保存登记并提示一次，不能静默丢输入
            self.detail.mark_saved("fee", project.id)
            self._save_failed("fee", project, "费用比例保存失败",
                              "该项目已不在项目库中，费用比例未能保存。", retry=False)
            return
        project.mold_fee_ratios = list(values)
        if list(latest.mold_fee_ratios) == list(values):
            self.detail.mark_saved("fee", project.id)
            self._save_warned.discard(("fee", project.id))
            return
        try:
            self.archiver.update_metadata(latest, mold_fee_ratios=values)
        except (ValueError, OSError, sqlite3.Error) as exc:
            self._save_failed("fee", project, "费用比例保存失败", explain_cn(exc))
            return
        self._save_ok("fee", project)

    def dispose(self):
        """窗口关闭或重建前：把输入到一半、还没落库的内容立刻保存。"""
        self._flush_detail()

    def _save_notes(self, project: Project, items):
        """备注自动保存：写库后把两个刷新指纹同步到当前版本。

        不这么做的话，数据一变版本号就变，列表和详情都会重建，
        正在输入的备注框会被换掉、光标跳走。

        写入对象取数据库里的最新一行，只替换备注：面板持有的对象可能是旧快照，
        拿它整行写回会把数据库里更新的零件、节点等字段覆盖成旧值。
        """
        latest = self.db.get_project(project.id)
        if latest is None:
            self.detail.mark_saved("notes", project.id)
            self._save_failed("notes", project, "备注保存失败",
                              "该项目已不在项目库中，备注未能保存。", retry=False)
            return
        project.note_items = list(items)
        try:
            self.archiver.update_metadata(latest, note_items=list(items))
        except (ValueError, OSError, sqlite3.Error) as exc:
            self._save_failed("notes", project, "备注保存失败", explain_cn(exc))
            return
        self._save_ok("notes", project)

    # ---------- 操作 ----------

    def _new_project(self):
        self._flush_detail()                   # 重建列表与详情之前先把未落库的输入写掉
        dlg = NewProjectDialog(self, parts_pool=self._parts_pool(),
                               pool_errors=getattr(self, "_pool_errors", []),
                               save=self._create_project)
        if dlg.exec() != QDialog.DialogCode.Accepted or dlg.saved_project is None:
            return
        p = dlg.saved_project
        # 清掉搜索/状态筛选再选中新项目：否则新项目可能被过滤掉，
        # 或详情显示新项目、列表高亮却还停在旧项目上
        self.select_project_by_id(p.id)

    def _create_project(self, f: dict, parts: list[Part], milestones: list[Milestone]) -> Project:
        """新建项目的保存动作：对话框里调用，失败时异常交给对话框显示。"""
        return self.archiver.create_project(
            f["name"], project_no=f["project_no"], code=f["code"],
            plant=f["plant"], customer=f["customer"], status=f.get("status", "在研"),
            parts=parts, milestones=milestones,
            mold_supplier=f["mold_supplier"], mold_po=f["mold_po"],
            mold_isr=f["mold_isr"])

    def _on_item_double_clicked(self, item):
        """双击列表项进入编辑；空状态提示行没有卡片，不响应。"""
        widget = self.project_list.itemWidget(item) if item is not None else None
        project = getattr(widget, "project", None) if widget is not None else None
        if project is None:
            return
        self.edit_project(project)

    def _edit_part(self, part):
        """点击零件行：补充该零件的名称、尺寸、材料、模具信息。"""
        self._flush_detail()                   # 重建详情之前先把未落库的输入写掉
        if self.current is None:
            return
        proj = self.db.get_project(self.current.id)
        if proj is None:
            return
        idx = next((i for i, p in enumerate(proj.parts)
                    if p.part_no == part.part_no and p.part_name == part.part_name), None)
        if idx is None:
            idx = next((i for i, p in enumerate(proj.parts) if p.part_no == part.part_no), None)
        if idx is None:
            return
        dlg = PartEditDialog(proj.parts[idx], self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        name, size, material, mold = dlg.values()
        proj.parts[idx].part_name = name
        proj.parts[idx].part_size = size
        proj.parts[idx].material = material
        proj.parts[idx].mold = mold
        try:
            self.archiver.update_metadata(proj, parts=proj.parts)
        except (ValueError, OSError, sqlite3.Error) as exc:
            Msg.warn(self, "保存失败", explain_cn(exc))
            return
        # 重建详情会回到顶部：记住当前位置，重建后再还原。
        # 不能只靠 singleShot：控件刚重建时滚动范围还是 0，此时设值会被夹成 0；
        # 等 rangeChanged（布局算完）再定位，并只恢复一次
        sb = self.detail_scroll.verticalScrollBar()
        pos = sb.value()
        self._refresh_list()
        self._select_project(self.db.get_project(proj.id))
        _restore_scroll(sb, pos)

    def _import_from_srm(self):
        """把门户里的项目 / 零件批量导入项目库（只带零件号与名称，细节后补）。"""
        from .srm_import import SrmImportDialog, import_with_progress
        self._flush_detail()                   # 导入会重建列表与详情：先把未落库的输入写掉
        if self.srm_store is None:
            Msg.info(self, "从门户导入",
                                    "尚未接入门户数据，请先在「Valeo 门户」页完成同步。")
            return
        try:
            if not self.srm_store.processes():
                Msg.info(self, "从门户导入",
                                        "门户里还没有零件数据，请先在「Valeo 门户」页完成同步。")
                return
        except Exception as exc:
            Msg.warn(self, "从门户导入", f"读取门户数据失败：{explain_cn(exc)}")
            return

        dlg = SrmImportDialog(self.srm_store, self.db.list_projects(), self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        payload = dlg.selection_payload()
        if not payload:
            return

        try:
            res = import_with_progress(self, self.root, payload)
        except Exception as exc:                       # 读写失败不能静默
            Msg.warn(self, "导入失败", explain_cn(exc))
            return

        self._refresh_list()
        msg = f"新建 {res.created} 个项目，追加 {res.appended} 个项目，共导入零件 {res.parts} 个。"
        if res.cancelled:
            msg += "\n\n已取消：以上为取消前已导入的项目，其余未导入。"
        if res.errors:
            msg += "\n\n以下项目未导入：\n" + "\n".join(res.errors[:8])
            Msg.warn(self, "导入完成", msg)
        else:
            Msg.info(self, "导入完成", msg)

    def new_project_from_draft(self, draft: Project):
        """由外部（Valeo 门户）带初始值打开新建对话框。"""
        self._flush_detail()                   # 重建列表与详情之前先把未落库的输入写掉
        dlg = NewProjectDialog(self, prefill=draft, parts_pool=self._parts_pool(),
                               pool_errors=getattr(self, "_pool_errors", []),
                               save=self._create_project)
        if dlg.exec() != QDialog.DialogCode.Accepted or dlg.saved_project is None:
            return
        p = dlg.saved_project
        self.select_project_by_id(p.id)    # 同新建：清筛选并选中新项目

    def edit_project(self, project: Project):
        self._flush_detail()                   # 保存会重建详情：先把未落库的输入写掉
        latest = self.db.get_project(project.id)
        if latest is None:
            Msg.warn(self, "编辑项目", "该项目已不在项目库中，无法编辑。")
            return

        def _save(fields: dict, parts: list[Part], milestones: list[Milestone]) -> Project:
            return self.archiver.update_metadata(latest, **fields,
                                                parts=parts, milestones=milestones)

        dlg = NewProjectDialog(self, latest, parts_pool=self._parts_pool(),
                               pool_errors=getattr(self, "_pool_errors", []),
                               save=_save)
        if dlg.exec() != QDialog.DialogCode.Accepted or dlg.saved_project is None:
            return
        p = dlg.saved_project
        self._refresh_list()
        self._select_project(self.db.get_project(p.id))

    def _toggle_milestone(self, project: Project, idx: int, done: bool):
        """详情面板勾选节点完成状态：写回 project.json 并刷新索引。"""
        self._flush_detail()                   # 勾选会整块重建详情：先把未落库的输入写掉
        p = self.db.get_project(project.id)
        if p is None or idx >= len(p.milestones):
            return
        p.milestones[idx].done = done
        try:
            self.archiver.update_metadata(p, milestones=p.milestones)
        except (ValueError, OSError, sqlite3.Error) as exc:
            Msg.warn(self, "保存失败", explain_cn(exc))
            return
        self._refresh_list()
        self._select_project(self.db.get_project(p.id))
        m = p.milestones[idx]
        self.status_label.setText(f"{m.name} 已标记为{'已完成' if done else '未完成'}")
