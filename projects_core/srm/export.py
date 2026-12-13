"""Excel 导出与完成情况汇总。"""
from __future__ import annotations

import os

from .store import Store, parse_date, plan_of

STATUS_CN = {
    "completed": "已完成",
    "completed_late": "已完成（延期）",
    "late": "延期未完成",
    "in_progress": "进行中",
    "not_applicable": "不适用",
    "pending": "未开始",
    "": "",
}
ITEM_STATUS_CN = {"APPROVED": "已批准", "OPEN": "未提交", "SUBMITTED": "待批准",
                  "REJECTED": "已退回", "not_applicable": "不适用", "pending": "未开始"}


def status_cn(status: str) -> str:
    """状态中文。门户上没给状态的，说明该事项还没开始。"""
    if not status:
        return "未开始"
    return ITEM_STATUS_CN.get(status, status)

STAGES = ["DESV", "PROV", "SISV"]

# 只有这几种状态才计入统计。门户里「未开始」的事项不可点击、没有实际流程，
# 空状态和「不适用」同理，都不参与完成率 / 未完成数 / 计划完成时间的计算。
COUNTABLE_STATUS = ("APPROVED", "OPEN", "SUBMITTED", "REJECTED")


def countable(it) -> bool:
    """这条事项是否参与统计：有事项 ID 且状态是可提交的四种之一。"""
    return bool(it["item_id"]) and (it["status"] or "").strip().upper() in COUNTABLE_STATUS

def _load_openpyxl() -> None:
    """汇总统计保持轻量；只有真正导出 Excel 时才加载 openpyxl/NumPy。"""
    global Workbook, Alignment, Font, get_column_letter
    global HEADER_FILL, HEADER_FONT, BORDER
    if "Workbook" not in globals():
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill, Border, Side
        from openpyxl.utils import get_column_letter
        HEADER_FILL = PatternFill("solid", fgColor="1F3864")
        HEADER_FONT = Font(color="FFFFFF", bold=True, size=10)
        thin = Side(style="thin", color="D9D9D9")
        BORDER = Border(left=thin, right=thin, top=thin, bottom=thin)


def _norm_date(text: str) -> str:
    """门户里的日期是 2026/11/13 这种格式，统一成 2026-11-13。"""
    text = (text or "").strip()
    if not text:
        return ""
    d = parse_date(text)
    return d.isoformat() if d else text


def snapshot(store: Store) -> tuple[list, list]:
    """一次读出零件表与事项表，供汇总 / 导出复用。

    零件汇总、事项汇总、导出各要这两张表：各自再调一次 store.processes() /
    store.items() 就会把整库扫好几遍（导出 3 遍、刷新 2 遍），零件上千时
    这是导出与开页最重的一步。
    """
    return store.processes(), store.items()


def summarize(store: Store, snap=None) -> list[dict]:
    """按零件汇总 DESV/PROV/SISV 完成情况，只统计可提交事项（有事项 ID）。

    snap：可选 (零件行列表, 事项行列表)，传入时不再重扫数据库。
    """
    procs_rows, items_rows = snap if snap is not None else snapshot(store)
    procs = {p["process_id"]: p for p in procs_rows}
    agg: dict[str, dict] = {}
    for it in items_rows:
        if not countable(it):
            continue
        p = procs.get(it["process_id"])
        if not p:
            continue
        a = agg.setdefault(it["process_id"], {
            "process_id": it["process_id"],
            "project": p["project"], "part_no": p["part_no"],
            "part_name": p["part_name"] or p["part_desc"],
            "rev_level": (p["rev_level"] if "rev_level" in p.keys() else "") or "",
            "pqa_process_no": (p["pqa_process_no"] if "pqa_process_no" in p.keys() else "") or "",
            "stages": {s: {"total": 0, "done": 0, "open": 0, "submitted": 0} for s in STAGES},
            "plans": [],
            "supplier_fpdr": _norm_date(p["supplier_fpdr"] if "supplier_fpdr" in p.keys() else ""),
            "supplier": p["supplier"] if "supplier" in p.keys() else "",
        })
        cell = a["stages"].get(it["stage"])
        if cell is None:
            continue
        cell["total"] += 1
        st = it["status"]
        if st == "APPROVED":
            cell["done"] += 1
        elif st == "SUBMITTED":
            cell["submitted"] += 1
            cell["open"] += 1
        else:
            cell["open"] += 1
        if st != "APPROVED":
            plan = plan_of(it)[0]
            if plan:
                a["plans"].append(plan)
    out = []
    for a in agg.values():
        a["open_total"] = sum(c["open"] for c in a["stages"].values())
        a["total"] = sum(c["total"] for c in a["stages"].values())
        a["rate"] = (a["total"] - a["open_total"]) / a["total"] if a["total"] else 0.0
        a["next_plan"] = min(a["plans"]) if a["plans"] else ""
        out.append(a)
    out.sort(key=lambda x: (-x["open_total"], x["part_no"]))
    return out


def _recount(a: dict) -> dict:
    """按「零件」重新计数：同一个零件号下的多条流程只算一个零件。

    一个零件只要还有一条流程没完成就算未完成；全部流程都已批准才算已完成。
    （按流程计数会把同一零件号重复计几次，带筛选导出时尤其明显。）
    """
    parts: dict[str, list[int]] = {}
    for r in a["all"]:
        st = parts.setdefault(r["part_key"], [0, 0])     # [未完成行数, 已完成行数]
        st[1 if r["approved"] else 0] += 1
    a["total"] = len(parts)
    a["open"] = sum(1 for o, _d in parts.values() if o)
    a["done"] = a["total"] - a["open"]
    deadlines = [parse_date(r["deadline"]) for r in a["rows"] if r["deadline"]]
    deadlines = [d for d in deadlines if d is not None]
    plans = [r["plan"] for r in a["rows"] if r["plan"]]
    a["earliest_deadline"] = min(deadlines).isoformat() if deadlines else ""
    a["earliest_plan"] = min(plans) if plans else ""
    a["rows"].sort(key=lambda r: (r["plan"] or "9999", r["part_no"]))
    return a


def summarize_items(store: Store, snap=None) -> list[dict]:
    """按「阶段 + 事项」汇总：这个事项一共涉及多少零件、还有多少没完成、最近该什么时候完成。

    同一事项常由同一个人负责，按事项拉清单可以直接发给他。
    计数按零件号去重：同一零件号下的多条流程只算一个零件。
    snap：可选 (零件行列表, 事项行列表)，传入时不再重扫数据库。
    """
    procs_rows, items_rows = snap if snap is not None else snapshot(store)
    procs = {p["process_id"]: p for p in procs_rows}
    agg: dict[tuple, dict] = {}
    for it in items_rows:
        if not countable(it):
            continue
        p = procs.get(it["process_id"])
        if not p:
            continue
        key = (it["stage"], (it["name"] or "").strip())
        a = agg.setdefault(key, {
            "stage": key[0], "name": key[1],
            "total": 0, "done": 0, "open": 0,
            "rows": [], "all": [],
        })
        approved = (it["status"] or "").strip().upper() == "APPROVED"
        d = parse_date(it["deadline"] or "")
        plan = plan_of(it)[0]
        part_no = (p["part_no"] or "").strip()
        row = {
            "project": p["project"], "part_no": p["part_no"],
            "part_name": p["part_name"] or p["part_desc"],
            "rev_level": (p["rev_level"] if "rev_level" in p.keys() else "") or "",
            "process_id": it["process_id"],
            "pqa_process_no": (p["pqa_process_no"] if "pqa_process_no" in p.keys() else "") or "",
            "status": status_cn(it["status"]),
            "approved": approved,
            "deadline": d.isoformat() if d else "",
            "plan": plan,
            # 零件身份：零件号为空时退回流程号，避免把不同流程并成一个零件
            "part_key": part_no or f"#{it['process_id']}",
        }
        a["all"].append(row)
        if not approved:
            a["rows"].append(row)
    out = [_recount(a) for a in agg.values()]
    out.sort(key=lambda x: (-x["open"], x["earliest_plan"] or "9999", x["stage"], x["name"]))
    return out


def _limit(item: dict, keep) -> dict:
    """只保留 keep（零件号集合）里的零件，并按保留后的行重新计数。

    计数必须从「全部行」（含已完成）重新算：只数未完成行会让已完成恒为 0、
    总数变成未完成数。
    """
    if keep is None:
        return item
    allrows = [r for r in item["all"] if r["part_no"] in keep]
    out = {**item, "all": allrows, "rows": [r for r in allrows if not r["approved"]]}
    return _recount(out)


def export_item_list(store: Store, stage: str, name: str, path: str, keep=None) -> str:
    """导出单个事项的未完成零件清单，可直接发给该事项的负责人。"""
    _load_openpyxl()
    item = next((a for a in summarize_items(store)
                 if a["stage"] == stage and a["name"] == name), None)
    if item is None:
        raise ValueError("未找到该事项")
    item = _limit(item, keep)
    if not item["rows"]:
        raise ValueError("当前筛选条件下该事项没有未完成的零件")
    wb = Workbook()
    wb.remove(wb.active)
    head = f"{stage} · {name}"
    rows = [[r["project"], r["part_no"], r["part_name"], r["pqa_process_no"],
             r["status"], r["plan"]] for r in item["rows"]]
    ws = _sheet(wb, "未完成清单",
                ["项目", "零件号", "零件名称", "PQA 流程号", "状态", "计划完成时间"], rows,
                widths=[30, 13, 30, 30, 10, 14])
    ws.insert_rows(1, 2)
    # 插入两行标题后，表头在第 3 行：冻结和筛选都要跟着改到第 3 行
    ws.freeze_panes = "A3"
    last_col = get_column_letter(ws.max_column)
    ws.auto_filter.ref = f"A3:{last_col}{ws.max_row}"
    ws.row_dimensions[3].height = 30
    ws.row_dimensions[1].height = 22
    ws["A1"] = head
    ws["A1"].font = Font(size=13, bold=True)
    ws["A2"] = f"涉及 {item['total']} 个零件，已完成 {item['done']} 个，未完成 {item['open']} 个" \
               f"　计划完成时间 {item['earliest_plan'] or '—'}"
    ws["A2"].font = Font(size=10, color="666666")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    try:
        from .. import excel_style as _style
        _style.polish_workbook(wb, header_row=3)
    except Exception:      # noqa: BLE001  样式失败不影响导出
        pass
    wb.save(path)
    return path


def _sheet(wb, title, headers, rows, widths=None):
    """写一张表：表头加粗、列宽自适应、冻结首行。"""
    _load_openpyxl()
    ws = wb.create_sheet(title)
    ws.append(headers)
    for c in ws[1]:
        c.fill = HEADER_FILL
        c.font = HEADER_FONT
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for r in rows:
        ws.append(r)
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.border = BORDER
            c.alignment = Alignment(vertical="center", wrap_text=False)
            c.font = Font(size=10)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    if widths:
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[1].height = 30
    return ws


def export(store: Store, path: str, keep=None) -> str:
    """导出 Excel：项目总表 / 事项汇总 / 未完成明细 / 零件完成情况等。

    keep: 零件号集合。传入时各张表只包含这些零件（与界面当前筛选一致）；None 为全部。
    """
    _load_openpyxl()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    wb = Workbook()
    wb.remove(wb.active)

    snap = snapshot(store)          # 两张表只读一遍，下面各张 sheet 都复用
    procs = list(snap[0])
    if keep is not None:
        procs = [p for p in procs if p["part_no"] in keep]
    rows = []
    for p in procs:
        rows.append([
            p["project"], p["type"], p["part_no"], p["part_name"] or p["part_desc"],
            p["rev_level"], p["orgaloc"], p["supplier"], p["complexity"], p["pqa_process_no"],
            p["vrf"], p["tooling_launch"], p["supplier_fpdr"], p["is_validation"],
            STATUS_CN.get(p["soco"], p["soco"]), STATUS_CN.get(p["svrf"], p["svrf"]),
            STATUS_CN.get(p["desv"], p["desv"]), STATUS_CN.get(p["prov"], p["prov"]),
            STATUS_CN.get(p["sisv"], p["sisv"]), STATUS_CN.get(p["pqag"], p["pqag"]),
            STATUS_CN.get(p["sl"], p["sl"]),
            p["soco_date"], p["svrf_date"], p["desv_date"], p["prov_date"],
            p["sisv_date"], p["pqag_date"], p["sl_date"], p["fetched_at"],
        ])
    _sheet(wb, "项目总表",
           ["项目", "类型", "零件号", "零件名称", "版本", "Orgaloc", "供应商", "复杂度", "PQA 流程号",
            "VRF", "Tooling Launch", "Supplier FPDR", "IS Validation",
            "SoCo", "SVRF", "DESV", "PROV", "SISV", "PQAG", "Serial Life",
            "SoCo 日期", "SVRF 日期", "DESV 日期", "PROV 日期", "SISV 日期", "PQAG 日期", "SL 日期",
            "抓取时间"],
           rows,
           widths=[26, 6, 12, 28, 6, 10, 30, 8, 34, 12, 14, 14, 14,
                   14, 14, 14, 14, 14, 14, 14, 12, 12, 12, 12, 12, 12, 12, 20])

    # 按事项汇总：一个事项常由同一人负责，这张表用来分工和催办
    # 只要筛选后还涉及零件就保留（只留未完成行会把「全部已完成」的事项整行丢掉）
    items = [_limit(a, keep) for a in summarize_items(store, snap)]
    items = [a for a in items if a["total"] > 0]
    irows = [[a["stage"], a["name"], a["total"], a["done"], a["open"],
              a["earliest_plan"]] for a in items]
    _sheet(wb, "事项汇总",
           ["阶段", "事项", "涉及零件", "已完成", "未完成", "计划完成时间"],
           irows, widths=[8, 52, 10, 9, 9, 14])

    # 未完成明细：按事项分组，只留未完成的（已完成的不需要催）
    trows = []
    for a in items:
        for r in a["rows"]:
            trows.append([a["stage"], a["name"], r["project"], r["part_no"], r["part_name"],
                          r["pqa_process_no"], r["status"], r["plan"]])
    _sheet(wb, "未完成明细",
           ["阶段", "事项", "项目", "零件号", "零件名称", "PQA 流程号", "状态", "计划完成时间"],
           trows, widths=[8, 46, 26, 12, 26, 30, 10, 14])

    summary = summarize(store, snap)
    if keep is not None:
        summary = [a for a in summary if a["part_no"] in keep]
    header = ["项目", "零件号", "零件名称", "PQA 流程号"]
    for s in STAGES:
        header += [f"{s} 项数", f"{s} 已完成", f"{s} 未完成"]
    header += ["未完成合计", "事项合计", "完成率", "下一步计划完成", "状态"]
    widths = [26, 12, 26, 30] + [9, 10, 10] * 3 + [11, 10, 8, 14, 10]

    summary_rows = []
    for a in summary:
        line = [a["project"], a["part_no"], a["part_name"], a.get("pqa_process_no") or ""]
        for s in STAGES:
            c = a["stages"][s]
            line += [c["total"], c["done"], c["open"]]
        line += [a["open_total"], a["total"],
                 f"{a['rate'] * 100:.0f}%" if a["total"] else "",
                 a["next_plan"],
                 "未完成" if a["open_total"] else "已完成"]
        summary_rows.append(line)
    _sheet(wb, "零件完成情况", header, summary_rows, widths=widths)

    pending = [r for a, r in zip(summary, summary_rows) if a["open_total"] > 0]
    _sheet(wb, "未完成零件", header, pending, widths=widths)

    try:
        from .. import excel_style as _style
        _style.polish_workbook(wb, header_row=1)
    except Exception:      # noqa: BLE001  样式失败不影响导出
        pass
    wb.save(path)
    return path
