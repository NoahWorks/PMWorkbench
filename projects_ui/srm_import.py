"""从 Valeo 门户导入项目 / 零件。

门户里已有「项目 → 零件（含零件名）」这层信息，导入后项目库里就先有了骨架，
开发节点、模具、材料、供应商等细节由用户后续补充。

导入动作本身（建项目 / 追加零件）放在后台线程里跑：一次导入几十个项目时要写
几十份 project.json 并刷新索引，放在界面线程会把窗口卡住且没有任何进度。
后台线程用自己的数据库连接（sqlite 连接不能跨线程用），做完即关。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QHBoxLayout, QHeaderView, QLabel,
    QProgressBar, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from projects_core.archiver import Archiver
from projects_core.database import ProjectDatabase
from projects_core.errtext import explain
from projects_core.models import Part
from .theme import C
from .worker import Worker


class SrmImportDialog(QDialog):
    """列出门户里的项目，勾选后导入成项目库里的项目。"""

    def __init__(self, srm_store, projects, parent=None):
        super().__init__(parent)
        self.setWindowTitle("从 Valeo 门户导入")
        self.resize(880, 560)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self._plans: list[dict] = []
        self._build(projects)
        self._load(srm_store, projects)

    # ---------------------------------------------------------------- 界面
    def _build(self, projects):
        """对话框骨架：按门户项目分组的勾选列表。"""
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 18, 24, 18)
        lay.setSpacing(10)

        tip = QLabel(
            "勾选要导入的项目。导入时自动带上门户里的零件号与零件名称，"
            "开发节点、模具、材料、供应商等信息可在导入后补充。")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"color: {C['text_sub']}; font-size: 12px;")
        lay.addWidget(tip)

        self.tb = QTableWidget(0, 6)
        self.tb.setHorizontalHeaderLabels(["", "门户项目", "零件", "已导入", "待导入", "处理方式"])
        self.tb.verticalHeader().setVisible(False)
        self.tb.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.tb.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tb.setAlternatingRowColors(True)
        h = self.tb.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.tb.setColumnWidth(0, 34)
        h.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.tb.setColumnWidth(1, 260)
        h.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        h.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.tb.setColumnWidth(3, 70)
        h.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.tb.setColumnWidth(4, 70)
        h.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.tb.setColumnWidth(5, 190)
        lay.addWidget(self.tb, 1)

        row = QHBoxLayout()
        self.lb_sum = QLabel("")
        self.lb_sum.setStyleSheet(f"color: {C['text_sub']}; font-size: 12px;")
        row.addWidget(self.lb_sum)
        row.addStretch()
        self.btn_all = QPushButton("全选")
        self.btn_none = QPushButton("全不选")
        for b in (self.btn_all, self.btn_none):
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            row.addWidget(b)
        lay.addLayout(row)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("导入")
        ok.setObjectName("accent")
        ok.clicked.connect(self.accept)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        lay.addLayout(btns)

        self.btn_all.clicked.connect(lambda: self._check_all(True))
        self.btn_none.clicked.connect(lambda: self._check_all(False))

    def _check_all(self, on: bool):
        for r, p in enumerate(self._plans):
            if not p["importable"]:
                continue
            self.tb.item(r, 0).setCheckState(
                Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        self._update_sum()

    # ---------------------------------------------------------------- 数据
    def _load(self, srm_store, projects):
        """读门户数据，按零件号归属判断每组是新建、追加还是跳过。"""
        groups: dict[str, list[tuple[str, str]]] = {}
        order: list[str] = []
        for p in srm_store.processes():
            name = (p["project"] or "").strip() or "（未标注项目）"
            if name not in groups:
                groups[name] = []
                order.append(name)
            part_no = (p["part_no"] or "").strip()
            if part_no:
                groups[name].append((part_no, (p["part_name"] or p["part_desc"] or "").strip()))

        owner: dict[str, object] = {}
        for proj in projects:
            for pn in proj.part_nos:
                owner[pn] = proj

        self.tb.setRowCount(0)
        self._plans = []
        for name in order:
            parts = groups[name]
            if not parts:
                continue
            owned = {pn: owner[pn] for pn, _ in parts if pn in owner}
            missing = [(pn, nm) for pn, nm in parts if pn not in owner]
            owners = {id(p): p for p in owned.values()}
            if not missing:
                action, kind = "已全部导入", "skip"
                why = "该项目的全部零件已在项目库中，无需导入。"
            elif not owners:
                action, kind = "新建项目", "new"
                why = ""
            elif len(owners) == 1:
                proj = next(iter(owners.values()))
                action, kind = f"追加到「{proj.name}」", "append"
                why = ""
            else:
                names = "、".join(sorted({p.name for p in owners.values()}))
                action, kind = "零件分属多个项目，跳过", "skip"
                why = (f"该组的零件已分别登记在项目「{names}」中，无法确定导入目标，"
                       "因此跳过；如需导入，请先在项目库中调整零件归属。")
            self._plans.append({"name": name, "parts": parts, "missing": missing,
                                "action": action, "kind": kind, "why": why,
                                "importable": kind in ("new", "append"),
                                "target": next(iter(owners.values()), None)})

        # 待导入多的排前面，已导入的沉底
        self._plans.sort(key=lambda p: (p["kind"] == "skip", -len(p["missing"])))
        self.tb.setRowCount(len(self._plans))
        for r, p in enumerate(self._plans):
            chk = QTableWidgetItem()
            if p["importable"]:
                chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
                chk.setCheckState(Qt.CheckState.Checked)
            else:
                # 跳过的行不可勾选：勾上了也不会导入，只会让人以为已经导入
                chk.setFlags(Qt.ItemFlag.NoItemFlags)
                chk.setCheckState(Qt.CheckState.Unchecked)
            self.tb.setItem(r, 0, chk)

            it = QTableWidgetItem(p["name"])
            it.setToolTip(p["name"])
            self.tb.setItem(r, 1, it)

            names = "、".join(f"{pn} {nm}" for pn, nm in p["parts"])
            it = QTableWidgetItem(f"{len(p['parts'])} 个")
            it.setToolTip(names)
            self.tb.setItem(r, 2, it)

            it = QTableWidgetItem(str(len(p["parts"]) - len(p["missing"])))
            it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.tb.setItem(r, 3, it)

            it = QTableWidgetItem(str(len(p["missing"])))
            it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if p["missing"]:
                it.setForeground(QColor(C["success"]))          # 用调色板取色，固定色在深色下看不清
            self.tb.setItem(r, 4, it)

            it = QTableWidgetItem(p["action"])
            if p["kind"] == "skip":
                it.setForeground(QColor(C["text_faint"]))
            if p["why"]:
                it.setToolTip(p["why"])
            self.tb.setItem(r, 5, it)

        self.tb.itemChanged.connect(lambda *_: self._update_sum())
        self._update_sum()

    def _update_sum(self):
        sel = self.selection()
        n_new = sum(1 for p, _ in sel if p["kind"] == "new")
        n_app = sum(1 for p, _ in sel if p["kind"] == "append")
        n_part = sum(len(p["missing"]) for p, _ in sel)
        self.lb_sum.setText(
            f"已选 {len(sel)} 个项目　·　新建 {n_new} 个　·　追加 {n_app} 个　·　零件 {n_part} 个")

    def selection(self) -> list[tuple[dict, list[tuple[str, str]]]]:
        out = []
        for r, p in enumerate(self._plans):
            it = self.tb.item(r, 0)
            if not p["importable"] or not p["missing"]:
                continue
            if it and it.checkState() == Qt.CheckState.Checked:
                out.append((p, p["missing"]))
        return out

    def parts_of(self, missing: list[tuple[str, str]]) -> list[Part]:
        return [Part(part_no=pn, part_name=nm) for pn, nm in missing]

    def selection_payload(self) -> list[dict]:
        """选中的导入计划，转成纯数据（不含 Qt 对象），可直接传给后台线程。"""
        out = []
        for plan, missing in self.selection():
            target = plan.get("target")
            out.append({
                "name": plan["name"],
                "kind": plan["kind"],
                "target_id": getattr(target, "id", None),
                "parts": [tuple(x) for x in missing],
            })
        return out


@dataclass
class ImportResult:
    """一次批量导入的结果。"""
    created: int = 0            # 新建的项目数
    appended: int = 0           # 追加零件的项目数
    parts: int = 0              # 导入的零件数
    errors: list[str] = field(default_factory=list)   # 「项目名：原因」
    cancelled: bool = False


def import_selection(db_root, selection: list[dict], progress=None,
                     cancelled=None) -> ImportResult:
    """把选中的门户项目批量导入项目库（可在后台线程调用）。

    db_root：数据目录（项目库 projects.db 所在目录）。后台线程自己开连接，
    不碰界面线程的连接。
    progress(done, total, 当前项目)；cancelled() 为真时立即停手，已导入的不回滚
    （每个项目各自是一次完整写入，停在中途不会留下半个项目）。
    """
    res = ImportResult()
    if not selection:
        return res
    db = ProjectDatabase(Path(db_root))
    try:
        arch = Archiver(db, Path(db_root))
        total = len(selection)
        for i, plan in enumerate(selection):
            if cancelled is not None and cancelled():
                res.cancelled = True
                break
            if progress:
                progress(i, total, plan.get("name") or "")
            parts = [Part(part_no=str(pn), part_name=str(nm))
                     for pn, nm in (plan.get("parts") or [])]
            try:
                if plan.get("kind") == "new":
                    arch.create_project(plan["name"], customer="Valeo",
                                        status="在研", parts=parts)
                    res.created += 1
                elif plan.get("kind") == "append":
                    proj = db.get_project(plan.get("target_id"))
                    if proj is None:
                        raise ValueError("目标项目已不存在")
                    arch.update_metadata(proj, parts=list(proj.parts) + parts)
                    res.appended += 1
                else:
                    # 标着「跳过」的行不应出现在选择结果里；真出现了宁可报错也不乱追加
                    raise ValueError("该组被标记为跳过，未导入")
                res.parts += len(parts)
            except Exception as exc:                   # noqa: BLE001  单个项目失败不影响其余
                res.errors.append(f"{plan.get('name')}：{explain(exc)}")
        if progress:
            progress(total if not res.cancelled else i, total, "")
        return res
    finally:
        try:
            db.close()
        except Exception:                              # noqa: BLE001  关闭失败不影响结果
            pass


class _ImportProgress(QDialog):
    """导入进度：进度条 + 当前项目 + 取消按钮（关闭等同取消）。"""

    def __init__(self, parent, total: int):
        super().__init__(parent)
        self.setWindowTitle("从 Valeo 门户导入")
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.setModal(True)
        self.setMinimumWidth(380)
        self.cancel_ev = threading.Event()
        self._finished = False          # 导入真正结束（done 回调到达）后才允许关闭
        self.result = None
        self.err = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 18)
        lay.setSpacing(12)
        self.lb = QLabel(f"正在导入 {total} 个项目…")
        self.lb.setTextFormat(Qt.TextFormat.PlainText)   # 进度里含门户项目名等用户数据
        self.lb.setWordWrap(True)
        lay.addWidget(self.lb)
        self.bar = QProgressBar()
        self.bar.setRange(0, max(1, total))
        self.bar.setValue(0)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(8)
        lay.addWidget(self.bar)
        row = QHBoxLayout()
        row.addStretch()
        self.btn = QPushButton("取消")
        self.btn.clicked.connect(self._cancel)
        row.addWidget(self.btn)
        lay.addLayout(row)

    def _cancel(self):
        self.cancel_ev.set()
        self.lb.setText("正在取消…已导入的项目会保留。")
        self.btn.setEnabled(False)

    def on_progress(self, done: int, total: int, current: str):
        self.bar.setRange(0, max(1, total))
        self.bar.setValue(done)
        if current:
            self.lb.setText(f"正在导入：{current}（{done + 1}/{total}）")

    def on_done(self, result, err):
        """导入结束回调（绑定方法 + 排队连接，保证在界面线程执行）。"""
        self.result, self.err = result, err
        self._finished = True
        self.accept()

    def _request_cancel(self):
        self.cancel_ev.set()
        self.lb.setText("正在取消…已导入的项目会保留。")
        self.btn.setEnabled(False)

    def reject(self):
        # 导入未结束时 Esc/关闭只表示取消：进度框必须留到 done 回调安全收尾，
        # 否则对话框先销毁、后台还在写数据，回调只能访问已销毁的控件
        if not self._finished:
            self._request_cancel()
            return
        super().reject()

    def closeEvent(self, ev):  # noqa: N802  Qt 接口名
        if not self._finished:
            self._request_cancel()
            ev.ignore()
            return
        super().closeEvent(ev)


def import_with_progress(parent, db_root, selection: list[dict]) -> ImportResult:
    """带进度、可取消地执行批量导入（界面线程只等结果，窗口不冻结）。

    调用方拿到 ImportResult 后自己刷新项目列表并提示结果。
    """
    if not selection:
        return ImportResult()
    dlg = _ImportProgress(parent, len(selection))
    w = Worker(import_selection, str(db_root), selection, cancel=dlg.cancel_ev)
    w.bind_progress()
    # 回调接绑定方法并显式排队到界面线程：接闭包没有接收者对象，
    # 会在子线程里直接改界面（accept、改文字），跨版本行为也不一致
    w.progress.connect(dlg.on_progress, Qt.ConnectionType.QueuedConnection)
    w.done.connect(dlg.on_done, Qt.ConnectionType.QueuedConnection)
    w.start()
    dlg.exec()                          # 导入结束（或取消后收尾完成）才返回
    # 兜底：done 信号若还排在事件队列里，一边等线程结束一边转事件循环，
    # 不能把还没收到的结果当成「已取消、导入 0 个」返回
    while not dlg._finished:
        w.wait(100)
        QApplication.processEvents()
    if dlg.err is not None:
        raise dlg.err
    return dlg.result if dlg.result is not None else ImportResult(cancelled=True)
