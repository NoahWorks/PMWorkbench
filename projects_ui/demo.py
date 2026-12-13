"""演示数据（虚构项目，供首次安装或试用时查看界面效果）。

所有名称、零件号、客户、供应商都是编造的示例，不对应任何真实项目或公司；
真实数据只存在用户自己的数据目录里。
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from projects_core.archiver import Archiver
from projects_core.database import ProjectDatabase
from projects_core.history import History
from projects_core.models import Milestone, NoteItem, Part
from projects_core.shipping import ShipStore

_DEMO = [
    dict(name="星海 A1 连杆总成", project_no="DEMO-2026-001", code="A1",
         oem="星海汽车", customer="示例客户甲", plant="示例一厂", status="在研",
         parts=[Part("P-1001", "主连杆", "120mm"), Part("P-1002", "从连杆", "98mm")],
         milestones=[Milestone("方案评审", -30, "方案已确认", True),
                     Milestone("T0 试模", 10),
                     Milestone("工装样件", -2),
                     Milestone("PPAP 提交", 45),
                     Milestone("SOP 量产", 90)],
         mold_supplier="示例模具一厂", keywords="连杆 冲压",
         notes="演示数据：T0 试模计划 12 月，关注模具交期。"),
    dict(name="云帆 B2 装饰条", project_no="DEMO-2026-002", code="B2",
         oem="云帆汽车", customer="示例客户乙", plant="示例二厂", status="样件",
         parts=[Part("P-2001", "装饰条", "310mm")],
         milestones=[Milestone("首次送样", 6), Milestone("SOP 量产", 120)],
         mold_supplier="示例模具二厂", mold_po="有", keywords="内饰 装饰条 PP",
         notes="演示数据：表面纹理需客户确认。"),
    dict(name="远航 C3 门板总成", project_no="DEMO-2026-003", oem="远航集团",
         customer="示例客户丙", plant="示例一厂", status="量产",
         parts=[Part("P-3001", "门板总成", "—")],
         milestones=[Milestone("工装样件", -150, "", True),
                     Milestone("PPAP 提交", -100, "", True),
                     Milestone("SOP 量产", -60, "", True)],
         mold_supplier="示例模具一厂", mold_po="有", mold_isr="2026-10-18", mold_cbd="有",
         notes="演示数据：已量产，模具归档。"),
    dict(name="极星 D4 进气歧管", project_no="DEMO-2026-004", code="D4",
         oem="极星动力", customer="示例客户甲", plant="示例二厂", status="在研",
         parts=[Part("P-4001", "进气歧管", "—")],
         milestones=[Milestone("T0 试模", -9), Milestone("工装样件", 30)],
         mold_supplier="示例模具三厂", keywords="进气 歧管 尼龙",
         notes="演示数据：原料供应延迟，T1 推迟两周。"),
]


def fill_demo_data(root: Path) -> None:
    """生成演示数据：4 个虚构项目（含节点）+ 4 条发货记录。

    项目只存数据库，不再建文件夹，所以不生成示例文件。
    数据库里已有项目时整段跳过，重复点击不会报「零件号已被占用」。
    """
    db = ProjectDatabase(root)
    try:
        if db.conn.execute("SELECT COUNT(*) AS n FROM projects").fetchone()["n"]:
            return
        arch = Archiver(db, root)
        today = date.today()
        for spec in _DEMO:
            ms = [Milestone(m.name, str(today + timedelta(days=m.date)), m.note, m.done)
                  for m in spec["milestones"]]
            p = arch.create_project(
                spec["name"], project_no=spec["project_no"], code=spec.get("code", ""),
                oem=spec.get("oem", ""), customer=spec["customer"], plant=spec["plant"],
                status=spec["status"], start_date=str(today - timedelta(days=120)),
                parts=spec["parts"], milestones=ms, mold_supplier=spec["mold_supplier"],
                mold_po=spec.get("mold_po", ""), mold_isr=spec.get("mold_isr", ""),
                mold_cbd=spec.get("mold_cbd", ""), keywords=spec.get("keywords", ""),
                notes=spec.get("notes", ""))
            arch.update_metadata(p, note_items=[
                NoteItem(date=str(today - timedelta(days=2)), text="演示备注：客户提供图纸已确认。",
                         images=[], updated_at="")])
    finally:
        db.close()

    ships = ShipStore(root / "发货台账.json", History(root / "history.json"))
    rows = [
        ("星海 A1 连杆总成", "domestic", "示例一厂", "顺丰", -3, "",
         [("P-1001", "主连杆", 20, "件"), ("P-1002", "从连杆", 20, "件")]),
        ("星海 A1 连杆总成", "overseas", "示例海外仓", "DHL", 5, "",
         [("P-1001", "主连杆", 6, "件")]),
        ("云帆 B2 装饰条", "domestic", "示例二厂", "顺丰", 12, "",
         [("P-2001", "装饰条", 30, "件")]),
        ("远航 C3 门板总成", "overseas", "示例海外仓", "海运", -20, str(today - timedelta(days=18)),
         [("P-3001", "门板总成", 200, "件")]),
    ]
    for project, dest, customer, carrier, plan, actual, items in rows:
        ships.upsert({
            "project": project, "dest_type": dest, "customer": customer,
            "carrier": carrier, "plan_date": str(today + timedelta(days=plan)),
            "actual_date": actual,
            "items": [{"part_no": a, "part_name": b, "qty": c, "unit": d} for a, b, c, d in items]})
    db.close()
