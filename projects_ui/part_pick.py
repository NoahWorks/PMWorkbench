"""零件号选择：把「项目库」和「Valeo 门户」两处的零件合成一份清单，供各处下拉选择。

门户里的零件是权威来源（Valeo 发过来的项目就是这个零件清单），项目库里的零件是
本地已立项的。两边按零件号合并，同号以项目库的名称优先（本地可能改过中文名）。

用法：
    parts = collect_parts(db, srm_store)          # [{"no":..., "name":..., "project":..., "src":...}]
    attach_part_completer(line_edit, parts)       # 输入框补全
    dlg = PartPickDialog(parts, parent)           # 多选对话框
"""

from __future__ import annotations

from PySide6.QtCore import QStringListModel, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCompleter, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from .theme import C
from .widgets import explain_cn

SRC_TEXT = {"project": "项目库", "srm": "门户", "both": "项目库 · 门户"}


# ---------------------------------------------------------------- 公共解析与去重
# 零件文本框（保存时解析）与零件选择弹窗（去重）必须用同一套规则，
# 否则会出现「弹窗里看着不重复、保存时却报零件号重复」。

def part_key(no: str) -> str:
    """零件号去重键：去首尾空白、统一小写。判定「是不是同一个零件」一律用它。"""
    return (no or "").strip().lower()


def split_part_line(line: str, n: int = 3) -> list[str]:
    """拆一行零件：半角 | 与全角 ｜ 都算分隔符；没有竖线时按两个以上空格拆；不足补空。"""
    text = (line or "").replace("｜", "|")
    if "|" in text:
        parts = [x.strip() for x in text.split("|")]
    else:
        parts = [x for x in text.split("  ") if x.strip()]
    return (parts + [""] * n)[:n]


def parse_part_lines(text: str) -> list[tuple[str, str, str]]:
    """把零件文本框的内容解析成 [(零件号, 名称, 尺寸)]；空行忽略。"""
    out: list[tuple[str, str, str]] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        no, name, size = split_part_line(line)
        if no or name:
            out.append((no, name, size))
    return out


def merge_picked_lines(text: str, picked: list[dict]) -> tuple[str, int]:
    """把选中的零件追加到文本框内容后面；零件号已存在的不重复加。

    返回 (新的文本, 新增条数)。去重键与保存时的解析完全一致（part_key）。
    """
    have = {part_key(no) for no, _n, _s in parse_part_lines(text) if no}
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    added = 0
    for p in picked or []:
        no = (p.get("no") or "").strip()
        if not no or part_key(no) in have:
            continue
        lines.append(f'{no} | {(p.get("name") or "").strip()}'.rstrip(" |"))
        have.add(part_key(no))
        added += 1
    return "\n".join(lines), added


def collect_parts(db=None, srm_store=None, errors: list[str] | None = None) -> list[dict]:
    """合并项目库与门户的零件清单，按零件号去重。

    errors 传入一个列表时，读取失败会把中文原因记进去（不静默当空清单）。
    """
    merged: dict[str, dict] = {}
    if db is not None:
        try:
            for p in db.list_projects():
                for part in p.parts:
                    no = (part.part_no or "").strip()
                    if not no:
                        continue
                    merged[part_key(no)] = {
                        "no": no, "name": part.part_name or "",
                        "project": p.name, "src": "project",
                    }
        except Exception as exc:      # noqa: BLE001  读取失败要能说出来
            if errors is not None:
                errors.append(f"项目库的零件清单读取失败：{explain_cn(exc)}")
    if srm_store is not None:
        try:
            for row in srm_store.processes():
                no = (row["part_no"] or "").strip()
                if not no:
                    continue
                name = (row["part_name"] or row["part_desc"] or "").strip()
                key = part_key(no)
                if key in merged:
                    merged[key]["src"] = "both"
                    if not merged[key]["name"]:
                        merged[key]["name"] = name
                    if not merged[key]["project"]:
                        merged[key]["project"] = row["project"] or ""
                else:
                    merged[key] = {
                        "no": no, "name": name,
                        "project": row["project"] or "", "src": "srm",
                    }
        except Exception as exc:      # noqa: BLE001
            if errors is not None:
                errors.append(f"Valeo 门户的零件清单读取失败：{explain_cn(exc)}")
    return sorted(merged.values(), key=lambda d: d["no"])


def part_labels(parts: list[dict]) -> list[str]:
    """补全用的展示文本：「W828602  Link rod Slave 910D」。"""
    return [f'{p["no"]}  {p["name"]}'.strip() for p in parts]


def attach_part_completer(edit: QLineEdit, parts: list[dict]):
    """给输入框挂零件号补全：输入零件号或名称片段都能匹配。"""
    model = QStringListModel(part_labels(parts), edit)
    comp = QCompleter(model, edit)
    comp.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
    comp.setFilterMode(Qt.MatchFlag.MatchContains)
    comp.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
    # 选中后只把零件号填进去，不要把名称一起带进输入框
    comp.activated.connect(lambda text: edit.setText(text.split("  ")[0]))
    edit.setCompleter(comp)
    return comp


class PartPickDialog(QDialog):
    """从项目库 / 门户的零件清单里勾选。用于新建项目时批量带出零件。"""

    def __init__(self, parts: list[dict], parent=None, title="选择零件"):
        super().__init__(parent)
        self.parts = parts
        self.setWindowTitle(title)
        self.setModal(True)
        self.resize(760, 560)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 18, 24, 18)
        lay.setSpacing(10)

        head = QHBoxLayout()
        t = QLabel(title)
        t.setStyleSheet("font-size: 17px; font-weight: 600;")
        head.addWidget(t)
        head.addStretch()
        self.search = QLineEdit()
        self.search.setObjectName("field")
        self.search.setPlaceholderText("搜索零件号 / 名称 / 项目")
        self.search.setFixedWidth(240)
        self.search.textChanged.connect(self._filter)
        head.addWidget(self.search)
        lay.addLayout(head)

        tip = QLabel(f"共 {len(parts)} 个零件，勾选后写入项目的零件清单")
        tip.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        lay.addWidget(tip)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["零件号", "名称", "所属项目", "来源"])
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(0, 130)
        self.table.setColumnWidth(3, 110)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        lay.addWidget(self.table, 1)

        self._fill(parts)

        btns = QHBoxLayout()
        b_all = QPushButton("全选")
        b_all.clicked.connect(lambda: self._check_all(True))
        b_none = QPushButton("全不选")
        b_none.clicked.connect(lambda: self._check_all(False))
        btns.addWidget(b_all)
        btns.addWidget(b_none)
        btns.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("添加所选")
        ok.setObjectName("accent")
        ok.clicked.connect(self.accept)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        lay.addLayout(btns)

    def _fill(self, parts):
        self.table.setRowCount(0)
        for p in parts:
            r = self.table.rowCount()
            self.table.insertRow(r)
            no = QTableWidgetItem(p["no"])
            no.setFlags(no.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            no.setCheckState(Qt.CheckState.Unchecked)
            no.setData(Qt.ItemDataRole.UserRole, p)
            self.table.setItem(r, 0, no)
            self.table.setItem(r, 1, QTableWidgetItem(p["name"]))
            self.table.setItem(r, 2, QTableWidgetItem(p["project"]))
            src = QTableWidgetItem(SRC_TEXT.get(p["src"], p["src"]))
            src.setForeground(QColor(C["text_faint"]))
            self.table.setItem(r, 3, src)

    def _filter(self, text: str):
        kw = text.strip().lower()
        for r in range(self.table.rowCount()):
            row_txt = " ".join(self.table.item(r, c).text() for c in (0, 1, 2)).lower()
            self.table.setRowHidden(r, bool(kw) and kw not in row_txt)

    def _check_all(self, on: bool):
        state = Qt.CheckState.Checked if on else Qt.CheckState.Unchecked
        for r in range(self.table.rowCount()):
            if not self.table.isRowHidden(r):
                self.table.item(r, 0).setCheckState(state)

    def selected(self) -> list[dict]:
        out = []
        seen: set[str] = set()
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it is not None and it.checkState() == Qt.CheckState.Checked:
                data = it.data(Qt.ItemDataRole.UserRole)
                if not isinstance(data, dict):
                    continue
                key = part_key(data.get("no", ""))
                if key in seen:
                    continue
                seen.add(key)
                out.append(data)
        return out
