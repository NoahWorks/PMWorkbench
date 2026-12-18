"""数据模型：纯 dataclass，不依赖数据库与 UI。

项目字段对齐 Web 版 ValeoWorkbench（proj_store.create 的 payload），
并保留桌面版新增的 project_no（内部编号）。
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict

# 项目状态（Web 版 v8.1 定义）
PROJECT_STATUSES = ["在研", "样件", "已认可", "量产", "暂停", "已取消"]
# 四个主节点前缀（时间线倒计时用）
KEY_MILESTONES = ["FOT", "OTS", "PPAP", "SOP"]


def _text(value) -> str:
    """标量转文本；列表/字典等非标量按空处理，不能 str() 成垃圾文本存回去。"""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _list(value) -> list:
    """清单字段只认 list/tuple；字符串/字典不能被逐字/逐键拆开当清单。"""
    return list(value) if isinstance(value, (list, tuple)) else []


@dataclass
class Part:
    part_no: str = ""      # 零件号（全局唯一）
    part_name: str = ""    # 零件名称
    part_size: str = ""    # 零件尺寸
    material: str = ""     # 材料（如 PA66-GF30）
    mold: str = ""         # 模具信息（模具号 / 开发商 / 穴数等，自由文本）

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Part":
        return cls(part_no=_text(d.get("part_no")),
                   part_name=_text(d.get("part_name")),
                   part_size=_text(d.get("part_size")),
                   material=_text(d.get("material")),
                   mold=_text(d.get("mold")))


@dataclass
class Milestone:
    name: str = ""
    date: str = ""         # YYYY-MM-DD
    note: str = ""
    done: bool = False     # 已完成：不再计入倒计时 / 逾期（老数据无此字段 → 默认 False）
    deliverables: str = ""  # 完成判定标准/交付物（O13）：这个节点凭什么算完成

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Milestone":
        return cls(name=_text(d.get("name")) or _text(d.get("node")),
                   date=_text(d.get("date")),
                   note=_text(d.get("note")),
                   done=_truthy(d.get("done", False)),
                   deliverables=_text(d.get("deliverables")))


@dataclass
class NoteItem:
    """一条备注。按天分条：同一天的内容合并成一条，带图片路径列表。"""

    date: str = ""          # YYYY-MM-DD
    text: str = ""
    images: list[str] = field(default_factory=list)   # 相对数据根目录
    updated_at: str = ""    # YYYY-MM-DD HH:MM

    def to_dict(self) -> dict:
        return {"date": self.date, "text": self.text,
                "images": list(self.images), "updated_at": self.updated_at}

    @classmethod
    def from_dict(cls, d: dict) -> "NoteItem":
        return cls(date=_text(d.get("date")),
                   text=_text(d.get("text")),
                   images=[_text(x) for x in _list(d.get("images")) if _text(x).strip()],
                   updated_at=_text(d.get("updated_at")))


def _truthy(v) -> bool:
    """兼容 True / 1 / "true" / "1" / "是" / "已完成"。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    return str(v).strip().lower() in ("true", "1", "是", "y", "yes", "已完成", "完成", "done")


@dataclass
class Project:
    """一个项目 = 根目录下的一个文件夹。folder_rel_path 是唯一锚点。"""

    id: int | None = None
    project_no: str = ""          # 内部编号，如 P2026-001
    name: str = ""                # 项目名（必填）
    code: str = ""                # 客户项目代号，如 CMP / X82 / E10
    oem: str = ""                 # 终端主机厂 Stellantis / Renault / VW...
    plant: str = ""               # 发货工厂，如 示例一厂 / 海外仓
    status: str = "在研"          # 在研 / 样件 / 量产 / 暂停 / 已取消 / 未登记
    customer: str = ""            # 客户
    start_date: str = ""
    keywords: str = ""
    notes: str = ""
    folder_rel_path: str = ""
    created_at: str = ""
    updated_at: str = ""
    parts: list[Part] = field(default_factory=list)
    milestones: list[Milestone] = field(default_factory=list)
    mold_supplier: str = ""       # 模具开发商（一行一个）
    mold_po: str = ""             # 模具 PO
    mold_isr: str = ""            # 模具 ISR 认可
    mold_cbd: str = ""            # 模具 CBD
    mold_fee_ratios: list[str] = field(default_factory=list)   # 模具费用比例，一行一个
    annual_qty: str = ""          # 年用量（件/年）
    note_items: list[NoteItem] = field(default_factory=list)   # 按天分条的备注（新）
    contact: str = ""             # Valeo 侧联系人
    # 由查询填充，非持久化
    file_count: int = 0
    total_size: int = 0

    @property
    def display_name(self) -> str:
        return self.name or self.project_no or self.folder_rel_path

    @property
    def part_nos(self) -> list[str]:
        return [p.part_no for p in self.parts if p.part_no]

    @property
    def to_meta(self) -> dict:
        """序列化为 project.json 内容。"""
        return {
            "project_no": self.project_no, "name": self.name, "code": self.code,
            "oem": self.oem, "plant": self.plant, "status": self.status,
            "customer": self.customer, "start_date": self.start_date,
            "keywords": self.keywords, "notes": self.notes,
            "parts": [p.to_dict() for p in self.parts],
            "milestones": [m.to_dict() for m in self.milestones],
            "mold_supplier": self.mold_supplier, "mold_po": self.mold_po,
            "mold_isr": self.mold_isr, "mold_cbd": self.mold_cbd,
            "mold_fee_ratios": list(self.mold_fee_ratios),
            "annual_qty": self.annual_qty, "contact": self.contact,
            "note_items": [n.to_dict() for n in self.note_items],
        }

    @classmethod
    def from_meta(cls, folder_rel_path: str, meta: dict) -> "Project":
        if not isinstance(meta, dict):
            meta = {}

        def s(key: str) -> str:
            return _text(meta.get(key)).strip()

        raw_status = s("status")
        return cls(
            project_no=s("project_no"), name=s("name"), code=s("code"),
            oem=s("oem"), plant=s("plant"),
            status=raw_status or "未登记",
            customer=s("customer"), start_date=s("start_date"),
            keywords=s("keywords"), notes=s("notes"),
            folder_rel_path=_text(folder_rel_path) or _text(meta.get("folder_rel_path")),
            parts=[Part.from_dict(x) for x in _list(meta.get("parts")) if isinstance(x, dict)],
            milestones=[Milestone.from_dict(x) for x in _list(meta.get("milestones")) if isinstance(x, dict)],
            note_items=[NoteItem.from_dict(x) for x in _list(meta.get("note_items")) if isinstance(x, dict)],
            mold_supplier=s("mold_supplier"), mold_po=s("mold_po"),
            mold_isr=s("mold_isr"), mold_cbd=s("mold_cbd"),
            mold_fee_ratios=[_text(x).strip() for x in _list(meta.get("mold_fee_ratios"))
                             if _text(x).strip()],
            annual_qty=s("annual_qty"), contact=s("contact"),
        )


@dataclass
class FileEntry:
    """项目文件夹内的一个文件。"""

    id: int | None = None
    project_id: int | None = None
    rel_path: str = ""            # 相对项目文件夹的路径
    filename: str = ""
    size: int = 0
    mtime: str = ""               # ISO 格式
    category: str = ""            # 分类码（drawing / bom / pfmea ...）
    folder: str = ""              # 分类文件夹名（1.1 图纸 / 3.1 PPAP/3.1.1 PFMEA ...）
    project: Project | None = field(default=None, repr=False)
