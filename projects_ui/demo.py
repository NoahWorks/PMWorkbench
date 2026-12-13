"""演示数据（虚拟项目，供开发阶段查看效果）。结构与真实数据完全一致。"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from projects_core.archiver import Archiver
from projects_core.database import ProjectDatabase
from projects_core.history import History
from projects_core.models import Milestone, NoteItem, Part
from projects_core.shipping import ShipStore

_DEMO = [
    dict(name="SVW CMP Link Rod", project_no="P2026-001", code="CMP", oem="SVW",
         customer="法雷奥", plant="Valeo Issoire", status="在研",
         parts=[Part("WDB6895", "主连杆", "120mm"), Part("WDB6898", "从连杆", "98mm")],
         milestones=[Milestone("DFM 评审", -30, "模具方案已确认", True), Milestone("T0 试模", 10),
                     Milestone("OTS 工装样件", -2), Milestone("PPAP/PSW 提交", 45),
                     Milestone("SOP 量产", 90)],
         mold_supplier="宁波精模", keywords="连杆 冲压", notes="T0 试模计划 12 月中，关注模具交期。"),
    dict(name="X82 仪表盘装饰条", project_no="P2026-002", code="X82", oem="Renault",
         customer="法雷奥", plant="温岭法雷奥", status="样件",
         parts=[Part("X82-D01", "装饰条", "310mm")],
         milestones=[Milestone("FOT 首次送样", 6), Milestone("SOP 量产", 120)],
         mold_supplier="台州模具", mold_po="有", keywords="内饰 装饰条 PP",
         notes="表面纹理需客户确认。"),
    dict(name="门板总成", project_no="P2026-003", oem="VW", customer="大众",
         plant="Valeo Issoire", status="量产",
         parts=[Part("WDB7000", "门板总成", "—")],
         milestones=[Milestone("OTS 工装样件", -150, "", True), Milestone("PPAP/PSW 提交", -100, "", True),
                     Milestone("SOP 量产", -60, "", True)],
         mold_supplier="宁波精模", mold_po="有", mold_isr="2026-10-18", mold_cbd="有",
         notes="已 SOP，模具归档。"),
    dict(name="进气歧管", project_no="P2026-004", code="E10", oem="Stellantis",
         customer="法雷奥", plant="Valeo Issoire", status="在研",
         parts=[Part("E10-M01", "进气歧管", "—")],
         milestones=[Milestone("T0 试模", -9), Milestone("OTS 工装样件", 30)],
         mold_supplier="嘉兴模塑", keywords="进气 歧管 尼龙", notes="尼龙原料供应延迟，T1 推迟两周。"),
]

def fill_demo_data(root: Path) -> None:
    """生成演示数据：4 个项目（含备注）+ 4 条发货记录。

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
        ("SVW CMP Link Rod", "domestic", "温岭法雷奥", "顺丰", -3, "",
         [("WDB6895", "主连杆", 20, "件"), ("WDB6898", "从连杆", 20, "件")]),
        ("SVW CMP Link Rod", "overseas", "Valeo Issoire", "DHL", 5, "",
         [("WDB6895", "主连杆", 6, "件")]),
        ("X82 仪表盘装饰条", "domestic", "温岭法雷奥", "顺丰", 12, "",
         [("X82-D01", "装饰条", 30, "件")]),
        ("门板总成", "overseas", "Valeo Issoire", "海运", -20, str(today - timedelta(days=18)),
         [("WDB7000", "门板总成", 200, "件")]),
    ]
    for project, dest, customer, carrier, plan, actual, items in rows:
        ships.upsert({
            "project": project, "dest_type": dest, "customer": customer,
            "carrier": carrier, "plan_date": str(today + timedelta(days=plan)),
            "actual_date": actual,
            "items": [{"part_no": a, "part_name": b, "qty": c, "unit": d} for a, b, c, d in items]})
    db.close()
