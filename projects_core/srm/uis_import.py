"""UIS 项目跟踪表解析。

项目经理每周发的《UIS_日期.xlsx》里，第一张表按零件列出 Valeo FDPR 时间。
这里只做一件事：把它读成结构化行，交给界面去和门户数据比对。

列按表头文字找，不写死列号——表头每月会加周次列，但关键字不变。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import chain
from pathlib import Path

from .store import parse_date

# 表头关键字（同一字段可能有中英文两种写法）
HEADER_KEYS = {
    "manager": ("项目经理",),
    "project": ("Project Name", "项目名称"),
    "part_no": ("Part Reference", "零件号"),
    "part_name": ("Part Name", "零件名称"),
    "fpdr": ("Valeo FDPR", "ValeoFDPR"),
}

SHEET_CANDIDATES = ("UIS", "uis")
MAX_EMPTY_RUN = 40          # 连续空行超过这个数就认为表到头了（文件里有上百万个空行）


@dataclass
class UisRow:
    manager: str = ""
    project: str = ""
    part_no: str = ""
    part_name: str = ""
    fpdr: str = ""           # ISO 日期（YYYY-MM-DD），空表示没填

    def to_dict(self) -> dict:
        return {
            "manager": self.manager, "project": self.project,
            "part_no": self.part_no, "part_name": self.part_name, "fpdr": self.fpdr,
        }


def _text(v) -> str:
    if v is None or isinstance(v, bool):
        return ""
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer():
        # 数字型零件号从 Excel 读出是 12345.0，不能带 .0 与门户零件号比对
        return str(int(v))
    return str(v).strip()


def _as_date(v) -> str:
    """把单元格转成 ISO 日期；认不出的留空。"""
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        # 日期单元格丢了数字格式时会读成 Excel 序列号（2026 年约 46000）；
        # 只认合理区间，避免把普通数字误当日期
        if 30000 <= v <= 60000:
            return (date(1899, 12, 30) + timedelta(days=int(v))).isoformat()
        return ""
    d = parse_date(_text(v))
    return d.isoformat() if d else ""


def _norm(s) -> str:
    return _text(s).replace(" ", "").replace("\u3000", "").lower()


def _pick_columns(header: list, sample: list | None = None) -> dict[str, int]:
    """按表头找列号。

    「项目经理」在表里出现两次（左边一个是空的分组列），不能靠位置猜，
    看哪一列在样本数据里真的有值。
    """
    normed = [_norm(h) for h in header]
    sample = sample or []
    out: dict[str, int] = {}
    for field, keys in HEADER_KEYS.items():
        # 表头与关键字完全一致的列优先于仅包含关键字的列
        # （如 "Valeo FDPR" 与 "Valeo FDPR (旧)" 并存时不能选错）
        exact = [i for i, h in enumerate(normed)
                 if any(_norm(k) == h for k in keys)]
        hits = exact or [i for i, h in enumerate(normed)
                         if any(_norm(k) in h for k in keys)]
        if not hits:
            continue
        if len(hits) > 1 and sample:
            hits = [max(hits, key=lambda i: sum(
                1 for r in sample if i < len(r) and _text(r[i])))]
        out[field] = hits[0]
    return out


def load_uis(path: str | Path, sheet: str | None = None) -> tuple[list[UisRow], list[str]]:
    """读取 UIS 表，返回 (行列表, 警告)。找不到表头或没有数据时返回空列表。

    只保留解析后的数据行，不把整张表读进内存：跟踪表里常见上万个空行，
    先 list(iter_rows()) 再过滤会让内存峰值与文件行数成正比（几百 MB 的 xlsx
    读一次就能把机器压住）。样本行与剩余行用 chain 串起来，边读边滤。
    """
    from openpyxl import load_workbook

    path = Path(path)
    wb = load_workbook(path, data_only=True, read_only=True)
    try:
        if not wb.sheetnames:
            return [], ["文件里没有任何工作表。请确认选择的是 UIS 跟踪表。"]
        name = sheet
        if name and name not in wb.sheetnames:
            return [], [f"文件里没有名为「{name}」的工作表。请确认选择的是 UIS 跟踪表。"]
        if not name:
            name = next((s for s in wb.sheetnames if s.strip() in SHEET_CANDIDATES), None)
            name = name or wb.sheetnames[0]
        ws = wb[name]
        it = ws.iter_rows(values_only=True)
        header = list(next(it, []))
        # 先取一小段样本判断「项目经理」该用哪一列，再接着往下读
        sample = []
        for _ in range(80):
            r = next(it, None)
            if r is None:
                break
            sample.append(r)
        cols = _pick_columns(header, sample)
        missing = [f for f in ("manager", "part_no", "fpdr") if f not in cols]
        if missing:
            return [], [f"没有找到这些列：{'、'.join(missing)}。请确认选择的是 UIS 跟踪表。"]

        idx = {f: i for f, i in cols.items()}
        need = max(idx.values()) + 1
        out: list[UisRow] = []
        empty_run = 0
        for raw in chain(sample, it):
            if raw is None:
                empty_run += 1
                if empty_run > MAX_EMPTY_RUN:
                    break
                continue
            vals = list(raw[:need]) + [None] * max(0, need - len(raw))
            part_no = _text(vals[idx["part_no"]])
            if not part_no:
                empty_run += 1
                if empty_run > MAX_EMPTY_RUN:
                    break
                continue
            empty_run = 0
            out.append(UisRow(
                manager=_text(vals[idx["manager"]]) if "manager" in idx else "",
                project=_text(vals[idx["project"]]) if "project" in idx else "",
                part_no=part_no,
                part_name=_text(vals[idx["part_name"]]) if "part_name" in idx else "",
                fpdr=_as_date(vals[idx["fpdr"]]) if "fpdr" in idx else "",
            ))
        return out, []
    finally:
        wb.close()


def managers(rows: list[UisRow]) -> list[tuple[str, int]]:
    """[(项目经理, 行数)]，按行数降序。"""
    count: dict[str, int] = {}
    for r in rows:
        if r.manager:
            count[r.manager] = count.get(r.manager, 0) + 1
    return sorted(count.items(), key=lambda x: (-x[1], x[0]))
