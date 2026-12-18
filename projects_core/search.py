"""搜索服务：项目资料（名称 / 代号 / 客户 / 零件号……）+ 文件名 全文检索。

项目库的搜索框同时查两样东西：
  1. 项目自身的资料——决定项目排在前面；
  2. 项目里的文件名——命中的项目排在后面，并记下命中了哪些文件（界面上展示、在文件树里标出）。
旧项目往往没有填任何资料，只能靠文件夹名和文件名找到，所以第 2 项不能少。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .database import ProjectDatabase
from .models import FileEntry, Project
from .tokenize import build_match_expr


@dataclass
class FileHits:
    """某个项目里被搜中的文件。"""
    count: int = 0
    paths: list[str] = field(default_factory=list)      # 命中文件的相对路径（有上限），供文件树标出
    samples: list[str] = field(default_factory=list)    # 前几个文件名，供卡片展示


class SearchService:
    #: 每个项目最多记下多少个命中文件的路径（只为在文件树里标出来，不必全记）
    MAX_PATHS = 500
    #: 最多保留多少个项目的命中记录，避免宽泛查询把内存/界面拖垮
    MAX_HIT_PROJECTS = 500
    #: 卡片上展示几个文件名
    SAMPLES = 3

    def __init__(self, db: ProjectDatabase):
        self.db = db

    def search_projects(self, query: str, status: str = "", customer: str = "") -> list[Project]:
        """按关键词搜项目；空查询返回全部。status/customer 为精确过滤。"""
        return self.search_with_files(query, status, customer)[0]

    def search_with_files(self, query: str, status: str = "", customer: str = ""
                          ) -> tuple[list[Project], dict[int, FileHits]]:
        """搜项目，同时查项目里的文件名。

        返回 (项目列表, {项目 id: 命中的文件})。资料命中的项目在前（按相关度），
        只在文件名上命中的项目在后（按命中文件数从多到少）。
        """
        expr = build_match_expr(query)
        if not expr and (query or "").strip():
            return [], {}                     # 纯标点等无有效词的查询：空结果，不是全部
        if expr:
            projects = self.db.search_projects_fts(expr)
        else:
            projects = self.db.list_projects()
        if status:
            projects = [p for p in projects if p.status == status]
        if customer:
            projects = [p for p in projects if p.customer == customer]

        hits: dict[int, FileHits] = {}
        if expr:
            known = {p.id for p in projects}
            extra: dict[int, Project] = {}
            rejected: set[int] = set()        # 不存在/被过滤/超上限的项目，不留 hits
            file_rows = self.db.search_file_rows(expr)
            # 只在文件名上命中的项目先批量取回（旧版逐个 get_project 是 N+1）；
            # 下面的判定仍按文件行原顺序逐条进行，上限/过滤的取舍与旧版一致。
            extra_ids = list(dict.fromkeys(
                r["project_id"] for r in file_rows if r["project_id"] not in known))
            prefetched = self._get_projects(extra_ids)
            for r in file_rows:
                pid = r["project_id"]
                if pid in rejected:
                    continue
                if pid not in known and pid not in extra:
                    p = prefetched.get(pid)
                    if p is None or (status and p.status != status) \
                            or (customer and p.customer != customer):
                        rejected.add(pid)
                        continue
                    if pid not in hits and len(hits) >= self.MAX_HIT_PROJECTS:
                        rejected.add(pid)
                        continue
                    extra[pid] = p
                if pid not in hits and len(hits) >= self.MAX_HIT_PROJECTS:
                    continue                  # hits 项目总数有上限
                h = hits.setdefault(pid, FileHits())
                h.count += 1
                if len(h.paths) < self.MAX_PATHS:
                    h.paths.append(r["rel_path"])
                if len(h.samples) < self.SAMPLES:
                    h.samples.append(r["filename"])
            projects += sorted(extra.values(), key=lambda p: -hits[p.id].count)
        return projects, hits

    def _get_projects(self, project_ids: list[int]) -> dict[int, Project]:
        """批量取项目；数据源没有批量接口时退回逐个取（保持鸭子类型兼容）。"""
        if not project_ids:
            return {}
        batch = getattr(self.db, "get_projects", None)
        if callable(batch):
            return batch(project_ids)
        out = {}
        for pid in project_ids:
            p = self.db.get_project(pid)
            if p is not None:
                out[pid] = p
        return out

    def search_files(self, query: str) -> list[FileEntry]:
        """按文件名搜文件（附所属项目）。"""
        expr = build_match_expr(query)
        if not expr:
            return []
        return self.db.search_files_fts(expr)
