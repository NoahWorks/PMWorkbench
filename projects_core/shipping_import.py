"""发货 Excel 导入：表头映射、预演提交、持久化撤销与冲突保护。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import uuid
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path

from .history import SHIP_FIELDS, diff
from .jsonstore import dump_json
from .shipping import (DEST_ALIAS, HEAD_KEYS, ITEM_KEYS, LABELS, STATUS, ShipStore,
                       parse_date)
from .trash import put as trash_put, rollback as trash_rollback

UNDO_FILENAME = "shipping_import_undo.json"
DUPLICATE_POLICIES = ("skip", "update", "keep_new")
_HISTORY_FIELDS = (*SHIP_FIELDS, "project")  # 原 ShipStore 历史字段遗漏了项目名

_EXTRA_ALIASES = {
    "project": ("项目名", "Project"),
    "part_no": ("零件编号", "件号", "物料号", "物料编码", "Part No", "Part Number", "PN"),
    "part_name": ("零件名", "品名", "Part Name"),
    "name_en": ("英文名", "English Name"),
    "dest_type": ("国内/国外", "境内外", "发货地类型"),
    "qty": ("数量", "发货数", "Qty", "Quantity"),
    "unit": ("Unit",),
    "box_qty": ("包装箱数", "Boxes"),
    "project_name": ("项目全称",),
    "order_type": ("Order Type",),
    "po_no": ("订单号", "采购订单号", "PO", "PO No"),
    "sample_status": ("Sample Status",),
    "prod_date": ("生产日", "Production Date"),
    "customer": ("客户", "客户工厂", "收货方", "收货单位", "Customer"),
    "destination": ("目的地地址", "Destination"),
    "carrier": ("承运商", "物流公司", "运输方式", "Carrier"),
    "tracking": ("物流单号", "快递单号", "Tracking No", "AWB"),
    "plan_date": ("计划发货日期", "计划日期", "Plan Date", "Planned Ship Date"),
    "actual_date": ("实际发货日期", "发货日期", "Actual Date", "Ship Date"),
    "status": ("发货状态", "Status"),
    "doc_no": ("单号", "单据号", "发货单号", "发票号", "送货单号", "Invoice No", "Delivery Note No"),
    "remark": ("Remark", "Notes"),
    "ship_type": ("发货类型", "发运类型", "Ship Type"),
}
IMPORT_KEYS = list(dict.fromkeys([*HEAD_KEYS, *ITEM_KEYS, "ship_type"]))
IMPORT_LABELS = {**LABELS, "ship_type": "发货类型"}
REQUIRED_KEYS = {"project", "customer", "plan_date", "part_no", "qty"}
_STATUS_ALIAS = {
    "计划中": "planned", "待发出": "ready", "已发出": "shipped", "已延误": "delayed",
    **{key: key for key in STATUS},
}


def field_label(key: str) -> str:
    """返回导入字段的中文名称。"""
    return IMPORT_LABELS.get(key, key)


def _header_key(value) -> str:
    return re.sub(r"[\s_\-—–/\\（）()\[\]【】:：*]+", "", str(value or "")).casefold()


def _aliases() -> dict[str, str]:
    out = {}
    for key in IMPORT_KEYS:
        for alias in (field_label(key), *_EXTRA_ALIASES.get(key, ())):
            out.setdefault(_header_key(alias), key)
    return out


def suggest_mapping(headers: list) -> dict[str, int]:
    """按表头别名返回 ``字段 -> 从 0 开始的列号``；重复表头取第一列。"""
    aliases = _aliases()
    out = {}
    for index, header in enumerate(headers):
        key = aliases.get(_header_key(header))
        if key and key not in out:
            out[key] = index
    return out


@dataclass
class SheetInfo:
    name: str
    header_row: int
    headers: list[str]
    mapping: dict[str, int]
    data_rows: int


@dataclass
class ImportIssue:
    sheet: str
    row: int
    field: str
    reason: str
    value: str = ""


@dataclass
class PreviewRecord:
    kind: str                       # new / update / duplicate
    sheet: str
    source_rows: list[int]
    doc_no: str
    payload: dict
    before: dict | None = None
    existing_id: str = ""
    note: str = ""

    @property
    def valid(self) -> bool:
        return self.kind in ("new", "update")


@dataclass
class ImportPreview:
    source_path: str
    sheet: str
    header_row: int
    mapping: dict[str, int]
    duplicate_policy: str
    ledger_token: str
    records: list[PreviewRecord]
    issues: list[ImportIssue]
    fingerprint: str = ""

    @property
    def valid_records(self) -> list[PreviewRecord]:
        return [record for record in self.records if record.valid]

    def counts(self) -> dict[str, int]:
        return {
            "new": sum(r.kind == "new" for r in self.records),
            "update": sum(r.kind == "update" for r in self.records),
            "duplicate": sum(r.kind == "duplicate" for r in self.records),
            "error": len(self.issues),
        }


@dataclass
class ImportResult:
    batch_id: str = ""
    created: int = 0
    updated: int = 0
    skipped_duplicates: int = 0
    errors: int = 0
    ids: list[str] = field(default_factory=list)


@dataclass
class UndoEntry:
    ship_id: str
    action: str                     # trash / restore / conflict
    before: dict | None
    after: dict
    conflict: str = ""


@dataclass
class UndoPreview:
    batch_id: str
    source_path: str
    ledger_token: str
    entries: list[UndoEntry]
    fingerprint: str = ""

    @property
    def conflicts(self) -> list[UndoEntry]:
        return [entry for entry in self.entries if entry.action == "conflict"]

    @property
    def actionable(self) -> list[UndoEntry]:
        return [entry for entry in self.entries if entry.action != "conflict"]


@dataclass
class UndoResult:
    batch_id: str
    trashed: int = 0
    restored: int = 0
    conflicts: list[str] = field(default_factory=list)


class PreviewStaleError(ValueError):
    """预览后台账或预览内容已变化，需要重新预览。"""


def _open_workbook(path):
    path = Path(path)
    if path.suffix.lower() not in (".xlsx", ".xlsm"):
        raise ValueError("请选择 .xlsx 或 .xlsm 文件")
    if not path.is_file():
        raise ValueError("找不到所选 Excel 文件")
    from openpyxl import load_workbook       # 延迟导入：不读 Excel 时不加载 openpyxl
    try:
        return load_workbook(path, read_only=True, data_only=True, keep_links=False)
    except Exception as exc:
        raise ValueError(f"Excel 文件无法读取：{exc}") from exc


def _cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        if not (value.hour or value.minute or value.second or value.microsecond):
            return value.date().isoformat()
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _row_values(row) -> list:
    return [cell.value for cell in row]


def _best_header(rows: list[list]) -> tuple[int, list[str], dict[str, int]]:
    best = (0, [], {})
    best_score = -1
    for index, values in enumerate(rows[:30], start=1):
        headers = [_cell_text(value) for value in values]
        mapping = suggest_mapping(headers)
        score = len(mapping)
        if score > best_score:
            best, best_score = (index, headers, mapping), score
    return best


def inspect_workbook(path) -> list[SheetInfo]:
    """读取工作表和自动映射，不写台账；兼容既有导出文件的第 4 行表头。"""
    workbook = _open_workbook(path)
    try:
        infos = []
        for sheet in workbook.worksheets:
            rows = list(sheet.iter_rows(min_row=1, max_row=min(sheet.max_row, 30)))
            header_row, headers, mapping = _best_header([_row_values(row) for row in rows])
            if not headers:
                continue
            data_rows = sum(
                any(value not in (None, "") for value in _row_values(row))
                for row in sheet.iter_rows(min_row=header_row + 1)
            )
            infos.append(SheetInfo(sheet.title, header_row, headers, mapping, data_rows))
        if not infos:
            raise ValueError("Excel 中没有可读取的工作表")
        return infos
    finally:
        workbook.close()


def _select_sheet(infos: list[SheetInfo], name: str | None) -> SheetInfo:
    if name is not None:
        try:
            return next(info for info in infos if info.name == name)
        except StopIteration as exc:
            raise ValueError("找不到所选工作表") from exc
    return max(infos, key=lambda info: (len(info.mapping), info.data_rows))


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _ledger_token(data: dict) -> str:
    return _digest(data)


def preview_fingerprint(preview: ImportPreview) -> str:
    """计算预览指纹，包含来源、映射、策略、台账版本和全部预演内容。"""
    payload = asdict(preview)
    payload.pop("fingerprint", None)
    return _digest(payload)


def undo_fingerprint(preview: UndoPreview) -> str:
    """计算撤销影响范围指纹，防止确认后台账继续变化仍执行。"""
    payload = asdict(preview)
    payload.pop("fingerprint", None)
    return _digest(payload)


def _validate_mapping(mapping: dict[str, int], width: int) -> dict[str, int]:
    out = {}
    for key, column in mapping.items():
        if key not in IMPORT_KEYS:
            raise ValueError(f"未知导入字段：{key}")
        if not isinstance(column, int) or isinstance(column, bool) or not 0 <= column < width:
            raise ValueError(f"字段「{field_label(key)}」的 Excel 列无效")
        out[key] = column
    return out


def _row_payload(values: list, mapping: dict[str, int], sheet: str, row_number: int) -> dict:
    head, item, issues = {}, {}, []
    for key, column in mapping.items():
        value = values[column] if column < len(values) else None
        if key in ITEM_KEYS:
            item[key] = value
        else:
            head[key] = _cell_text(value)
    if "status" in head and head["status"]:
        raw = head["status"].strip()
        status = _STATUS_ALIAS.get(raw) or _STATUS_ALIAS.get(raw.casefold())
        if status is None:
            issues.append(ImportIssue(sheet, row_number, "status", "不是有效的发货状态", raw))
        else:
            head["status"] = status
    if "dest_type" in head and head["dest_type"]:
        raw = head["dest_type"].strip()
        if raw.casefold() not in DEST_ALIAS:
            issues.append(ImportIssue(sheet, row_number, "dest_type", "应为国内或国外", raw))
    for key in ("plan_date", "actual_date", "prod_date"):
        owner = item if key in item else head
        raw = _cell_text(owner.get(key))
        if raw:
            owner[key] = raw
            if parse_date(raw) is None:
                issues.append(ImportIssue(sheet, row_number, key, "日期需写全年、月、日", raw))
    return {"sheet": sheet, "row": row_number, "head": head, "item": item, "issues": issues}


def _group_rows(rows: list[dict], export_continuations: bool = False) -> list[dict]:
    groups: dict[str, dict] = {}
    order = []
    previous_doc_key = ""
    for row in rows:
        doc_no = row["head"].get("doc_no", "").strip()
        group_key = f"doc:{doc_no.casefold()}" if doc_no else f"row:{row['sheet']}:{row['row']}"
        # 原生导出把单头纵向合并，续行只有零件和状态有值。仅对这种明确的
        # 导出格式承接上一条单号；普通文件的无单号行仍各自独立。
        continuation = not doc_no and previous_doc_key and all(
            not value for key, value in row["head"].items() if key != "status")
        if export_continuations and continuation:
            group_key = previous_doc_key
        if group_key not in groups:
            groups[group_key] = {"rows": [], "doc_no": doc_no}
            order.append(group_key)
        groups[group_key]["rows"].append(row)
        if doc_no:
            previous_doc_key = group_key
        elif not (export_continuations and continuation):
            previous_doc_key = ""
    return [groups[key] for key in order]


def _merge_group(group: dict) -> tuple[dict, list[dict], list[ImportIssue]]:
    rows = group["rows"]
    head: dict = {}
    items = []
    issues = [issue for row in rows for issue in row["issues"]]
    for row in rows:
        for key, value in row["head"].items():
            if key not in head or (not head[key] and value):
                head[key] = value
            elif value and head.get(key) and value != head[key]:
                issues.append(ImportIssue(row["sheet"], row["row"], key,
                                          f"同一单号的单头信息与第 {rows[0]['row']} 行不一致", value))
        if row["item"] or not rows[0]["item"]:
            item = dict(row["item"])
            item["_source"] = (row["sheet"], row["row"])
            items.append(item)
    return head, items, issues


def _number_problem(value, positive: bool) -> str:
    try:
        number = float(str(value).strip())
        if not math.isfinite(number) or (positive and number <= 0):
            raise ValueError
    except (TypeError, ValueError):
        return "需为正数" if positive else "须为数字"
    return ""


def _validated_payload(head: dict, raw_items: list[dict], first_row: dict,
                       existing: dict | None) -> tuple[dict, list[ImportIssue]]:
    issues = []
    payload = {key: str((existing or {}).get(key, "") or "") for key in HEAD_KEYS}
    if existing and existing.get("ship_type"):
        payload["ship_type"] = existing["ship_type"]
    payload.update(head)
    payload.setdefault("dest_type", "domestic")
    if not payload.get("dest_type"):
        payload["dest_type"] = "domestic"
    sheet, row_number = first_row["sheet"], first_row["row"]
    for key in ("project", "customer"):
        if not str(payload.get(key) or "").strip():
            issues.append(ImportIssue(sheet, row_number, key, "必填字段为空"))
    if not payload.get("plan_date"):
        issues.append(ImportIssue(sheet, row_number, "plan_date", "必填字段为空"))
    items = []
    for raw in raw_items:
        item_sheet, item_row = raw.pop("_source", (sheet, row_number))
        item = {key: raw.get(key, "") for key in ITEM_KEYS}
        for key in ("part_no", "part_name", "name_en", "unit", "project_name",
                    "order_type", "po_no", "sample_status", "prod_date"):
            item[key] = _cell_text(item.get(key))
        if not item["part_no"]:
            issues.append(ImportIssue(item_sheet, item_row, "part_no", "零件号为空"))
        problem = _number_problem(item.get("qty"), positive=True)
        if problem:
            issues.append(ImportIssue(item_sheet, item_row, "qty", f"发货数量{problem}",
                                      _cell_text(item.get("qty"))))
        if item.get("box_qty") not in (None, ""):
            problem = _number_problem(item.get("box_qty"), positive=False)
            if problem:
                issues.append(ImportIssue(item_sheet, item_row, "box_qty", f"箱数{problem}",
                                          _cell_text(item.get("box_qty"))))
        items.append(item)
    if not items:
        issues.append(ImportIssue(sheet, row_number, "part_no", "至少需要一个零件明细"))
    payload["items"] = items
    return payload, issues


def _existing_index(data: dict) -> dict[str, list[dict]]:
    out = {}
    for item in data.get("items", []):
        doc_no = str(item.get("doc_no") or "").strip()
        if doc_no:
            out.setdefault(doc_no.casefold(), []).append(item)
    return out


def build_preview(store: ShipStore, path, mapping: dict[str, int] | None = None,
                  sheet_name: str | None = None, duplicate_policy: str = "skip") -> ImportPreview:
    """解析并预演导入，不写任何文件。无单号时每行独立，同单号明细合并。"""
    if duplicate_policy not in DUPLICATE_POLICIES:
        raise ValueError("未知的重复记录处理策略")
    infos = inspect_workbook(path)
    selected = _select_sheet(infos, sheet_name)
    column_mapping = _validate_mapping(
        mapping if mapping is not None else selected.mapping, len(selected.headers))
    workbook = _open_workbook(path)
    try:
        sheet = workbook[selected.name]
        source_rows = []
        for excel_row, row in enumerate(
                sheet.iter_rows(min_row=selected.header_row + 1), start=selected.header_row + 1):
            values = _row_values(row)
            if not any(value not in (None, "") for value in values):
                continue
            source_rows.append(_row_payload(values, column_mapping, selected.name, excel_row))
    finally:
        workbook.close()

    ledger = store.load()
    existing_index = _existing_index(ledger)
    records, issues = [], []
    export_continuations = (selected.header_row == 4 and "序号" in selected.headers
                            and "距计划日" in selected.headers)
    for group in _group_rows(source_rows, export_continuations):
        rows = group["rows"]
        head, raw_items, group_issues = _merge_group(group)
        doc_key = group["doc_no"].casefold()
        matches = existing_index.get(doc_key, []) if doc_key else []
        existing = matches[0] if len(matches) == 1 else None
        payload, validation = _validated_payload(
            head, raw_items, rows[0], existing if duplicate_policy != "keep_new" else None)
        group_issues.extend(validation)
        if group_issues:
            issues.extend(group_issues)
            continue
        source_row_numbers = [row["row"] for row in rows]
        doc_no = group["doc_no"]
        if len(matches) > 1 and duplicate_policy != "keep_new":
            issues.append(ImportIssue(selected.name, rows[0]["row"], "doc_no",
                                      "台账存在多条相同单号，无法确定处理对象", doc_no))
            continue
        if not matches or duplicate_policy == "keep_new":
            note = "同单号记录保留为新单" if matches else ""
            records.append(PreviewRecord("new", selected.name, source_row_numbers, doc_no,
                                         payload, note=note))
        elif duplicate_policy == "skip":
            records.append(PreviewRecord("duplicate", selected.name, source_row_numbers, doc_no,
                                         payload, before=deepcopy(existing),
                                         existing_id=str(existing.get("id") or ""), note="默认跳过，不覆盖台账"))
        else:
            if not existing.get("id"):
                issues.append(ImportIssue(selected.name, rows[0]["row"], "doc_no",
                                          "原记录缺少内部单号，不能更新；可选择保留为新单", doc_no))
                continue
            payload["id"] = existing["id"]
            records.append(PreviewRecord("update", selected.name, source_row_numbers, doc_no,
                                         payload, before=deepcopy(existing),
                                         existing_id=str(existing["id"])))
    preview = ImportPreview(str(path), selected.name, selected.header_row, column_mapping,
                            duplicate_policy, _ledger_token(ledger), records, issues)
    preview.fingerprint = preview_fingerprint(preview)
    return preview


def _undo_path(store: ShipStore) -> Path:
    return store.path.parent / UNDO_FILENAME


def _load_undo(path: Path) -> dict:
    if not path.exists():
        return {"schema_version": 1, "batches": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError("发货导入撤销记录无法读取，请先备份并修复该文件") from exc
    if not isinstance(data, dict) or not isinstance(data.get("batches"), list):
        raise ValueError("发货导入撤销记录格式不正确")
    return data


def _stage_records(store: ShipStore, ledger: dict, preview: ImportPreview) -> tuple[dict, list[dict]]:
    """在临时台账逐条调用原 upsert；真实台账在此处仍只读。"""
    with tempfile.TemporaryDirectory(prefix="pm_ship_import_") as work:
        staging_data = deepcopy(ledger)
        staging_data["used_ids"] = sorted(set(staging_data.get("used_ids") or []) | store._used_ids(ledger))
        staging_path = Path(work) / "发货台账.json"
        dump_json(staging_path, staging_data)
        staging_store = ShipStore(staging_path)
        entries = []
        for record in preview.valid_records:
            after = staging_store.upsert(deepcopy(record.payload))
            entries.append({"ship_id": after["id"], "kind": record.kind,
                            "source_rows": record.source_rows, "before": deepcopy(record.before),
                            "after": deepcopy(after), "undo_status": "pending"})
        return staging_store.load(), entries


def commit_preview(store: ShipStore, preview: ImportPreview, expected_fingerprint: str) -> ImportResult:
    """指纹与台账版本一致时整批原子提交；0 条有效记录不写台账或撤销文件。"""
    result = ImportResult(skipped_duplicates=preview.counts()["duplicate"],
                          errors=len(preview.issues))
    if not preview.valid_records:
        return result
    if not expected_fingerprint or expected_fingerprint != preview.fingerprint:
        raise PreviewStaleError("预览指纹不匹配，请重新生成预览")
    if preview_fingerprint(preview) != preview.fingerprint:
        raise PreviewStaleError("预览内容已变化，请重新生成预览")
    ledger = store.load()
    if _ledger_token(ledger) != preview.ledger_token:
        raise PreviewStaleError("预览后发货台账已变化，请重新生成预览后再导入")
    staged, entries = _stage_records(store, ledger, preview)
    # 解析/预演（长耗时）已在锁外完成；只在复核+落盘的短临界区持锁，
    # 避免阻塞其他窗口的保存，也堵住复核与写入之间的竞态窗口。
    with store._guard():
        # 预演可能耗时，保存前再读一次；期间其他窗口改过台账同样不能盲写。
        if _ledger_token(store.load()) != preview.ledger_token:
            raise PreviewStaleError("预演期间发货台账已变化，请重新生成预览后再导入")
        batch_id = f"SHI-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
        undo_path = _undo_path(store)
        undo_data = _load_undo(undo_path)
        previous_undo = deepcopy(undo_data)
        undo_data["batches"].append({
            "batch_id": batch_id, "status": "applied",
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "source_path": preview.source_path, "sheet": preview.sheet,
            "duplicate_policy": preview.duplicate_policy, "entries": entries,
        })
        dump_json(undo_path, undo_data)
        try:
            store.save(staged)                    # 真实台账只有这一次写入
        except Exception:
            dump_json(undo_path, previous_undo)   # 台账未变，也不留下虚假的撤销批次
            raise
    for entry in entries:
        after = entry["after"]
        title = f"{after.get('project', '')} · {after.get('customer', '')}"
        if entry["kind"] == "update":
            store._log("ship", after["id"], "update",
                       diff(entry["before"], after, _HISTORY_FIELDS), title=title)
            result.updated += 1
        else:
            store._log("ship", after["id"], "create", [], title=title)
            result.created += 1
        result.ids.append(after["id"])
    result.batch_id = batch_id
    return result


def latest_import(store: ShipStore) -> dict | None:
    """返回最近一次尚未撤销的导入批次；没有则返回 None。"""
    batches = _load_undo(_undo_path(store)).get("batches", [])
    return deepcopy(next((batch for batch in reversed(batches) if batch.get("status") == "applied"), None))


def _find_batch(undo_data: dict, batch_id: str | None) -> dict:
    batches = undo_data.get("batches", [])
    if batch_id is None:
        batch = next((item for item in reversed(batches) if item.get("status") == "applied"), None)
    else:
        batch = next((item for item in batches if item.get("batch_id") == batch_id), None)
    if batch is None:
        raise ValueError("没有可撤销的发货导入批次")
    if batch.get("status") != "applied":
        raise ValueError("该导入批次已经撤销")
    return batch


def preview_undo(store: ShipStore, batch_id: str | None = None) -> UndoPreview:
    """列出撤销影响范围；after 与当前不一致的记录列为冲突并默认跳过。"""
    batch = _find_batch(_load_undo(_undo_path(store)), batch_id)
    ledger = store.load()
    current = {str(item.get("id") or ""): item for item in ledger.get("items", [])}
    entries = []
    for saved in reversed(batch.get("entries", [])):
        ship_id = str(saved.get("ship_id") or "")
        before, after = saved.get("before"), saved.get("after") or {}
        existing = current.get(ship_id)
        if existing is None:
            entries.append(UndoEntry(ship_id, "conflict", before, after, "记录已不在当前台账"))
        elif _canonical(existing) != _canonical(after):
            entries.append(UndoEntry(ship_id, "conflict", before, after,
                                     "导入后记录又被编辑或变更，默认跳过"))
        else:
            entries.append(UndoEntry(ship_id, "trash" if before is None else "restore",
                                     deepcopy(before), deepcopy(after)))
    preview = UndoPreview(batch["batch_id"], batch.get("source_path", ""),
                          _ledger_token(ledger), entries)
    preview.fingerprint = undo_fingerprint(preview)
    return preview


def undo_import(store: ShipStore, preview: UndoPreview, expected_fingerprint: str,
                confirmed: bool = False) -> UndoResult:
    """执行已展示并明确确认的撤销；新增进回收站，更新恢复 before，冲突不覆盖。"""
    if not confirmed:
        raise ValueError("撤销前必须展示影响范围，并由用户明确确认")
    if not expected_fingerprint or expected_fingerprint != preview.fingerprint:
        raise PreviewStaleError("撤销确认指纹不匹配，请重新检查影响范围")
    if undo_fingerprint(preview) != preview.fingerprint:
        raise PreviewStaleError("撤销预览内容已变化，请重新检查影响范围")
    ledger = store.load()
    if _ledger_token(ledger) != preview.ledger_token:
        raise PreviewStaleError("确认撤销后台账已变化，请重新检查影响范围")
    undo_path = _undo_path(store)
    undo_data = _load_undo(undo_path)
    previous_undo = deepcopy(undo_data)
    batch = _find_batch(undo_data, preview.batch_id)
    updated_ledger = deepcopy(ledger)
    trash_entries = []
    history_entries = []
    result = UndoResult(preview.batch_id,
                        conflicts=[f"{entry.ship_id}：{entry.conflict}" for entry in preview.conflicts])
    ledger_saved = False
    try:
        for entry in preview.actionable:
            current_items = updated_ledger.get("items", [])
            index = next(i for i, item in enumerate(current_items)
                         if str(item.get("id") or "") == entry.ship_id)
            current = current_items[index]
            title = f"{current.get('project', '')} · {current.get('customer', '')}"
            if entry.action == "trash":
                meta = trash_put(store.path.parent, "ship", title, current,
                                 by=f"shipping_import:{preview.batch_id}")
                trash_entries.append(meta)
                current_items.pop(index)
                history_entries.append(("delete", entry.ship_id, [], title))
                result.trashed += 1
            else:
                updated_ledger["items"][index] = deepcopy(entry.before)
                history_entries.append(("update", entry.ship_id,
                                        diff(current, entry.before, _HISTORY_FIELDS), title))
                result.restored += 1
        # 回收站等准备工作已在锁外完成；落盘短临界区才持锁，
        # 撤销记录在锁内重读，避免覆盖并发提交/撤销写入的批次。
        with store._guard():
            if preview.actionable:
                if _ledger_token(store.load()) != preview.ledger_token:
                    raise PreviewStaleError("撤销准备期间台账已变化，请重新检查影响范围")
                store.save(updated_ledger)
                ledger_saved = True
            undo_data = _load_undo(undo_path)
            previous_undo = deepcopy(undo_data)
            batch = _find_batch(undo_data, preview.batch_id)
            saved_status = {entry.ship_id: entry.action for entry in preview.entries}
            for entry in batch.get("entries", []):
                entry["undo_status"] = saved_status.get(str(entry.get("ship_id") or ""), "conflict")
            batch["status"] = "undone"
            batch["undone_at"] = datetime.now().isoformat(timespec="seconds")
            batch["undo_conflicts"] = result.conflicts
            dump_json(undo_path, undo_data)
    except Exception:
        for meta in reversed(trash_entries):
            trash_rollback(store.path.parent, meta)
        try:
            with store._guard():
                if ledger_saved:
                    store.save(ledger)
                dump_json(undo_path, previous_undo)
        except Exception:
            pass
        raise
    for action, ship_id, changes, title in history_entries:
        store._log("ship", ship_id, action, changes, title=title)
    return result


def export_issues(issues: list[ImportIssue], out_path) -> Path:
    """把错误清单导出为 xlsx，保留工作表、Excel 行号、字段、原因和原值。"""
    from openpyxl import Workbook             # 延迟导入
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "导入错误"
    sheet.append(("工作表", "Excel行号", "字段", "原因", "原值"))
    for issue in issues:
        sheet.append((issue.sheet, issue.row, field_label(issue.field), issue.reason, issue.value))
    for row in sheet.iter_rows():
        for cell in row:
            v = cell.value
            if isinstance(v, str) and v.lstrip(" \t\r\n")[:1] in ("=", "+", "-", "@", "|", "%"):
                cell.data_type = "s"      # 强制文本，防公式注入
                cell.quotePrefix = True
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for column, width in zip("ABCDE", (20, 12, 20, 52, 28)):
        sheet.column_dimensions[column].width = width
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = out_path.with_name(f".{out_path.name}.tmp")
    try:
        workbook.save(temporary)
        os.replace(temporary, out_path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return out_path
