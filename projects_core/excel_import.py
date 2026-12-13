"""批量导入项目（Excel）：把年度/季度项目计划表一次录进软件。

表头（第一行，顺序不限，名称必须一致）：
    项目名称*  零件号  客户  阶段  计划完成日期  节点名称  节点日期  备注

「*」为必填列；同名的项目按名称去重（已存在则跳过），日期留空则不建节点。
节点名称/节点日期按行配对：同一行有两个日期列时只建一个节点。
"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from .models import Milestone, Part, Project

COLUMNS = ("项目名称", "零件号", "客户", "阶段", "计划完成日期",
           "节点名称", "节点日期", "备注")


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    return str(value).strip()


def _to_date(value) -> str:
    """把 Excel 单元格转成 ISO 日期；认不出来就返回空串。"""
    if value is None or value == "":
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip().replace("/", "-").replace(".", "-")
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def read_rows(path, sheet: str | None = None) -> list[dict]:
    """读取工作簿为行字典列表；找不到必需列时抛 ValueError（带可读说明）。"""
    from openpyxl import load_workbook

    wb = load_workbook(str(path), read_only=True, data_only=True)
    try:
        ws = wb[sheet] if sheet else wb.worksheets[0]
        rows = ws.iter_rows(values_only=True)
        try:
            header = next(rows)
        except StopIteration:
            raise ValueError("表格是空的，第一行应是表头。") from None
        names = [_text(h) for h in header]
        index = {name: i for i, name in enumerate(names) if name}
        missing = [c for c in ("项目名称",) if c not in index]
        if missing:
            raise ValueError(
                "表头缺少必需列：" + "、".join(missing)
                + "\n第一行应为：" + "、".join(COLUMNS))
        out = []
        for raw in rows:
            if raw is None or all(v is None or str(v).strip() == "" for v in raw):
                continue
            row = {c: raw[index[c]] if c in index and index[c] < len(raw) else None
                   for c in COLUMNS}
            if not _text(row["项目名称"]):
                continue
            out.append(row)
        return out
    finally:
        wb.close()


def plan_import(db, rows: list[dict]) -> tuple[list[Project], list[str]]:
    """把行转换成 Project 列表；返回 (待写入项目, 跳过原因列表)。"""
    existing = {p.name.strip() for p in db.list_projects()}
    seen: set[str] = set()
    projects: list[Project] = []
    skipped: list[str] = []
    for i, row in enumerate(rows, start=2):
        name = _text(row.get("项目名称"))
        if not name:
            continue
        if name in existing or name in seen:
            skipped.append(f"第 {i} 行：项目「{name}」已存在，跳过")
            continue
        seen.add(name)
        p = Project(name=name)
        part_no = _text(row.get("零件号"))
        if part_no:
            p.parts = [Part(part_no=part_no)]
        p.customer = _text(row.get("客户"))
        p.status = _text(row.get("阶段"))
        p.notes = _text(row.get("备注"))
        planned = _to_date(row.get("计划完成日期"))
        mname = _text(row.get("节点名称"))
        mdate = _to_date(row.get("节点日期")) or planned
        if mdate:
            p.milestones = [Milestone(name=mname or _text(row.get("阶段")) or "计划完成",
                                      date=mdate)]
        projects.append(p)
    return projects, skipped


def import_excel(db, path) -> tuple[int, list[str]]:
    """解析并写入数据库，返回 (导入项目数, 跳过/提示列表)。"""
    rows = read_rows(path)
    projects, skipped = plan_import(db, rows)
    for p in projects:
        db.upsert_project(p)
    return len(projects), skipped
