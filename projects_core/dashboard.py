"""时间线聚合（移植自 Web 版 app.dash_from_projects + v8.0 必办清单）。

数据源 = 项目索引 + 发货台账，纯函数，无 IO。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache

from .models import Project
from .shipping import parse_date

CLOSED = ("已取消", "暂停")
# 立项阶段应具备的资料（缺失才在项目卡片上标「待补」）。
# 模具 PO 记编号（下单才有值），认可时间是项目后期节点，不在此列。
# 「模具 PO 未下单」不计入待办数：立项阶段本来就还没下单，逐项目各算一条会让
# 「待办事项」的数字随项目数虚高，而它并不对应一件要今天去做的事。
REQUIRED_DOCS = (("模具 PO", "mold_po"),)
KEY_ALIASES = {"FOT": ("fot", "首次送样", "送样"), "OTS": ("ots", "工装样件"),
               "PPAP": ("ppap", "psw"), "SOP": ("sop", "量产")}
# 别名表预计算成元组，节点去重时不再反复取 dict 视图
_KEY_ALIASES_ITEMS = tuple(KEY_ALIASES.items())

_PDATE_RE = re.compile(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})")
_RESIDUAL_RE = re.compile(r"[\s\-_·/()（）:：]+")


@lru_cache(maxsize=4096)
def _pdate_text(text: str) -> date | None:
    m = _PDATE_RE.search(text)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def pdate(sv) -> date | None:
    """宽松日期解析：2026-11-10 / 2026.11.10 / 2026/11/10（节点日期高度重复，带缓存）"""
    return _pdate_text(str(sv or ""))


@lru_cache(maxsize=256)
def _residual_aliases(key_names: tuple) -> tuple:
    """残差计算要剔除的别名（小写、长者优先），按命中的别名组缓存。"""
    return tuple(sorted((a.lower() for a in key_names), key=len, reverse=True))


@dataclass
class ProjectCard:
    id: int | None
    name: str
    code: str = ""
    oem: str = ""
    plant: str = ""
    status: str = ""
    closed: bool = False
    parts: str = ""
    stage: str = ""
    milestone: str = ""
    plan_date: str = ""
    days_left: int | None = None
    overdue: bool = False
    blocker: str = ""
    action: str = ""
    all_done: bool = False


@dataclass
class TodoItem:
    kind: str            # 开发节点 / 待发货 / 待补资料
    content: str
    project_id: int | None = None
    project_name: str = ""
    ref_id: str = ""     # 发货单号等
    due: str = ""
    days_left: int | None = None
    level: str = "normal"  # overdue / today / soon / normal


@dataclass
class Dashboard:
    kpi: dict = field(default_factory=dict)
    projects: list[ProjectCard] = field(default_factory=list)
    milestones: list[dict] = field(default_factory=list)
    todo: list[TodoItem] = field(default_factory=list)


def _level(days: int | None) -> str:
    if days is None:
        return "normal"
    if days < 0:
        return "overdue"
    if days == 0:
        return "today"
    if days <= 3:
        return "soon"
    return "normal"


def _stage(p: Project, closed: bool) -> str:
    if closed:
        return p.status
    if p.mold_isr:
        return "已认可"
    if p.mold_po:
        return "模具已下单"
    if p.mold_supplier:
        return "模具询价中"
    return "立项"


def build_dashboard(projects: list[Project], ships: list[dict],
                    today: date | None = None, days: int = 7) -> Dashboard:
    """汇总驾驶舱数据：KPI、必办清单、项目卡片、里程碑表。只读数据库，不写。"""
    today = today or date.today()
    dash = Dashboard()
    todo: list[TodoItem] = []

    for p in projects:
        if p.status == "未登记":
            continue
        closed = p.status in CLOSED
        display_name = p.display_name   # 属性现算，卡片/待办/里程碑表共用一份
        part_nos = p.part_nos

        # 节点：全部带日期的里程碑，按日期排序，同日期同义去重（每节点只解析一次日期）
        nodes = []
        for m in p.milestones:
            dt = pdate(m.date)
            if dt:
                nodes.append((dt, m))
        dedup, seen = [], set()
        # 同日同义节点去重时，未完成的排在前面优先保留
        for dt, m in sorted(nodes, key=lambda x: (x[0], x[1].done)):
            name_upper, name_lower = m.name.upper(), m.name.lower()
            key_names = tuple(a for k, v in _KEY_ALIASES_ITEMS
                              if k in name_upper or any(x in name_lower for x in v)
                              for a in v)
            # 签名收紧：别名之外还要比对去掉别名后的残差，避免「送样评审」
            # 与「送样确认」这类同含别名、实为不同节点被误去重；
            # 纯别名写法（FOT / 首次送样）残差同为空，仍能去重。
            residual = name_lower
            for alias in _residual_aliases(key_names):
                residual = residual.replace(alias, "")
            residual = _RESIDUAL_RE.sub("", residual)
            sig = (dt, key_names, residual) if key_names else (dt, (), residual)
            if sig in seen:
                continue
            seen.add(sig)
            dedup.append((dt, m))

        open_nodes = [x for x in dedup if not x[1].done]      # 未完成节点
        overdue_nodes = [x for x in open_nodes if x[0] < today]
        upcoming = [x for x in open_nodes if x[0] >= today]
        if overdue_nodes:
            nxt, is_overdue = overdue_nodes[0], True
        elif upcoming:
            nxt, is_overdue = upcoming[0], False
        else:
            nxt, is_overdue = None, False                        # 没有未完成节点
        days_left = (nxt[0] - today).days if nxt else None
        if closed:
            days_left = None
        all_done = bool(dedup) and not open_nodes and not closed

        miss = []
        for label, val in REQUIRED_DOCS:      # 立项阶段就该有的资料
            if not getattr(p, val).strip():
                miss.append(label)
        if not dedup:
            miss.append("开发节点")
        if not part_nos:
            miss.append("零件号")
        blocker = ("待补：" + "、".join(miss)) if miss and not closed else ""
        if miss and not closed:
            # 「待补资料」原来只写进项目卡片的提示，从没进过必办清单（这一类永远不会被生成）
            todo.append(TodoItem("待补资料", "待补：" + "、".join(miss),
                                 p.id, display_name, level="normal"))

        action = ""
        if not closed and nxt:
            if is_overdue:
                action = f"逾期 {abs(days_left)} 天：{nxt[1].name}"
                if len(overdue_nodes) > 1:
                    action += f"（另有 {len(overdue_nodes) - 1} 个节点逾期）"
            elif days_left is not None and days_left <= 14:
                action = f"{days_left} 天后：{nxt[1].name}"

        dash.projects.append(ProjectCard(
            id=p.id, name=display_name, code=p.code, oem=p.oem, plant=p.plant,
            status=p.status, closed=closed, parts=" / ".join(part_nos),
            stage=_stage(p, closed),
            milestone=(nxt[1].name if nxt else ""),
            plan_date=(nxt[0].isoformat() if nxt else ""),
            days_left=days_left, overdue=is_overdue and not closed,
            blocker=blocker, action=action, all_done=all_done))

        # 里程碑表
        for dt, m in dedup:
            if closed:
                continue
            dl = (dt - today).days
            dash.milestones.append({
                "project_id": p.id, "project": display_name, "name": m.name,
                "plan_date": dt.isoformat(), "days_left": dl, "note": m.note,
                "deliverables": getattr(m, "deliverables", "") or "", "done": m.done})
            if m.done:
                continue
            if dl <= days:
                todo.append(TodoItem("开发节点", f"{m.name}" + (f"（{m.note}）" if m.note else ""),
                                     p.id, display_name, due=dt.isoformat(),
                                     days_left=dl, level=_level(dl)))

    # 发货记录按 id 去重（无 id 的逐行保留）：重复记录不重复生成待办/KPI
    deduped_ships, seen_ship_ids = [], set()
    for s in ships:
        sid = str(s.get("id") or "").strip()
        if sid:
            if sid in seen_ship_ids:
                continue
            seen_ship_ids.add(sid)
        deduped_ships.append(s)

    # 发货 → 必办清单（未发出且计划日在窗口内或已逾期；已取消/已归档不算）
    for s in deduped_ships:
        status = str(s.get("status") or "").strip().lower()
        if status in ("shipped", "cancelled", "canceled", "archived",
                      "已发出", "已取消", "取消", "已归档", "归档") \
                or s.get("archived") or s.get("cancelled") or s.get("canceled"):
            continue
        plan = parse_date(s.get("plan_date"))
        if not plan:
            continue
        dl = (plan - today).days
        if dl <= days:
            todo.append(TodoItem("待发货", f"{s.get('project', '')} → {s.get('customer', '')}",
                                 project_name=s.get("project", ""), ref_id=s.get("id", ""),
                                 due=plan.isoformat(), days_left=dl, level=_level(dl)))

    order = {"overdue": 0, "today": 1, "soon": 2, "normal": 3}
    dash.todo = sorted(todo, key=lambda t: (order[t.level], t.days_left if t.days_left is not None else 10**6))

    active = [c for c in dash.projects if not c.closed]
    dash.kpi = {
        "active": len(active),
        "overdue": sum(1 for c in active if c.overdue),
        "due14": sum(1 for c in active if c.days_left is not None and 0 <= c.days_left <= 14),
        # 未完成里程碑含逾期（days_left<0），逾期未做更应计入
        "milestones_open": sum(1 for m in dash.milestones if not m["done"]),
        "todo": len(todo),
        "todo_overdue": sum(1 for t in todo if t.level == "overdue"),
        "ship_pending": sum(1 for s in deduped_ships
                            if s.get("status") in ("planned", "ready", "delayed")),
    }
    dash.milestones.sort(key=lambda m: (m["done"], m["plan_date"]))   # 未完成在前
    return dash
