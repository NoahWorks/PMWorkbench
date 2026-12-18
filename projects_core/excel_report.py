"""项目周报 / 月报（Excel，含视觉设计）与健康度评分。

输出一份可直接发给客户或管理层的 xlsx：
- 总览页：标题带、KPI 卡片、风险项目、状态分布图与近 6 月发货图；
- 项目进度、节点计划、待办清单、发货明细、门户事项分表；
- 统一字体、配色、斑马纹、冻结表头、横向打印按页宽缩放。

只读数据，不写业务库；文件放在 存储根目录\\_生成文件\\。
"""

from __future__ import annotations

import calendar
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from . import excel_style as S

if TYPE_CHECKING:   # 仅供类型标注；dashboard 会连带加载 shipping，延迟到真正出报表时
    from .dashboard import ProjectCard
    from .models import Project


# 原顶层导入的名字保持可 `from .excel_report import X`（PEP 562 懒加载）
_LAZY = {
    "ProjectCard": (".dashboard", "ProjectCard"),
    "build_dashboard": (".dashboard", "build_dashboard"),
    "pdate": (".dashboard", "pdate"),
    "Project": (".models", "Project"),
}


def __getattr__(name: str):
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module
    value = getattr(import_module(target[0], __package__), target[1])
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY))

OUT_DIR = "_生成文件"

# 近 6 个月按月统计发货
_MONTH_NAMES = ["1月", "2月", "3月", "4月", "5月", "6月",
                "7月", "8月", "9月", "10月", "11月", "12月"]


# ---------------------------------------------------------------- 健康度

def health_score(card: ProjectCard) -> tuple[int, str, str]:
    """项目健康度 0–100：返回 (分数, 等级文字, 颜色)。

    规则保持可解释：逾期是最重的扣分项，其次是有阻塞/风险描述；
    已关闭项目直接 100 分，避免历史项目把整体拉低。
    """
    if card.closed:
        return 100, "已结项", S.OK
    score = 100
    if card.days_left is not None and card.days_left < 0:
        score -= min(55, 20 + abs(card.days_left) * 3)
    if card.blocker:
        score -= 15
    if any(k in (card.status or "") for k in ("暂停", "阻塞", "风险")):
        score -= 10
    score = max(0, min(100, score))
    if score >= 80:
        return score, "健康", S.OK
    if score >= 60:
        return score, "关注", S.WARN
    return score, "风险", S.BAD


# ---------------------------------------------------------------- 统计

def _labels(val: bool = False, percent: bool = False):
    """图表数据标签：只显示数值/百分比，不显示「系列名 + 分类名」那串噪音。"""
    from openpyxl.chart.label import DataLabelList
    dl = DataLabelList()
    dl.showVal = val
    dl.showPercent = percent
    dl.showSerName = False
    dl.showCatName = False
    dl.showLegendKey = False
    return dl

def _ship_stats(ships: list[dict]) -> dict:
    from .dashboard import pdate
    total = len(ships)
    shipped = [s for s in ships if s.get("actual_date")]
    pending = total - len(shipped)
    ontime = 0
    counted = 0
    for s in shipped:
        plan = pdate(s.get("plan_date"))
        act = pdate(s.get("actual_date"))
        if plan and act:
            counted += 1
            if act <= plan:
                ontime += 1
    rate = round(ontime * 100 / counted) if counted else None
    return {"total": total, "shipped": len(shipped), "pending": pending,
            "ontime": ontime, "counted": counted, "rate": rate}


def _monthly_ships(ships: list[dict], today: date, months: int = 6) -> list[tuple[str, int, int | None]]:
    """近 N 个月：[(月份, 发货单数, 准时率%)]。"""
    from .dashboard import pdate
    out = []
    for k in range(months - 1, -1, -1):
        y, m = today.year, today.month - k
        while m <= 0:
            m += 12
            y -= 1
        first = date(y, m, 1)
        last = date(y, m, calendar.monthrange(y, m)[1])
        rows = [s for s in ships
                if (d := pdate(s.get("actual_date"))) and first <= d <= last]
        counted = ontime = 0
        for s in rows:
            plan = pdate(s.get("plan_date"))
            act = pdate(s.get("actual_date"))
            if plan and act:
                counted += 1
                ontime += 1 if act <= plan else 0
        rate = round(ontime * 100 / counted) if counted else None
        out.append((f"{y}-{m:02d}", len(rows), rate))
    return out


def _flatten_srm(items: list[dict]) -> list[list]:
    rows = []
    for it in items:
        rows.append([it.get("stage", ""), it.get("name", ""), it.get("total", 0),
                     it.get("done", 0), it.get("open", 0),
                     (it.get("rows") or [{}])[0].get("plan", "") if it.get("rows") else ""])
    return rows


# ---------------------------------------------------------------- 报表

def build_report(projects: list[Project], ships: list[dict], root: Path,
                 period: str = "周报", today: date | None = None,
                 srm_items: list[dict] | None = None) -> object:
    """构建工作簿对象；period 取「周报」或「月报」。"""
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, PieChart, Reference
    from openpyxl.chart.label import DataLabelList

    from .dashboard import build_dashboard, pdate

    today = today or date.today()
    if period == "月报":
        start = date(today.year, today.month, 1)
        end = date(today.year, today.month, calendar.monthrange(today.year, today.month)[1])
    else:
        start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=6)
    dash = build_dashboard(projects, ships, today)
    k = dash.kpi
    stats = _ship_stats(ships)
    active = [c for c in dash.projects if not c.closed]
    open_cards = [c for c in active if c.status not in ("已结项", "已完成")]
    overdue = [c for c in active if c.overdue]
    ontime_text = f"{stats['rate']}%" if stats["rate"] is not None else "—"

    wb = Workbook()

    # ============ 统计底稿（隐藏，供图表引用） ============
    data_ws = wb.active
    data_ws.title = "统计底稿"
    status_rows = [("在研", sum(1 for c in dash.projects if c.status == "在研")),
                   ("暂停", sum(1 for c in dash.projects if c.status == "暂停")),
                   ("已结项", sum(1 for c in dash.projects if c.status == "已结项")),
                   ("已取消", sum(1 for c in dash.projects if c.status == "已取消"))]
    for i, (name, val) in enumerate(status_rows, start=1):
        S.guard_formula(data_ws.cell(row=i, column=1, value=name))
        data_ws.cell(row=i, column=2, value=val)
    todo_rows = [("逾期", int(k.get("todo_overdue", 0) or 0)),
                 ("今天", int(k.get("todo_today", 0) or 0)),
                 ("3 天内", int(k.get("todo_soon", 0) or 0)),
                 ("正常", max(0, int(k.get("todo", 0) or 0)
                              - int(k.get("todo_overdue", 0) or 0)
                              - int(k.get("todo_today", 0) or 0)
                              - int(k.get("todo_soon", 0) or 0)))]
    for i, (name, val) in enumerate(todo_rows, start=9):
        S.guard_formula(data_ws.cell(row=i, column=1, value=name))
        data_ws.cell(row=i, column=2, value=val)
    monthly = _monthly_ships(ships, today)
    data_ws.cell(row=15, column=1, value="月份")
    data_ws.cell(row=15, column=2, value="发货单数")
    data_ws.cell(row=15, column=3, value="准时率%")
    for i, (m, n, rate) in enumerate(monthly, start=16):
        S.guard_formula(data_ws.cell(row=i, column=1, value=m))
        data_ws.cell(row=i, column=2, value=n)
        data_ws.cell(row=i, column=3, value=rate if rate is not None else 0)

    # ============ 总览 ============
    ws = wb.create_sheet("总览", 0)
    ws.sheet_view.showGridLines = False
    row = S.title_band(ws, f"PMWorkbench 项目{period}",
                       f"统计区间：{start.isoformat()} ~ {end.isoformat()}    "
                       f"生成时间：{datetime.now():%Y-%m-%d %H:%M}    "
                       f"数据来源：本机 PMWorkbench", last_col=12)
    row = S.section(ws, row, "关键指标", 12)
    row = S.kpi_cards(ws, row, [
        ("在研项目", str(len(open_cards)), "含已逾期", S.PRIMARY),
        ("逾期项目", str(k.get("overdue", 0)), "需当周处理", S.BAD if k.get("overdue") else S.OK),
        ("未完成节点", str(k.get("milestones_open", 0)), "全部项目", S.ACCENT),
        ("必办事项", str(k.get("todo", 0)), f"逾期 {k.get('todo_overdue', 0)}", S.WARN),
        ("待发运", str(k.get("ship_pending", 0)), "发货台账", S.ACCENT),
        ("准时率", ontime_text, f"{stats['counted']} 单可统计", S.OK),
    ], cols_per_card=2, cards_per_row=6)

    row = S.section(ws, row, "风险项目 TOP 10", 12,
                    note="健康度 = 100 − 逾期/阻塞扣分")
    risk_rows = []
    for c in sorted(open_cards, key=lambda c: health_score(c)[0])[:10]:
        score, label, _ = health_score(c)
        left = "" if c.days_left is None else (
            f"逾期 {abs(c.days_left)} 天" if c.days_left < 0 else f"剩 {c.days_left} 天")
        risk_rows.append([c.name, c.oem, c.milestone, c.plan_date, left,
                          f"{score} {label}"])
    row = S.table(ws, row, ["项目", "客户", "下一节点", "计划日期", "剩余", "健康度"],
                  risk_rows, widths=[26, 12, 18, 12, 12, 12],
                  status_col=6, wrap_cols={1})
    for r in range(row - len(risk_rows), row):
        S.paint_status(ws.cell(row=r, column=5))

    # 图表
    chart_row = row + 2
    chart1 = BarChart()
    chart1.type = "col"
    chart1.style = 10
    chart1.title = "项目状态分布"
    chart1.height, chart1.width = 7.4, 10.6
    chart1.legend = None
    chart1.add_data(Reference(data_ws, min_col=2, min_row=1, max_row=4), titles_from_data=False)
    chart1.set_categories(Reference(data_ws, min_col=1, min_row=1, max_row=4))
    chart1.dataLabels = _labels(val=True)
    chart1.y_axis.title = "数量"
    ws.add_chart(chart1, f"A{chart_row}")

    chart2 = PieChart()
    chart2.title = "待办事项分布"
    chart2.height, chart2.width = 7.4, 10.2
    chart2.add_data(Reference(data_ws, min_col=2, min_row=9, max_row=12), titles_from_data=False)
    chart2.set_categories(Reference(data_ws, min_col=1, min_row=9, max_row=12))
    chart2.dataLabels = _labels(percent=True)
    chart2.legend.position = "b"
    ws.add_chart(chart2, f"H{chart_row}")

    chart3 = BarChart()
    chart3.type = "col"
    chart3.title = "近 6 个月发货单数"
    chart3.height, chart3.width = 7.0, 22.0
    chart3.legend = None
    chart3.add_data(Reference(data_ws, min_col=2, min_row=15, max_row=21), titles_from_data=True)
    chart3.set_categories(Reference(data_ws, min_col=1, min_row=16, max_row=21))
    chart3.dataLabels = _labels(val=True)
    chart3.y_axis.title = "单数"
    ws.add_chart(chart3, f"A{chart_row + 16}")

    S.finish(ws, freeze=None, last_row=False, tab_color=S.PRIMARY)

    # ============ 项目进度 ============
    ws2 = wb.create_sheet("项目进度")
    ws2.sheet_view.showGridLines = False
    row = S.title_band(ws2, "项目进度", f"截至 {today.isoformat()}，共 {len(active)} 个在研项目",
                       last_col=10)
    rows = []
    for idx, c in enumerate(sorted(active, key=lambda c: (c.days_left is None, c.days_left or 0)), start=1):
        score, label, _ = health_score(c)
        left = "" if c.days_left is None else (
            f"逾期 {abs(c.days_left)} 天" if c.days_left < 0 else f"剩 {c.days_left} 天")
        rows.append([idx, c.name, c.oem, c.stage, c.status or "正常",
                     f"{score} {label}", c.milestone, c.plan_date, left,
                     c.blocker or ""])
    row = S.table(ws2, row, ["#", "项目", "客户", "阶段", "状态", "健康度",
                             "下一节点", "计划日期", "剩余", "风险/备注"], rows,
                  widths=[5, 28, 12, 12, 10, 12, 20, 12, 12, 30],
                  status_col=9, wrap_cols={2, 7, 10}, number_cols={1})
    for r in range(row - len(rows), row):
        S.paint_status(ws2.cell(row=r, column=6))
        S.paint_status(ws2.cell(row=r, column=5))
    S.finish(ws2, freeze="A5")

    # ============ 节点计划 ============
    ws3 = wb.create_sheet("节点计划")
    ws3.sheet_view.showGridLines = False
    row = S.title_band(ws3, "节点计划", "未完成节点按计划日期排序；逾期节点标红", last_col=7)
    ms = [m for m in dash.milestones if not m.get("done")]
    ms.sort(key=lambda m: (m.get("plan_date") or "9999", m.get("project") or ""))
    rows = []
    for m in ms:
        d = pdate(m.get("plan_date"))
        left = ""
        days = m.get("days_left")
        if days is not None:
            left = f"逾期 {abs(days)} 天" if days < 0 else (f"剩 {days} 天" if days else "今天")
        rows.append([m.get("project", ""), m.get("name", ""), m.get("plan_date", ""),
                     m.get("deliverables", "") or "", "未完成", left])
    row = S.table(ws3, row, ["项目", "节点", "计划日期", "完成标准/交付物", "状态", "剩余"],
                  rows, widths=[28, 26, 12, 40, 10, 12],
                  status_col=6, wrap_cols={1, 2, 4})
    for r in range(row - len(rows), row):
        S.paint_status(ws3.cell(row=r, column=5), "未完成")
    S.finish(ws3, freeze="A5")

    # ============ 待办清单 ============
    ws4 = wb.create_sheet("待办清单")
    ws4.sheet_view.showGridLines = False
    row = S.title_band(ws4, "待办清单", "按紧急程度排序：逾期 → 今天 → 3 天内 → 正常", last_col=6)
    level_cn = {"overdue": "逾期", "today": "今天", "soon": "3 天内", "normal": "正常"}
    order = {"overdue": 0, "today": 1, "soon": 2, "normal": 3}
    todo = sorted(dash.todo, key=lambda t: (order.get(t.level, 9), t.due or "9999"))
    rows = [[t.kind, t.content, t.project_name, t.due, t.days_left if t.days_left is not None else "",
             level_cn.get(t.level, "")] for t in todo]
    row = S.table(ws4, row, ["类型", "事项", "项目", "截止", "剩余(天)", "紧急度"],
                  rows, widths=[14, 58, 24, 12, 10, 10],
                  status_col=6, wrap_cols={2})
    S.finish(ws4, freeze="A5")

    # ============ 发货明细 ============
    ws5 = wb.create_sheet("发货明细")
    ws5.sheet_view.showGridLines = False
    row = S.title_band(
        ws5, "发货明细",
        f"近 6 个月发货 {sum(n for _m, n, _r in monthly)} 单；"
        f"可统计 {stats['counted']} 单中准时 {stats['ontime']} 单"
        + (f"，准时率 {stats['rate']}%" if stats["rate"] is not None else ""),
        last_col=8)
    rows = []
    for s in ships:
        plan = pdate(s.get("plan_date"))
        act = pdate(s.get("actual_date"))
        if act and plan:
            late = (act - plan).days
            ontime = "准时" if late <= 0 else f"晚 {late} 天"
        elif act:
            ontime = "准时"
        else:
            plan_d = pdate(s.get("plan_date"))
            due = (plan_d - today).days if plan_d else None
            ontime = f"逾期 {(plan_d - today).days * -1} 天" if due is not None and due < 0 else "待发"
        parts = "、".join(
            f"{p.get('part_no', '')}×{p.get('qty', '')}" for p in (s.get("items") or [])) or s.get("part_no", "")
        rows.append([s.get("id", ""), s.get("project", ""), s.get("customer", ""), parts,
                     s.get("plan_date", ""), s.get("actual_date", "") or "—",
                     ontime, s.get("status_label", "")])
    row = S.table(ws5, row, ["单号", "项目", "客户", "零件×数量", "计划发货", "实际发货", "准时情况", "状态"],
                  rows, widths=[18, 24, 14, 40, 12, 12, 12, 10],
                  status_col=7, wrap_cols={4})
    for r in range(row - len(rows), row):
        S.paint_status(ws5.cell(row=r, column=7))
    S.finish(ws5, freeze="A5")

    # ============ 门户事项 ============
    if srm_items:
        ws6 = wb.create_sheet("门户事项")
        ws6.sheet_view.showGridLines = False
        row = S.title_band(ws6, "Valeo 门户事项", f"共 {len(srm_items)} 组事项", last_col=6)
        rows = _flatten_srm(srm_items)
        row = S.table(ws6, row, ["阶段", "事项", "合计", "已完成", "未完成", "最近计划"],
                      rows, widths=[10, 52, 8, 10, 10, 12],
                      wrap_cols={2}, number_cols={3, 4, 5})
        S.finish(ws6, freeze="A5")

    # ============ 说明 ============
    ws7 = wb.create_sheet("数据说明")
    ws7.sheet_view.showGridLines = False
    row = S.title_band(ws7, "数据说明与口径", "数字取自本机 PMWorkbench 数据库，仅供参考", last_col=4)
    notes = [
        ("统计区间", f"{start.isoformat()} ~ {end.isoformat()}"),
        ("在研项目", "未关闭的项目；阶段按模具/立项状态推导"),
        ("逾期项目", "下一未完成节点的计划日期早于今天"),
        ("健康度", "100 分起扣：逾期每多 1 天多扣 3 分（最多 55）、有风险描述扣 15、暂停/阻塞扣 10；≥80 健康、60–79 关注、<60 风险"),
        ("准时率", "仅统计同时有计划发货日和实际发货日的批次；实际 ≤ 计划为准时"),
        ("待办口径", "逾期节点、待发货、待补资料三类合并"),
        ("免责", "报表自动生成，重要决策请结合现场情况复核"),
    ]
    r = row
    for k1, v1 in notes:
        S.guard_formula(ws7.cell(row=r, column=1, value=k1))
        ws7.cell(row=r, column=1).font = S.font(10, True, S.PRIMARY)
        ws7.cell(row=r, column=1).fill = S.fill(S.LIGHT)
        ws7.cell(row=r, column=1).border = S.BORDER
        ws7.merge_cells(start_row=r, start_column=2, end_row=r, end_column=4)
        c = ws7.cell(row=r, column=2, value=v1)
        S.guard_formula(c)
        c.font = S.font(9.5)
        c.alignment = S.left(True)
        c.border = S.BORDER
        ws7.row_dimensions[r].height = 34
        r += 1
    ws7.column_dimensions["A"].width = 14
    for col in "BCD":
        ws7.column_dimensions[col].width = 30

    # 隐藏统计底稿，避免干扰阅读
    data_ws.sheet_state = "hidden"
    wb.active = 0
    return wb


def write_report(projects: list[Project], ships: list[dict], root: Path,
                 period: str = "周报", today: date | None = None,
                 srm_items: list[dict] | None = None) -> Path:
    """生成 xlsx 并返回路径（同名覆盖当天文件）。"""
    today = today or date.today()
    wb = build_report(projects, ships, root, period, today, srm_items)
    out_dir = Path(root) / OUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    label = "项目周报" if period == "周报" else "项目月报"
    path = out_dir / f"{label}_{today.isoformat()}.xlsx"
    wb.save(path)
    return path
