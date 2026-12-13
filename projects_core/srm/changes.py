"""Valeo 门户变更历史：同步快照、事件查询、趋势与 Excel 导出。

本模块不依赖 PySide6；openpyxl 只在真正导出时加载。所有写函数都接收调用方
的 SQLite cursor，以便和 Store.save 共用一个事务。
"""
from __future__ import annotations

import json
import os
import sqlite3
import zlib
from datetime import date, datetime, timedelta
from pathlib import Path

MAX_SYNC_BATCHES = 100

SCHEMA = """
CREATE TABLE IF NOT EXISTS srm_change_batch (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    synced_at     TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'sync',
    change_count  INTEGER NOT NULL DEFAULT 0,
    snapshot      BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS srm_change_event (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    INTEGER NOT NULL,
    entity_type TEXT NOT NULL,
    change_type TEXT NOT NULL,
    process_id  TEXT NOT NULL DEFAULT '',
    project     TEXT NOT NULL DEFAULT '',
    part_no     TEXT NOT NULL DEFAULT '',
    part_name   TEXT NOT NULL DEFAULT '',
    stage       TEXT NOT NULL DEFAULT '',
    item_id     TEXT NOT NULL DEFAULT '',
    seq         TEXT NOT NULL DEFAULT '',
    item_name   TEXT NOT NULL DEFAULT '',
    field       TEXT NOT NULL DEFAULT '',
    old_value   TEXT NOT NULL DEFAULT '',
    new_value   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_srm_change_batch_time ON srm_change_batch(synced_at);
CREATE INDEX IF NOT EXISTS idx_srm_change_event_batch ON srm_change_event(batch_id, id);
CREATE INDEX IF NOT EXISTS idx_srm_change_event_type ON srm_change_event(change_type);
"""

CHANGE_TYPE_LABELS = {
    "process_added": "新增零件",
    "process_removed": "移除零件",
    "item_added": "新增事项",
    "item_removed": "移除事项",
    "item_completed": "事项完成",
    "item_closed": "事项关闭",
    "plan_date_changed": "计划完成时间改变",
    "field_changed": "关键字段变化",
}
FIELD_LABELS = {
    "project": "项目", "type": "类型", "part_no": "零件号", "part_desc": "零件描述",
    "part_name": "零件名称", "rev_level": "图纸版本", "orgaloc": "组织地点",
    "supplier": "供应商", "supplier_fpdr": "供应商 FDPR", "vrf": "VRF",
    "tooling_launch": "模具启动", "is_validation": "是否验证", "pqa_process_no": "PQA 流程号",
    "has_electronics": "含电子件", "segment_code": "细分代码", "complexity": "复杂度",
    "soco": "SoCo 状态", "svrf": "SVRF 状态", "desv": "DESV 状态",
    "prov": "PROV 状态", "sisv": "SISV 状态", "pqag": "PQAG 状态", "sl": "SL 状态",
    "soco_date": "SoCo 日期", "svrf_date": "SVRF 日期", "desv_date": "DESV 日期",
    "prov_date": "PROV 日期", "sisv_date": "SISV 日期", "pqag_date": "PQAG 日期",
    "sl_date": "SL 日期", "name": "事项名称", "status": "状态", "performed_at": "执行地点",
    "action_date": "动作日期", "deadline": "截止日", "plan_date": "计划完成时间",
    "process": "零件", "item": "事项",
}
PROCESS_FIELDS = (
    "project", "type", "part_no", "part_desc", "rev_level", "orgaloc", "supplier",
    "vrf", "tooling_launch", "supplier_fpdr", "is_validation", "soco", "svrf",
    "desv", "prov", "sisv", "pqag", "sl", "pqa_process_no", "part_name",
    "has_electronics", "segment_code", "complexity", "soco_date", "svrf_date",
    "desv_date", "prov_date", "sisv_date", "pqag_date", "sl_date",
)
ITEM_FIELDS = ("name", "performed_at", "status", "action_date", "deadline")
COMPLETED_STATUSES = {"APPROVED", "COMPLETED", "DONE", "VALIDATED"}
CLOSED_STATUSES = {"CLOSED", "CANCELLED", "CANCELED", "NOT_APPLICABLE", "N/A"}
ACTIVE_STATUSES = {"OPEN", "SUBMITTED", "REJECTED"}


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def _text(value) -> str:
    return "" if value is None else str(value)


def _parse_date(value: str) -> date | None:
    text = _text(value).strip().replace("-", "/").replace(".", "/")
    for fmt in ("%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def _auto_plan(deadline: str, today: date | None = None) -> str:
    end = _parse_date(deadline)
    if end is None:
        return ""
    now = today or date.today()
    plan = end - timedelta(days=18)
    if plan < now:
        plan = now if end >= now else end
    return plan.isoformat()


def _item_key(row: sqlite3.Row) -> str:
    return json.dumps([row["process_id"], row["stage"], row["item_id"], row["seq"]],
                      ensure_ascii=False, separators=(",", ":"))


def snapshot(conn: sqlite3.Connection) -> dict:
    """读取用于差异比较的用户字段；抓取时间和内部 stageId 不参与比较。"""
    processes = {}
    for row in conn.execute("SELECT * FROM pqa_process"):
        processes[row["process_id"]] = {k: _text(row[k]) for k in PROCESS_FIELDS}
    items = {}
    for row in conn.execute("SELECT * FROM pqa_item"):
        data = {k: _text(row[k]) for k in ITEM_FIELDS}
        data.update({k: _text(row[k]) for k in ("process_id", "stage", "item_id", "seq")})
        manual = _text(row["plan_date"]).strip()
        data["plan_date"] = manual
        data["plan_effective"] = manual or _auto_plan(data["deadline"])
        items[_item_key(row)] = data
    return {"processes": processes, "items": items}


def _pack(value: dict) -> bytes:
    return zlib.compress(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _unpack(value: bytes) -> dict:
    return json.loads(zlib.decompress(value).decode("utf-8"))


def _event(events: list[dict], change_type: str, entity_type: str, proc: dict,
           item: dict | None = None, field: str = "", old="", new="") -> None:
    item = item or {}
    events.append({
        "entity_type": entity_type, "change_type": change_type,
        "process_id": _text(item.get("process_id") or proc.get("process_id")),
        "project": proc.get("project", ""), "part_no": proc.get("part_no", ""),
        "part_name": proc.get("part_name") or proc.get("part_desc", ""),
        "stage": item.get("stage", ""), "item_id": item.get("item_id", ""),
        "seq": item.get("seq", ""), "item_name": item.get("name", ""),
        "field": field, "old_value": _text(old), "new_value": _text(new),
    })


def diff(before: dict, after: dict) -> list[dict]:
    """比较两个快照，新增实体只记一条新增，不重复展开其全部字段。"""
    events: list[dict] = []
    old_procs, new_procs = before.get("processes", {}), after.get("processes", {})
    old_items, new_items = before.get("items", {}), after.get("items", {})

    for pid in sorted(new_procs.keys() - old_procs.keys()):
        proc = dict(new_procs[pid], process_id=pid)
        _event(events, "process_added", "process", proc, field="process", new=proc.get("part_no") or pid)
    for pid in sorted(old_procs.keys() - new_procs.keys()):
        proc = dict(old_procs[pid], process_id=pid)
        _event(events, "process_removed", "process", proc, field="process", old=proc.get("part_no") or pid)
    for pid in sorted(new_procs.keys() & old_procs.keys()):
        old, new = old_procs[pid], new_procs[pid]
        proc = dict(new, process_id=pid)
        for field in PROCESS_FIELDS:
            if old.get(field, "") != new.get(field, ""):
                _event(events, "field_changed", "process", proc, field=field,
                       old=old.get(field, ""), new=new.get(field, ""))

    removed_processes = old_procs.keys() - new_procs.keys()
    for key in sorted(new_items.keys() - old_items.keys()):
        item = new_items[key]
        proc = dict(new_procs.get(item["process_id"], {}), process_id=item["process_id"])
        _event(events, "item_added", "item", proc, item, field="item", new=item.get("name", ""))
    for key in sorted(old_items.keys() - new_items.keys()):
        item = old_items[key]
        # 整个零件被移除时只报告零件移除，避免同一事项再刷一批“移除事项”。
        if item["process_id"] in removed_processes:
            continue
        proc = dict(old_procs.get(item["process_id"], {}), process_id=item["process_id"])
        _event(events, "item_removed", "item", proc, item, field="item", old=item.get("name", ""))
    for key in sorted(new_items.keys() & old_items.keys()):
        old, new = old_items[key], new_items[key]
        proc = dict(new_procs.get(new["process_id"], old_procs.get(new["process_id"], {})),
                    process_id=new["process_id"])
        old_status, new_status = old.get("status", "").upper(), new.get("status", "").upper()
        completed = new_status in COMPLETED_STATUSES and old_status not in COMPLETED_STATUSES
        closed = (new_status in CLOSED_STATUSES and old_status not in CLOSED_STATUSES
                  and not completed)
        if completed:
            _event(events, "item_completed", "item", proc, new, field="status",
                   old=old.get("status", ""), new=new.get("status", ""))
        elif closed:
            _event(events, "item_closed", "item", proc, new, field="status",
                   old=old.get("status", ""), new=new.get("status", ""))
        if old.get("plan_effective", "") != new.get("plan_effective", ""):
            _event(events, "plan_date_changed", "item", proc, new, field="plan_date",
                   old=old.get("plan_effective", ""), new=new.get("plan_effective", ""))
        for field in ITEM_FIELDS:
            if old.get(field, "") == new.get(field, ""):
                continue
            if field == "status" and (completed or closed):
                continue
            _event(events, "field_changed", "item", proc, new, field=field,
                   old=old.get(field, ""), new=new.get(field, ""))
    return events


def record_save(conn: sqlite3.Connection, before: dict, after: dict, synced_at: str) -> int | None:
    """首次只建基线；之后有差异才建批次。返回新批次号或 None。"""
    has_baseline = conn.execute("SELECT 1 FROM srm_change_batch LIMIT 1").fetchone() is not None
    if not has_baseline:
        conn.execute("INSERT INTO srm_change_batch(synced_at,kind,change_count,snapshot) "
                     "VALUES(?,'baseline',0,?)", (synced_at, _pack(after)))
        return None
    events = diff(before, after)
    if not events:
        return None
    cur = conn.execute("INSERT INTO srm_change_batch(synced_at,kind,change_count,snapshot) "
                       "VALUES(?,'sync',?,?)", (synced_at, len(events), _pack(after)))
    batch_id = int(cur.lastrowid)
    columns = ("batch_id", "entity_type", "change_type", "process_id", "project", "part_no",
               "part_name", "stage", "item_id", "seq", "item_name", "field", "old_value", "new_value")
    conn.executemany(
        f"INSERT INTO srm_change_event({','.join(columns)}) VALUES({','.join('?' * len(columns))})",
        [tuple(batch_id if c == "batch_id" else e[c] for c in columns) for e in events])
    # 保留一条最初基线和最近 100 个实际变化批次；无变化保存不占保留名额。
    old_ids = ("SELECT id FROM srm_change_batch WHERE kind='sync' "
               "ORDER BY id DESC LIMIT -1 OFFSET ?")
    conn.execute(f"DELETE FROM srm_change_event WHERE batch_id IN ({old_ids})", (MAX_SYNC_BATCHES,))
    conn.execute(f"DELETE FROM srm_change_batch WHERE id IN ({old_ids})", (MAX_SYNC_BATCHES,))
    return batch_id


def batches(conn: sqlite3.Connection, limit: int = 100) -> list[dict]:
    limit = max(1, min(int(limit), MAX_SYNC_BATCHES))
    rows = conn.execute(
        "SELECT id,synced_at,change_count FROM srm_change_batch "
        "WHERE kind='sync' ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for row in rows:
        counts = {r["change_type"]: r["n"] for r in conn.execute(
            "SELECT change_type,COUNT(*) n FROM srm_change_event WHERE batch_id=? GROUP BY change_type",
            (row["id"],))}
        out.append({"id": row["id"], "batch_id": row["id"], "synced_at": row["synced_at"],
                    "change_count": row["change_count"], "counts": counts})
    return out


def events(conn: sqlite3.Connection, batch_id: int | None = None, change_type: str = "",
           stage: str = "", part_no: str = "") -> list[dict]:
    sql = ("SELECT e.*,b.synced_at FROM srm_change_event e "
           "JOIN srm_change_batch b ON b.id=e.batch_id WHERE 1=1")
    args: list = []
    if batch_id is not None:
        sql += " AND e.batch_id=?"
        args.append(int(batch_id))
    if change_type:
        sql += " AND e.change_type=?"
        args.append(change_type)
    if stage:
        sql += " AND e.stage=?"
        args.append(stage)
    if part_no.strip():
        sql += " AND UPPER(e.part_no) LIKE ?"
        args.append("%" + part_no.strip().upper() + "%")
    sql += " ORDER BY e.id DESC"
    return [{k: row[k] for k in row.keys()} for row in conn.execute(sql, args)]


def _synced_date(text: str) -> date:
    try:
        return datetime.fromisoformat(text).date()
    except (TypeError, ValueError):
        return date.min


def _overdue(snapshot_data: dict, as_of: date) -> int:
    count = 0
    for item in snapshot_data.get("items", {}).values():
        if not item.get("item_id") or item.get("status", "").upper() not in ACTIVE_STATUSES:
            continue
        plan = _parse_date(item.get("plan_effective", ""))
        if plan is not None and plan < as_of:
            count += 1
    return count


def trends(conn: sqlite3.Connection, reference_date: date | str | None = None,
           weeks: int = 4) -> dict:
    """按自然周（周一至周日）统计近 N 周新增、完成和逾期。

    新增/完成来自事件；逾期取每个周末最近一次同步快照，本周取当前实时库。
    因而历史逾期不会被后来完成的事项篡改，也不涉及任何 CPK 数据。
    """
    if isinstance(reference_date, str):
        reference_date = date.fromisoformat(reference_date)
    end_date = reference_date or date.today()
    weeks = max(1, min(int(weeks), 52))
    current_start = end_date - timedelta(days=end_date.weekday())
    all_events = events(conn)
    snapshots = [(row["synced_at"], _unpack(row["snapshot"])) for row in conn.execute(
        "SELECT synced_at,snapshot FROM srm_change_batch ORDER BY id")]
    result = []
    for offset in range(weeks - 1, -1, -1):
        start = current_start - timedelta(weeks=offset)
        end = start + timedelta(days=6)
        added_keys, completed_keys = set(), set()
        for e in all_events:
            day = _synced_date(e["synced_at"])
            if not start <= day <= end:
                continue
            key = (e["process_id"], e["stage"], e["item_id"], e["seq"])
            if e["change_type"] == "item_added":
                added_keys.add(key)
            elif e["change_type"] in ("item_completed", "item_closed"):
                completed_keys.add(key)
        if end >= end_date:
            snap = snapshot(conn)
            has_snapshot = True
        else:
            available = [(day, data) for stamp, data in snapshots
                         if (day := _synced_date(stamp)) <= end]
            has_snapshot = bool(available)
            snap = available[-1][1] if available else {"items": {}}
        result.append({"week_start": start.isoformat(), "week_end": end.isoformat(),
                       "added": len(added_keys), "completed": len(completed_keys),
                       "overdue": _overdue(snap, min(end, end_date)),
                       "current_overdue": _overdue(snap, min(end, end_date)),
                       "has_snapshot": has_snapshot})
    return {"weeks": result, "current_overdue": result[-1]["overdue"] if result else 0}


def _safe_cell(value):
    if value is None:
        return ""
    text = str(value)
    # 门户文本不能直接变成 Excel 公式。
    return "'" + text if text.startswith(("=", "+", "-", "@")) else text


def _write_excel(rows: list[dict], path: str, title: str) -> int:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "变更清单"
    headers = ("同步时间", "批次", "变更类型", "项目", "零件号", "零件名称", "阶段",
               "事项编号", "序号", "事项名称", "字段", "旧值", "新值")
    ws.append(headers)
    for e in rows:
        ws.append([_safe_cell(e.get("synced_at")), e.get("batch_id"),
                   CHANGE_TYPE_LABELS.get(e.get("change_type"), e.get("change_type")),
                   _safe_cell(e.get("project")), _safe_cell(e.get("part_no")),
                   _safe_cell(e.get("part_name")), _safe_cell(e.get("stage")),
                   _safe_cell(e.get("item_id")), _safe_cell(e.get("seq")),
                   _safe_cell(e.get("item_name")),
                   FIELD_LABELS.get(e.get("field"), e.get("field")),
                   _safe_cell(e.get("old_value")), _safe_cell(e.get("new_value"))])
    fill = PatternFill("solid", fgColor="1F4E78")
    for cell in ws[1]:
        cell.fill = fill
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center")
    widths = (22, 9, 20, 20, 20, 24, 10, 16, 8, 34, 20, 28, 28)
    for index, width in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(index)].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:M{max(1, ws.max_row)}"
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.oddHeader.center.text = title
    target = Path(path)
    if target.parent:
        os.makedirs(target.parent, exist_ok=True)
    wb.save(target)
    return len(rows)


def export_batch(conn: sqlite3.Connection, batch_id: int, path: str) -> int:
    rows = list(reversed(events(conn, batch_id=batch_id)))
    return _write_excel(rows, path, f"Valeo 门户变更清单 - 批次 {batch_id}")


def export_week(conn: sqlite3.Connection, path: str,
                reference_date: date | str | None = None) -> int:
    if isinstance(reference_date, str):
        reference_date = date.fromisoformat(reference_date)
    today = reference_date or date.today()
    start = today - timedelta(days=today.weekday())
    end = start + timedelta(days=6)
    rows = [e for e in reversed(events(conn)) if start <= _synced_date(e["synced_at"]) <= end]
    return _write_excel(rows, path, f"Valeo 门户本周变更 {start.isoformat()}~{end.isoformat()}")
