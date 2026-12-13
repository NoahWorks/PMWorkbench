"""项目服务：创建项目、更新元数据。

项目不再有独立文件夹：项目信息只存数据库。生成的文件（CPK 报告、收货单等）
由各模块写入数据根目录下自己的子目录（见 reports.py）。
"""

from __future__ import annotations

from pathlib import Path

from .database import ProjectDatabase
from .models import Milestone, Part, Project


class Archiver:
    def __init__(self, db: ProjectDatabase, root: Path):
        self.db = db
        self.root = Path(root)

    # ---------- 项目 ----------

    def create_project(self, name: str, *, project_no: str = "", code: str = "",
                       oem: str = "", plant: str = "", customer: str = "",
                       status: str = "在研", start_date: str = "", keywords: str = "",
                       notes: str = "", parts: list[Part] | None = None,
                       milestones: list[Milestone] | None = None,
                       mold_supplier: str = "", mold_po: str = "",
                       mold_isr: str = "", mold_cbd: str = "",
                       annual_qty: str = "", contact: str = "") -> Project:
        """创建项目：只写数据库，不建文件夹。

        规则：项目名必填；零件号全局唯一。
        """
        name = (name or "").strip()
        if not name:
            raise ValueError("项目名称不能为空")
        seen: set[str] = set()
        for p in parts or []:
            no = (p.part_no or "").strip()
            if no:
                if no in seen:
                    raise ValueError(f"零件号 {no} 在本次填写中重复")
                seen.add(no)
                owner = self.db.find_part_owner(no)
                if owner:
                    raise ValueError(f"零件号 {no} 已被项目「{owner.name}」占用")

        project = Project(
            project_no=project_no.strip(), name=name, code=code.strip(),
            oem=oem.strip(), plant=plant.strip(), customer=customer.strip(),
            status=status or "在研", start_date=start_date.strip(),
            keywords=keywords.strip(), notes=notes.strip(),
            folder_rel_path="",
            parts=list(parts or []), milestones=list(milestones or []),
            mold_supplier=mold_supplier, mold_po=mold_po.strip(),
            mold_isr=mold_isr.strip(), mold_cbd=mold_cbd.strip(),
            annual_qty=annual_qty.strip(), contact=contact.strip())
        return self.db.upsert_project(project)

    def update_metadata(self, project: Project, **fields) -> Project:
        """更新元数据：先写 project.json（实体），再刷新索引。

        支持的 fields 与 Project 字段同名；parts / milestones 传 list。
        """
        if "parts" in fields and fields["parts"] is not None:
            new_parts = list(fields["parts"])
            seen: set[str] = set()
            for p in new_parts:
                no = (p.part_no or "").strip()
                if no:
                    if no in seen:
                        raise ValueError(f"零件号 {no} 在本次填写中重复")
                    seen.add(no)
                    owner = self.db.find_part_owner(no, exclude_id=project.id)
                    if owner:
                        raise ValueError(f"零件号 {no} 已被项目「{owner.name}」占用")
            project.parts = new_parts
        if "milestones" in fields and fields["milestones"] is not None:
            project.milestones = list(fields["milestones"])
        if "note_items" in fields and fields["note_items"] is not None:
            project.note_items = list(fields["note_items"])
        if "mold_fee_ratios" in fields and fields["mold_fee_ratios"] is not None:
            project.mold_fee_ratios = [str(x).strip() for x in fields["mold_fee_ratios"]
                                       if str(x).strip()]
        for key in ("project_no", "name", "code", "oem", "plant", "customer", "status",
                    "start_date", "keywords", "notes", "mold_supplier", "mold_po",
                    "mold_isr", "mold_cbd", "annual_qty", "contact"):
            if key in fields and fields[key] is not None:
                setattr(project, key, str(fields[key]).strip())
        return self.db.upsert_project(project)
