"""项目周报（Markdown）：把驾驶舱数据整理成可直接粘进邮件/群里的文本。

只读数据库和台账，不写业务数据；生成的文件放在 存储根目录\\_生成文件\\。
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from .dashboard import ProjectCard, build_dashboard
from .models import Project

OUT_DIR = "_生成文件"

_LEVEL_CN = {"overdue": "已逾期", "today": "今天到期", "soon": "3 天内", "normal": ""}


def _cell(text) -> str:
    # Markdown 注入防护：竖线/换行不能破坏表格结构或伪造新行
    return (str(text or "").replace("|", "\\|")
            .replace("\r", " ").replace("\n", " "))


def _count_attachments(rows: list[ProjectCard], att_root: Path) -> int:
    """各项目附件目录里的文件总数；读不了就按 0 算，周报不能因此生成失败。"""
    total = 0
    for c in rows:
        if c.closed or c.id is None:
            continue
        folder = att_root / str(c.id)
        try:
            total += sum(1 for p in folder.iterdir() if p.is_file()) if folder.is_dir() else 0
        except OSError:
            continue
    return total


def build_weekly(projects: list[Project], ships: list[dict],
                 root: Path, today: date | None = None) -> str:
    today = today or date.today()
    monday = today - timedelta(days=today.weekday())
    dash = build_dashboard(projects, ships, today)
    k = dash.kpi
    att_root = Path(root) / "_附件"
    out: list[str] = []
    add = out.append

    add(f"# 项目周报 · {today.isoformat()}")
    add("")
    add(f"统计区间：{monday.isoformat()} ~ {today.isoformat()}")
    add("")
    add("## 一、概览")
    add("")
    add("| 指标 | 数量 |")
    add("|---|---|")
    add(f"| 在研项目 | {k.get('active', 0)} |")
    add(f"| 逾期项目 | {k.get('overdue', 0)} |")
    add(f"| 14 天内到期 | {k.get('due14', 0)} |")
    add(f"| 未完成节点 | {k.get('milestones_open', 0)} |")
    add(f"| 必办事项 | {k.get('todo', 0)}（逾期 {k.get('todo_overdue', 0)}） |")
    add(f"| 待发运 | {k.get('ship_pending', 0)} |")
    active = int(k.get("active", 0) or 0)
    overdue = int(k.get("overdue", 0) or 0)
    rate = f"{(active - overdue) * 100 // active}%" if active else "—"
    nodes_late = sum(1 for c in dash.projects if not c.closed
                     and c.days_left is not None and c.days_left < 0)
    att_total = _count_attachments(dash.projects, att_root)
    add(f"| 按期项目占比 | {rate} |")
    add(f"| 逾期节点 | {nodes_late} |")
    add(f"| 项目附件合计 | {att_total} |")
    add("")

    add("## 二、项目进度")
    add("")
    rows: list[ProjectCard] = dash.projects
    if not rows:
        add("（暂无项目）")
    else:
        add("| 项目 | 阶段 | 状态 | 下一节点 | 计划日期 | 剩余/逾期 | 待补 |")
        add("|---|---|---|---|---|---|---|")
        for c in rows:
            if c.closed:
                continue
            if c.days_left is None:
                left = "—"
            elif c.days_left < 0:
                left = f"逾期 {abs(c.days_left)} 天"
            elif c.days_left == 0:
                left = "今天到期"
            else:
                left = f"剩 {c.days_left} 天"
            add("| " + " | ".join((
                _cell(c.name), _cell(c.stage), _cell(c.status),
                _cell(c.milestone), _cell(c.plan_date), left, _cell(c.blocker))) + " |")
    add("")

    add("## 三、本周必办")
    add("")
    if not dash.todo:
        add("（没有待办事项）")
    else:
        for t in dash.todo[:40]:
            tag = _LEVEL_CN.get(t.level, "")
            line = f"- [{_cell(t.kind)}] {_cell(t.content)}"
            if t.project_name:
                line += f" —— {_cell(t.project_name)}"
            if t.due:
                line += f"（计划 {_cell(t.due)}"
                line += f"，{tag}" if tag else ""
                line += "）"
            add(line)
    add("")

    add("## 四、项目资料与附件")
    add("")
    if not rows:
        add("（暂无项目）")
    else:
        add("| 项目 | 零件号 | 附件数 |")
        add("|---|---|---|")
        for c in rows:
            if c.closed or c.id is None:
                continue
            folder = att_root / str(c.id)
            try:
                n = sum(1 for p in folder.iterdir() if p.is_file()) if folder.is_dir() else 0
            except OSError:
                n = 0
            add(f"| {_cell(c.name)} | {_cell(c.parts)} | {n} |")
    add("")
    add("> 由 PMWorkbench 自动生成，数字取自本机数据，不代替人工判断。")
    add("")
    return "\n".join(out)


def write_weekly(projects: list[Project], ships: list[dict],
                 root: Path, today: date | None = None) -> Path:
    """生成周报并返回文件路径（同名自动覆盖当天的文件）。"""
    today = today or date.today()
    text = build_weekly(projects, ships, root, today)
    out_dir = Path(root) / OUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"项目周报_{today.isoformat()}.md"
    path.write_text(text, encoding="utf-8")
    return path
