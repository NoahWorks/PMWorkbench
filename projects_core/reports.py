"""模板管理与生成文件归档。

模板目录：<数据根>/_模板/
  首次使用时从软件内置（assets/templates）释放；之后只在缺失时补，不覆盖——
  用户可以直接替换成公司最新模板，软件升级也不会动它。

归档规则（项目不再有文件夹，各模块用自己的子目录）：
    <数据根>/_生成文件/
        CPK-PPK/      CPK / PPK 报告
        收货单/       收货单 PDF
        其他模块/     以后新增的模块各自一个子目录
  文件名里带零件号和项目名，重名自动加序号，不覆盖。
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path

from .archiver import Archiver
from .database import ProjectDatabase
from .models import Project
from .taxonomy import FOLDER_MAP, safe_name

ASSETS = Path(__file__).resolve().parents[1] / "assets" / "templates"
TPL_ROOT = "_模板"
CPK_TEMPLATES = (
    "CPK1_template.xlsx", "PPK100_template.xlsx", "PPK125_template.xlsx",
    "CPKMAX_template.xlsx", "CPKmin_template.xlsx", "PPK100max_template.xlsx",
    "PPK100min_template.xlsx", "PPK125max_template.xlsx", "PPK125min_template.xlsx")
DN_TEMPLATE = "valeo_delivery_note.xlsx"
GEN_ROOT = "_生成文件"
#: 分类码 → 生成文件子目录名
GEN_DIRS = {"cpk": "CPK-PPK", "shipment": "收货单"}


class ReportArchiver:
    def __init__(self, db: ProjectDatabase, archiver: Archiver, root: Path):
        self.db, self.archiver = db, archiver
        self.root = Path(root)

    # ---------- 模板 ----------
    def ensure_templates(self) -> Path:
        """保证模板齐全，返回模板根目录。已存在的文件一律不动。"""
        tpl_root = self.root / TPL_ROOT
        self._release(ASSETS / "cpk", tpl_root / "cpk", CPK_TEMPLATES)
        self._release(ASSETS, tpl_root, (DN_TEMPLATE,))
        return tpl_root

    @staticmethod
    def _release(src_dir: Path, dst_dir: Path, names) -> list[str]:
        dst_dir.mkdir(parents=True, exist_ok=True)
        done = []
        for name in names:
            dst = dst_dir / name
            if dst.exists() or not (src_dir / name).exists():
                continue
            shutil.copyfile(src_dir / name, dst)
            dst.chmod(0o644)            # 用户可读可替换
            done.append(name)
        return done

    @property
    def cpk_tpl_dir(self) -> Path:
        return self.root / TPL_ROOT / "cpk"

    @property
    def delivery_template(self) -> Path:
        return self.root / TPL_ROOT / DN_TEMPLATE

    # ---------- 归档 ----------
    def gen_dir(self, code: str) -> Path:
        """某模块的生成文件目录，如 <数据根>/_生成文件/CPK-PPK。"""
        name = GEN_DIRS.get(code) or FOLDER_MAP.get(code, code).split("/")[-1]
        d = self.root / GEN_ROOT / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    def archive(self, src: Path, part_no: str, code: str,
                meta: dict | None = None) -> tuple[Path, Project | None]:
        """把生成好的文件放进模块自己的目录；返回 (最终路径, 所属项目或 None)。

        src 是临时工作目录里的文件，这里复制过去；重名自动加序号，不覆盖。
        meta 非空时在旁边写一份同名 .meta.json（如 CPK 的能力值），历史列表
        据此显示结果；meta.json 与文件同名同前缀，删除报告时可一并清理。
        """
        src = Path(src)
        pn = (part_no or "").strip()
        project = self.db.find_part_owner(pn) if pn else None
        dest_dir = self.gen_dir(code)
        if pn:                       # 按零件号分文件夹，同一零件的报告集中放
            dest_dir = dest_dir / safe_name(pn, 60)
            dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / safe_name(src.name, 120)
        i = 2
        while dest.exists():
            dest = dest_dir / f"{dest.stem} ({i}){dest.suffix}"
            i += 1
        shutil.copy2(src, dest)
        if meta:
            try:
                side = dest.with_suffix(dest.suffix + ".meta.json")
                side.write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                encoding="utf-8")
            except OSError:
                pass          # 附注写不进去不影响报告本身
        return dest, project

    def history(self, code: str, limit: int = 200) -> list[dict]:
        """某模块目录下的历史生成文件，按修改时间倒序。"""
        folder = self.gen_dir(code)
        out = []
        for f in (folder.rglob("*") if folder.is_dir() else []):
            if not f.is_file():
                continue
            st = f.stat()
            try:
                rel = f.relative_to(folder)
                owner = rel.parts[0] if len(rel.parts) > 1 else ""
            except ValueError:
                owner = ""
            meta = {}
            side = f.with_suffix(f.suffix + ".meta.json")
            if side.is_file():
                try:
                    meta = json.loads(side.read_text(encoding="utf-8-sig"))
                    if not isinstance(meta, dict):
                        meta = {}
                except (OSError, ValueError):
                    meta = {}
            out.append({"name": f.name, "owner": owner, "size": st.st_size,
                        "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                        "path": str(f), "project_id": None, "archived": True,
                        "meta": meta,
                        "cpk": meta.get("cpk"), "ppk": meta.get("ppk"),
                        "report": meta.get("report", ""), "char": meta.get("char", "")})
        out.sort(key=lambda x: x["mtime"], reverse=True)
        return out[:limit]
