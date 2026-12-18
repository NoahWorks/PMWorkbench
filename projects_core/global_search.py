"""跨模块全局搜索：只读聚合、相关度排序与页面定位。

服务层不依赖 Qt，也不读取网络。各数据源由外壳按需注入；某个来源读取失败时，
错误放入 ``last_errors``，其余来源照常返回。定位数据均为可序列化的简单值。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from typing import Iterable

from .dashboard import build_dashboard
from .errtext import explain

TARGETS = frozenset({"projects", "srm", "molds", "shipping", "cpk", "timeline"})

KIND_LABELS = {
    "project": "项目",
    "part": "项目零件",
    "srm_part": "门户零件",
    "srm_item": "门户事项",
    "mold": "模具",
    "shipping": "发货",
    "cpk": "CPK 报告",
    "todo_manual": "手动待办",
    "todo_auto": "自动待办",
}

_ITEM_STATUS = {
    "APPROVED": "已批准",
    "OPEN": "未提交",
    "SUBMITTED": "待批准",
    "REJECTED": "已退回",
    "not_applicable": "不适用",
    "pending": "未开始",
}


@dataclass(frozen=True, slots=True)
class SearchResult:
    """一条可跳转结果；``location`` 由外壳传给对应页面的定位方法。"""

    kind: str
    title: str
    subtitle: str
    target: str
    location: dict
    score: float = 0.0

    @property
    def type_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "type": self.type_label,
            "title": self.title,
            "subtitle": self.subtitle,
            "target": self.target,
            "location": dict(self.location),
            "score": self.score,
        }


@dataclass(slots=True)
class _Candidate:
    result: SearchResult
    # 字段在 add 时就归一化好（_norm 结果），评分时不再重复归一化；
    # haystack 是全部字段的拼接，供「所有词都命中」先做一次快速淘汰。
    fields: tuple[tuple[str, float], ...]
    haystack: str = ""
    title_norm: str = ""
    part_no_norm: str = ""


@dataclass(slots=True)
class _CandidateSet:
    values: list[_Candidate] = field(default_factory=list)

    def add(self, result: SearchResult, fields: Iterable[tuple[object, float]]) -> None:
        if result.target not in TARGETS:
            raise ValueError(f"未知跳转目标：{result.target}")
        clean = []
        texts = []
        for value, weight in fields:
            # 只归一化一次（旧版 _text 还要算两遍）；字符串直达缓存
            text = _norm_text(value) if isinstance(value, str) else _norm(value)
            if text:
                clean.append((text, weight))
                texts.append(text)
        title_norm = _norm(result.title)
        if not clean:
            clean = [(title_norm, 1.0)] if title_norm else []
            texts = [title_norm] if title_norm else []
        part_no_norm = _norm(result.location.get("part_no", "")) \
            if result.kind in ("part", "srm_part") else ""
        self.values.append(_Candidate(
            result, tuple(clean), " ".join(texts), title_norm, part_no_norm))


def _text(value: object) -> str:
    return "" if value is None else str(value).strip()


_WS_RE = re.compile(r"\s+")


@lru_cache(maxsize=8192)
def _norm_text(text: str) -> str:
    # 缓存键是原始字符串：重复字段连 strip 都不用重做
    return _WS_RE.sub(
        " ", unicodedata.normalize("NFKC", text.strip()).casefold()).strip()


def _norm(value: object) -> str:
    """兼容全角零件号、大小写与连续空白；中文保持按字面子串匹配。

    项目名、状态、客户等字段在候选间大量重复，字符串结果带缓存；
    非字符串（数字等）先转文本，语义与旧版一致。
    """
    return _norm_text(value) if isinstance(value, str) else _norm_text(_text(value))


def _join(parts: Iterable[object]) -> str:
    return " · ".join(x for x in (_text(p) for p in parts) if x)


def _terms(query: str) -> list[str]:
    # 纯标点词不参与子串匹配（否则搜「-」会命中一大片）；全为标点时返回空，
    # search() 据此返回空结果。含字母/数字/汉字的词原样保留。
    return [x for x in _norm(query).split(" ")
            if x and any(ch.isalnum() for ch in x)]


def _term_patterns(terms: list[str]) -> list[re.Pattern]:
    """每个关键词的「词首命中」正则只编译一次，全部候选共用。"""
    return [re.compile(r"(?:^|[\s_./\\:：()（）\-—])" + re.escape(term))
            for term in terms]


def _score(candidate: _Candidate, whole: str, terms: list[str],
           patterns: list[re.Pattern]) -> float | None:
    """所有关键词都命中才返回分数；精确、前缀命中优先于普通包含。

    candidate.fields / title_norm / part_no_norm 已在 add 时归一化，
    whole 是调用方算好的整串归一化查询，这里不再重复 _norm。
    """
    fields = candidate.fields
    if not fields:
        return None
    # 先在拼接文本上快速淘汰：词不含空格，字段里有则拼接里必有；
    # 拼接处跨字段的偶然命中只会让它进入下面的逐字段判定，不会误杀。
    haystack = candidate.haystack
    for term in terms:
        if term not in haystack:
            return None
    score = 0.0
    for term, pattern in zip(terms, patterns):
        best = 0.0
        for text, weight in fields:
            if term not in text:
                continue
            if text == term:
                value = 700.0
            elif text.startswith(term):
                value = 430.0
            elif pattern.search(text):
                value = 260.0
            else:
                value = 150.0
            best = max(best, value * weight)
        if best <= 0.0:
            return None
        score += best

    title = candidate.title_norm
    if title == whole:
        score += 320.0
    elif title.startswith(whole):
        score += 170.0
    # 零件号是最常用的定位入口；同分时让项目零件、门户零件排在说明文字命中之前。
    if candidate.result.kind in ("part", "srm_part"):
        part_no = candidate.part_no_norm
        if part_no == terms[0]:
            score += 180.0
        elif part_no.startswith(terms[0]):
            score += 90.0
    return score


_KIND_ORDER = {kind: idx for idx, kind in enumerate(KIND_LABELS)}


def _kind_order(kind: str) -> int:
    return _KIND_ORDER.get(kind, len(KIND_LABELS))


@dataclass(slots=True)
class _SearchContext:
    """单次 search() 内共享的数据源缓存（不挂在服务实例上，天然线程安全）。

    项目列表与发货列表各被两个 provider 用到（项目/自动待办、发货/自动
    待办），只取一次。某数据源取数失败时记下失败状态：第一个用它的
    provider 正常抛错并记入 last_errors，第二个 provider 直接按空结果
    处理，不重复报错、也不把同一故障误报成另一个来源的故障；取数成功
    后 provider 自身的构建失败不影响缓存，另一个 provider 照常工作。
    """

    projects: list | None = None
    projects_failed: bool = False
    ships: list | None = None
    ships_failed: bool = False


class GlobalSearchService:
    """聚合项目、门户、发货、CPK 与待办的只读搜索服务。

    参数均使用现有服务实例，避免搜索另开数据库连接。``today`` 仅用于让自动
    待办在测试中可复现；生产环境默认当天。``limit`` 最大为 200。
    """

    def __init__(self, db=None, *, srm_store=None, ship_store=None,
                 report_archiver=None, todo_store=None, mold_store=None,
                 today: date | None = None):
        self.db = db
        self.srm_store = srm_store
        self.ship_store = ship_store
        self.report_archiver = report_archiver
        self.todo_store = todo_store
        self.mold_store = mold_store
        self.today = today
        self.last_errors: list[str] = []

    def search(self, query: str, limit: int = 60) -> list[SearchResult]:
        """按相关度返回结果；空查询不访问任何数据源并返回空列表。"""
        self.last_errors = []
        terms = _terms(query)
        if not terms:
            return []
        try:
            cap = max(1, min(200, int(limit)))
        except (TypeError, ValueError):
            cap = 60

        ctx = _SearchContext()
        providers = (
            ("项目与零件", lambda: self._projects(ctx)),
            ("Valeo 门户", self._srm),
            ("模具台账", self._molds),
            ("发货台账", lambda: self._shipping(ctx)),
            ("CPK 报告", self._cpk),
            ("手动待办", self._manual_todos),
            ("自动待办", lambda: self._automatic_todos(ctx)),
        )
        # 排序键在命中时就组装好（标题归一化复用候选的），排序不再重复 _norm
        matched: list[tuple[tuple, SearchResult]] = []
        whole = _norm(query)
        patterns = _term_patterns(terms)
        for label, provider in providers:
            try:
                candidates = provider()
                for candidate in candidates.values:
                    score = _score(candidate, whole, terms, patterns)
                    if score is not None:
                        result = SearchResult(
                            kind=candidate.result.kind,
                            title=candidate.result.title,
                            subtitle=candidate.result.subtitle,
                            target=candidate.result.target,
                            location=dict(candidate.result.location),
                            score=score,
                        )
                        matched.append(((
                            -score, _kind_order(result.kind),
                            candidate.title_norm, _norm(result.subtitle),
                            repr(sorted(result.location.items())),
                        ), result))
            except Exception as exc:  # noqa: BLE001  单源故障不拖垮全局搜索
                self.last_errors.append(f"{label}读取失败：{explain(exc)}")

        matched.sort(key=lambda x: x[0])
        return [result for _key, result in matched[:cap]]

    # ---------------------------------------------------------------- 共享取数
    def _cached_projects(self, ctx: _SearchContext) -> list | None:
        """取项目列表（单次 search 内只查一次）；已失败过返回 None 表示静默跳过。"""
        if ctx.projects_failed:
            return None
        if ctx.projects is None:
            try:
                ctx.projects = list(self.db.list_projects())
            except Exception:
                ctx.projects_failed = True
                raise                   # 第一个使用者正常报错并记 last_errors
        return ctx.projects

    def _cached_ships(self, ctx: _SearchContext) -> list | None:
        """取发货列表（单次 search 内只读一次台账）；已失败过返回 None。"""
        if ctx.ships_failed:
            return None
        if ctx.ships is None:
            try:
                ctx.ships = list(self.ship_store.list().get("items", []))
            except Exception:
                ctx.ships_failed = True
                raise
        return ctx.ships

    # ---------------------------------------------------------------- 项目与零件
    def _projects(self, ctx: _SearchContext | None = None) -> _CandidateSet:
        out = _CandidateSet()
        if self.db is None:
            return out
        projects = self._cached_projects(ctx or _SearchContext())
        if projects is None:            # 数据源已在别的 provider 处报过错
            return out
        for project in projects:
            pid = project.id
            part_nos = list(project.part_nos)
            display_name = project.display_name
            out.add(SearchResult(
                "project", display_name,
                _join((project.code, project.customer or project.oem, project.status,
                       "零件 " + " / ".join(part_nos) if part_nos else "")),
                "projects", {"project_id": pid},
            ), (
                (display_name, 1.2), (project.name, 1.15),
                (project.code, 1.15), (project.project_no, 1.1),
                (" ".join(part_nos), 1.05), (project.customer, 0.8),
                (project.oem, 0.8), (project.plant, 0.75), (project.status, 0.6),
                (project.keywords, 0.65), (project.notes, 0.35),
            ))
            for part in project.parts:
                part_no = _text(part.part_no)
                part_name = _text(part.part_name)
                title = _join((part_no, part_name)) or "未命名零件"
                out.add(SearchResult(
                    "part", title,
                    _join((display_name, part.part_size, part.material, part.mold)),
                    "projects", {"project_id": pid, "part_no": part_no},
                ), (
                    (part_no, 1.45), (part_name, 1.05), (display_name, 0.75),
                    (project.code, 0.75), (part.part_size, 0.5), (part.material, 0.45),
                    (part.mold, 0.4),
                ))
        return out

    # ---------------------------------------------------------------- Valeo 门户
    def _srm(self) -> _CandidateSet:
        out = _CandidateSet()
        if self.srm_store is None:
            return out
        processes = list(self.srm_store.processes())
        items = list(self.srm_store.items())
        by_process = {_text(row["process_id"]): row for row in processes}
        for row in processes:
            pid = _text(row["process_id"])
            part_no = _text(row["part_no"])
            part_name = _text(row["part_name"] or row["part_desc"])
            process_no = _text(row["pqa_process_no"])
            location = {"part_no": part_no, "process_id": pid}
            out.add(SearchResult(
                "srm_part", _join((part_no, part_name)) or pid or "未命名门户零件",
                _join((row["project"], "图纸版本 " + _text(row["rev_level"])
                       if row["rev_level"] else "", process_no,
                       "供应商 FDPR " + _text(row["supplier_fpdr"])
                       if row["supplier_fpdr"] else "")),
                "srm", location,
            ), (
                (part_no, 1.45), (part_name, 1.0), (row["project"], 0.85),
                (process_no, 0.95), (pid, 0.8), (row["rev_level"], 0.55),
                (row["supplier"], 0.55), (row["orgaloc"], 0.5),
                (row["complexity"], 0.35),
            ))

        for item in items:
            pid = _text(item["process_id"])
            process = by_process.get(pid)
            part_no = _text(process["part_no"]) if process is not None else ""
            part_name = _text(process["part_name"] or process["part_desc"]) \
                if process is not None else ""
            project = _text(process["project"]) if process is not None else ""
            process_no = _text(process["pqa_process_no"]) if process is not None else ""
            status = _ITEM_STATUS.get(_text(item["status"]), _text(item["status"]) or "未开始")
            plan = _text(item["plan_date"] or item["deadline"])
            title = _text(item["name"]) or "未命名门户事项"
            out.add(SearchResult(
                "srm_item", title,
                _join((part_no, part_name, item["stage"], status,
                       "计划 " + plan if plan else "", project)),
                "srm", {
                    "part_no": part_no, "process_id": pid,
                    "stage": _text(item["stage"]), "item_id": _text(item["item_id"]),
                    "seq": _text(item["seq"]),
                },
            ), (
                (title, 1.15), (part_no, 1.25), (part_name, 0.8),
                (project, 0.7), (process_no, 0.8), (item["stage"], 0.65),
                (item["item_id"], 0.7), (status, 0.45), (item["performed_at"], 0.35),
            ))
        return out

    # ---------------------------------------------------------------- 模具
    def _molds(self) -> _CandidateSet:
        out = _CandidateSet()
        if self.mold_store is None:
            return out
        for row in self.mold_store.list(include_archived=True):
            mold_id = _text(row.get("id"))
            title = _join((row.get("mold_no"), row.get("mold_name"))) or "未命名模具"
            out.add(SearchResult(
                "mold", title,
                _join((row.get("project_name"), row.get("part_no"), row.get("part_name"),
                       row.get("supplier"), row.get("status"),
                       "计划 " + _text(row.get("planned_date")) if row.get("planned_date") else "")),
                "molds", {"mold_id": mold_id},
            ), (
                (row.get("mold_no"), 1.45), (row.get("mold_name"), 1.2),
                (row.get("project_name"), 0.85), (row.get("part_no"), 1.25),
                (row.get("part_name"), 0.8), (row.get("supplier"), 0.8),
                (row.get("remark"), 0.35),
                (" ".join(_text(s.get("original_name")) for s in row.get("snapshots", [])), 0.45),
            ))
        return out

    # ---------------------------------------------------------------- 发货
    def _shipping(self, ctx: _SearchContext | None = None) -> _CandidateSet:
        out = _CandidateSet()
        if self.ship_store is None:
            return out
        ships = self._cached_ships(ctx or _SearchContext())
        if ships is None:               # 数据源已在别的 provider 处报过错
            return out
        for row in ships:
            sid = _text(row.get("id"))
            details = list(row.get("items") or [])
            part_nos = [_text(x.get("part_no")) for x in details]
            part_names = [_text(x.get("part_name")) for x in details]
            out.add(SearchResult(
                "shipping", _join((sid, row.get("project"))) or "未编号发货",
                _join((row.get("customer"), row.get("status_label") or row.get("status"),
                       "计划 " + _text(row.get("plan_date")) if row.get("plan_date") else "",
                       " / ".join(x for x in part_nos if x))),
                "shipping", {"ship_id": sid},
            ), (
                (sid, 1.4), (row.get("project"), 1.0), (" ".join(part_nos), 1.2),
                (" ".join(part_names), 0.8), (row.get("customer"), 0.85),
                (row.get("tracking"), 1.0), (row.get("doc_no"), 0.95),
                (row.get("carrier"), 0.6), (row.get("status_label"), 0.5),
                (row.get("remark"), 0.4),
            ))
        return out

    # ---------------------------------------------------------------- CPK 报告
    def _cpk(self) -> _CandidateSet:
        out = _CandidateSet()
        if self.report_archiver is None:
            return out
        for row in self.report_archiver.history("cpk"):
            name = _text(row.get("name"))
            path = _text(row.get("path"))
            owner = _text(row.get("owner")) or "未归档"
            when = _text(row.get("mtime")).replace("T", " ")[:16]
            out.add(SearchResult(
                "cpk", name or path or "未命名 CPK 报告",
                _join((owner, when, "已归档" if row.get("archived") else "未归档")),
                "cpk", {"path": path, "name": name,
                        "archived": bool(row.get("archived"))},
            ), ((name, 1.25), (owner, 0.75), (path, 0.45)))
        return out

    # ---------------------------------------------------------------- 手动待办
    def _manual_todos(self) -> _CandidateSet:
        out = _CandidateSet()
        if self.todo_store is None:
            return out
        for todo in self.todo_store.items:
            out.add(SearchResult(
                "todo_manual", _text(todo.text) or "未命名待办",
                _join((todo.project_name, todo.part_no,
                       "截止 " + _text(todo.due) if todo.due else "",
                       "已完成" if todo.done else "未完成")),
                "timeline", {"todo_id": _text(todo.id), "project_id": todo.project_id,
                             "part_no": _text(todo.part_no), "due": _text(todo.due)},
            ), ((todo.text, 1.3), (todo.project_name, 0.85), (todo.part_no, 1.15),
                (todo.due, 0.55), ("已完成" if todo.done else "未完成", 0.3)))
        return out

    # ---------------------------------------------------------------- 自动待办
    def _automatic_todos(self, ctx: _SearchContext | None = None) -> _CandidateSet:
        out = _CandidateSet()
        if self.db is None or self.ship_store is None:
            return out
        ctx = ctx or _SearchContext()
        projects = self._cached_projects(ctx)
        ships = self._cached_ships(ctx)
        if projects is None or ships is None:
            return out                  # 故障已由先行的 provider 记入 last_errors
        dashboard = build_dashboard(projects, ships, today=self.today)
        for todo in dashboard.todo:
            out.add(SearchResult(
                "todo_auto", _text(todo.content) or todo.kind,
                _join((todo.kind, todo.project_name, todo.ref_id,
                       "截止 " + _text(todo.due) if todo.due else "",
                       "已逾期" if todo.level == "overdue" else "")),
                "timeline", {
                    "auto_kind": _text(todo.kind), "project_id": todo.project_id,
                    "ref_id": _text(todo.ref_id), "due": _text(todo.due),
                    "level": _text(todo.level),
                },
            ), ((todo.content, 1.2), (todo.kind, 0.65), (todo.project_name, 0.9),
                (todo.ref_id, 1.05), (todo.due, 0.5)))
        return out


__all__ = ["GlobalSearchService", "KIND_LABELS", "SearchResult", "TARGETS"]
