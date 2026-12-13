"""零件成熟度状态：由 Valeo 门户事项的批准情况推导。

判定依据（2026-12-05 与用户确认）：
  · SISV 阶段「Initial Sample Report acceptance」已批准 → IS（ISR 认可）
  · DESV 阶段「prototypes inspection」已批准          → OTS
  · 两者都批准取 IS（更高级的一档）

项目级结论：项目下所有零件都是 IS，项目状态才算「已认可」；
只要还有一个零件没到 IS，项目就仍在研。

这些都是**推导值**，不落库：门户数据是外部来源，抓一次算一次即可。
"""
from __future__ import annotations
from ..notice import data_error

PART_IS = "IS"
PART_OTS = "OTS"

# (阶段, 事项名关键词组, 状态)。关键词组内为「全部命中」，多组之间为「任一命中」。
# 优先判 IS，命中即返回，不再往下判。
RULES: list[tuple[str, tuple[tuple[str, ...], ...], str]] = [
    ("SISV", (("initial sample report acceptance",),
              ("initial sample", "accept")), PART_IS),
    ("DESV", (("prototypes inspection",),
              ("prototype", "inspect")), PART_OTS),
]

# 状态排序：数字越大越靠后（越成熟）
ORDER = {PART_OTS: 1, PART_IS: 2}


def _norm(part_no: str) -> str:
    """零件号规范化：去首尾空格、转大写，用于跨来源比较。"""
    return (part_no or "").strip().upper()


def _match(name: str, groups: tuple[tuple[str, ...], ...]) -> bool:
    low = (name or "").lower()
    return any(all(k in low for k in group) for group in groups)


def part_status(store, process_id: str) -> str:
    """单个流程（零件）的状态；没有任何相关事项被批准时返回空串。"""
    if store is None or not process_id:
        return ""
    try:
        items = store.items(process_id)
    except Exception as exc:
        data_error("Valeo 门户事项", exc)
        return ""
    return _status_from_items(items)


def _status_from_items(items) -> str:
    """由一组事项推导状态（纯计算，不读库）。"""
    approved = [(it["stage"], it["name"] or "") for it in items if it["status"] == "APPROVED"]
    for stage, groups, status in RULES:
        if any(s == stage and _match(n, groups) for s, n in approved):
            return status
    return ""


def _items_by_process(store) -> dict[str, list] | None:
    """一次读出全部事项并按流程分组；读取失败返回 None（调用方退回逐个查询）。"""
    try:
        rows = store.items()
    except Exception as exc:
        data_error("Valeo 门户事项", exc)
        return None
    out: dict[str, list] = {}
    for it in rows:
        out.setdefault(it["process_id"], []).append(it)
    return out


def part_status_map(store) -> dict[str, str]:
    """零件号 → 状态。

    同一零件号可能有多条流程（改版会新开流程），取最成熟的那条，
    避免因为老流程没走完把状态判低了。
    """
    if store is None:
        return {}
    try:
        procs = store.processes()
    except Exception as exc:
        data_error("Valeo 门户零件清单", exc)
        return {}
    out: dict[str, str] = {}
    by_proc = _items_by_process(store)
    for p in procs:
        part_no = (p["part_no"] or "").strip()
        if not part_no:
            continue
        if by_proc is None:                 # 全量读取失败：退回逐个查询，行为不退化
            st = part_status(store, p["process_id"])
        else:
            st = _status_from_items(by_proc.get(p["process_id"], ()))
        cur = out.get(part_no)
        # 空状态也写进去（值为空串），调用方不必区分「没这个零件」和「这个零件没到 IS」
        if cur is None or ORDER.get(st, 0) > ORDER.get(cur, 0):
            out[part_no] = st
    return out


def project_is_approved(part_nos: list[str], status_map: dict[str, str]) -> bool:
    """项目下所有零件都到 IS 才算认可。

    没有零件号的项目不自动升级（无从判断，交给用户手动设）。
    零件号比较忽略大小写和首尾空格——项目里手填的和门户抓来的写法常不一致。
    """
    nos = [_norm(n) for n in part_nos if n and n.strip()]
    if not nos:
        return False
    by_no = {_norm(k): v for k, v in status_map.items()}
    return all(by_no.get(n) == PART_IS for n in nos)
