"""只读数据健康检查与备份恢复演练。

本模块有意不调用 ProjectDatabase、Store 或 jsonstore：它们会建库、迁移或把坏文件
留底，不适合健康检查。正式数据目录只读；恢复演练只写调用方给出的系统临时目录，
并在返回前删除整份副本。所有检查只报告问题和建议，不自动修复。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath

NORMAL = "正常"
WARNING = "提示"
ERROR = "需处理"
SEVERITIES = (NORMAL, WARNING, ERROR)

DB_PROJECTS = "projects.db"
DB_SRM = "valeo_srm.sqlite"
BACKUP_DIR = "_备份"
JSON_ROOT_FILES = (
    "发货台账.json", "history.json", "_待办.json", "settings.json",
    ".settings.json", "srm_config.json", "_valeo_fpdr.json", "_模具/molds.json",
)
BACKUP_FILES = (
    DB_PROJECTS, *JSON_ROOT_FILES, DB_SRM,
)
SNAPSHOT_NAME = re.compile(r"^\d{8}-\d{6}(?:-\d+)?$")
SKIP_JSON_DIRS = {
    BACKUP_DIR, "_回收站", "_生成文件", "_模板", "_备注", "_LibreOffice", "文件互传",
}
PROJECT_LIST_FIELDS = ("parts", "milestones", "mold_fee_ratios", "note_items")


@dataclass(frozen=True)
class HealthItem:
    """一条结果。target 必须能定位到文件、项目、零件或快照。"""

    severity: str
    category: str
    target: str
    message: str
    suggestion: str = ""


@dataclass
class BackupInfo:
    """一个自动备份快照的只读验证结果。"""

    path: Path
    name: str
    created_at: datetime | None
    size_bytes: int
    file_count: int
    projects_db_ok: bool | None
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.projects_db_ok is True and not self.problems


@dataclass
class HealthReport:
    root: Path
    checked_at: datetime
    items: list[HealthItem] = field(default_factory=list)
    backups: list[BackupInfo] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        return {s: sum(x.severity == s for x in self.items) for s in SEVERITIES}

    @property
    def ok(self) -> bool:
        return not any(x.severity == ERROR for x in self.items)

    def by_severity(self, severity: str) -> list[HealthItem]:
        return [x for x in self.items if x.severity == severity]


@dataclass
class RecoveryDrillResult:
    snapshot: str
    ok: bool
    checked_files: int
    cleaned_up: bool
    items: list[HealthItem] = field(default_factory=list)

    @property
    def problems(self) -> list[HealthItem]:
        return [x for x in self.items if x.severity != NORMAL]


def _uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro"


def _connect(path: Path) -> sqlite3.Connection:
    """只读连接，不设置 WAL、不迁移、不创建 schema。"""
    conn = sqlite3.connect(_uri(path), uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _short(exc: BaseException) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    return text if len(text) <= 140 else text[:137] + "…"


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _row(row: sqlite3.Row, key: str, default=""):
    return row[key] if key in row.keys() else default


def _norm_rel(raw: str) -> str:
    rel = str(raw or "").strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def _safe_path(root: Path, raw: str) -> tuple[Path | None, str]:
    """只允许数据根目录内的路径；异常路径本身也是检查结果。"""
    text = str(raw or "").strip()
    if not text:
        return None, "路径为空"
    path = Path(text)
    if path.is_absolute() or PureWindowsPath(text).is_absolute() or PureWindowsPath(text).drive:
        try:
            resolved = path.resolve()
            resolved.relative_to(root.resolve())
        except (OSError, ValueError):
            return None, "绝对路径不在数据目录内"
        return resolved, ""
    rel = _norm_rel(text)
    parts = Path(rel).parts
    if not rel or ".." in parts:
        return None, "相对路径包含越界层级"
    try:
        resolved = (root / Path(*parts)).resolve()
        resolved.relative_to(root.resolve())
    except (OSError, ValueError):
        return None, "路径越出数据目录"
    return resolved, ""


def _parse_day(value) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _parse_timestamp(value) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if _parse_day(text) is not None:
        return _parse_day(text)
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _quick_check(conn: sqlite3.Connection) -> list[str]:
    return [str(r[0]) for r in conn.execute("PRAGMA quick_check").fetchall()]


def _foreign_key_problems(conn: sqlite3.Connection) -> list[str]:
    return [str(tuple(r)) for r in conn.execute("PRAGMA foreign_key_check").fetchall()]


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {str(r[0]) for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _read_json(path: Path) -> object:
    with path.open("r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def _json_files(root: Path):
    for name in JSON_ROOT_FILES:
        path = root / name
        if path.is_file() and not path.is_symlink():
            yield path
    if not root.is_dir():
        return
    for dirpath, dirs, files in os.walk(root, followlinks=False):
        current = Path(dirpath)
        if current == root:
            dirs[:] = [d for d in dirs if d not in SKIP_JSON_DIRS]
        for name in files:
            if name == "project.json":
                path = current / name
                if not path.is_symlink():
                    yield path


def _snapshot_time(path: Path) -> datetime | None:
    try:
        return datetime.strptime(path.name[:15], "%Y%m%d-%H%M%S")
    except ValueError:
        return None


def _snapshot_dirs(root: Path) -> list[Path]:
    base = root / BACKUP_DIR
    if not base.is_dir():
        return []
    try:
        return sorted((p for p in base.iterdir()
                       if p.is_dir() and not p.is_symlink()
                       and (SNAPSHOT_NAME.match(p.name) or p.name[:8].isdigit())),
                      key=lambda p: p.name)
    except OSError:
        return []


def _walk_snapshot(path: Path) -> tuple[list[Path], int, list[str]]:
    files: list[Path] = []
    size = 0
    problems: list[str] = []
    for dirpath, dirs, names in os.walk(path, followlinks=False):
        current = Path(dirpath)
        for name in list(dirs):
            if (current / name).is_symlink():
                problems.append(f"包含符号链接目录：{name}")
                dirs.remove(name)
        for name in names:
            item = current / name
            if item.is_symlink():
                problems.append(f"包含符号链接文件：{item.relative_to(path).as_posix()}")
                continue
            try:
                if not item.is_file():
                    continue
                size += item.stat().st_size
                files.append(item)
            except OSError as exc:
                problems.append(f"无法读取 {item.name}：{_short(exc)}")
    return files, size, problems


class _DataChecker:
    """检查一个数据根目录（正式目录或恢复演练临时副本）。"""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.items: list[HealthItem] = []
        self.part_owners: dict[str, list[str]] = {}
        self.note_references: set[str] = set()
        self.projects_readable = False
        self.json_data: dict[str, object] = {}

    def add(self, severity: str, category: str, target: str,
            message: str, suggestion: str = "") -> None:
        self.items.append(HealthItem(severity, category, target, message, suggestion))

    def run(self) -> list[HealthItem]:
        if not self.root.is_dir():
            self.add(ERROR, "数据目录", str(self.root), "数据目录不存在或不可读取",
                     "在设置中确认数据位置；不要新建空库覆盖原目录")
            return self.items
        self._check_projects()
        self._check_srm()
        self._check_json()
        self._check_shipping_docs_and_dates()
        self._check_orphans()
        self._normal_summaries()
        return self.items

    def _check_projects(self) -> None:
        path = self.root / DB_PROJECTS
        category = "项目数据库"
        if not path.is_file():
            self.add(ERROR, category, DB_PROJECTS, "项目数据库不存在",
                     "确认数据目录，或先通过备份恢复演练选择合适的快照")
            return
        if path.stat().st_size == 0:
            self.add(ERROR, category, DB_PROJECTS, "项目数据库是空文件",
                     "不要继续写入；先保留原文件并检查备份")
            return
        before = len(self.items)
        try:
            with closing(_connect(path)) as conn:
                quick = _quick_check(conn)
                if quick != ["ok"]:
                    self.add(ERROR, category, DB_PROJECTS,
                             "quick_check 未通过：" + "；".join(quick),
                             "不要自动修复或覆盖原库；先验证可用备份")
                fk = _foreign_key_problems(conn)
                if fk:
                    self.add(ERROR, category, DB_PROJECTS,
                             f"发现 {len(fk)} 条外键异常：" + "；".join(fk[:5]),
                             "核对项目与文件索引的关联，修复前先备份")
                tables = _table_names(conn)
                missing = {"projects", "files"} - tables
                if missing:
                    self.add(ERROR, category, DB_PROJECTS,
                             "缺少数据表：" + "、".join(sorted(missing)),
                             "确认这不是空库或错误版本的库，优先检查备份")
                    return
                self.projects_readable = quick == ["ok"]
                self._check_project_rows(conn)
                self._check_file_rows(conn)
        except (sqlite3.Error, OSError) as exc:
            self.add(ERROR, category, DB_PROJECTS,
                     f"数据库无法只读打开或检查：{_short(exc)}",
                     "不要覆盖原文件；先保留副本并验证备份")
            return
        if not any(x.severity == ERROR for x in self.items[before:]):
            self.add(NORMAL, category, DB_PROJECTS,
                     "quick_check 与外键检查通过，项目及文件索引可读取", "无需处理")

    def _check_project_rows(self, conn: sqlite3.Connection) -> None:
        for row in conn.execute("SELECT * FROM projects"):
            pid = _row(row, "id", "?")
            name = str(_row(row, "name", "") or "")
            target = f"项目 #{pid}「{name or '未命名'}」"
            decoded: dict[str, list] = {}
            for column in PROJECT_LIST_FIELDS:
                raw = _row(row, column, "[]") or "[]"
                try:
                    value = json.loads(raw) if isinstance(raw, str) else raw
                    if not isinstance(value, list):
                        raise ValueError("应为数组")
                    decoded[column] = value
                except (json.JSONDecodeError, TypeError, ValueError) as exc:
                    self.add(ERROR, "JSON", f"{target} / {column}",
                             f"数据库内 JSON 不可读：{_short(exc)}",
                             "修复前保留数据库原文，并用备份核对内容")
            self._check_day(target, "start_date", _row(row, "start_date"))
            self._check_day(target, "created_at", _row(row, "created_at"), timestamp=True)
            self._check_day(target, "updated_at", _row(row, "updated_at"), timestamp=True)
            for index, part in enumerate(decoded.get("parts", []), 1):
                if not isinstance(part, dict):
                    self.add(ERROR, "JSON", f"{target} / parts[{index}]", "零件条目不是对象",
                             "用备份核对这条零件清单")
                    continue
                part_no = str(part.get("part_no") or "").strip()
                if part_no:
                    self.part_owners.setdefault(part_no.casefold(), []).append(
                        f"{target} / {part_no}")
            for index, milestone in enumerate(decoded.get("milestones", []), 1):
                if isinstance(milestone, dict):
                    self._check_day(f"{target} / 节点 {milestone.get('name') or index}",
                                    "date", milestone.get("date"))
            for index, note in enumerate(decoded.get("note_items", []), 1):
                if not isinstance(note, dict):
                    continue
                note_target = f"{target} / 备注 {note.get('date') or index}"
                self._check_day(note_target, "date", note.get("date"))
                self._check_day(note_target, "updated_at", note.get("updated_at"), timestamp=True)
                images = note.get("images") or []
                if not isinstance(images, list):
                    self.add(ERROR, "JSON", note_target, "images 应为路径数组",
                             "用备份核对备注图片路径")
                    continue
                for raw in images:
                    if not isinstance(raw, str) or not raw.strip():
                        continue
                    rel = _norm_rel(raw)
                    self.note_references.add(rel)
                    self._check_reference("备注附件", note_target, raw)
        for part_no, owners in self.part_owners.items():
            if len(owners) > 1:
                self.add(ERROR, "重复零件号", owners[0].split(" / ")[-1],
                         f"同一零件号出现 {len(owners)} 次（忽略大小写）：" + "；".join(owners),
                         "确认唯一归属项目后手工调整；不要直接删除项目或零件")

    def _check_file_rows(self, conn: sqlite3.Connection) -> None:
        projects = {int(_row(r, "id")): str(_row(r, "folder_rel_path", "") or "")
                    for r in conn.execute("SELECT id, folder_rel_path FROM projects")
                    if _row(r, "id") is not None}
        names = {int(_row(r, "id")): str(_row(r, "name", "") or "")
                 for r in conn.execute("SELECT id, name FROM projects")
                 if _row(r, "id") is not None}
        for row in conn.execute("SELECT * FROM files"):
            fid = _row(row, "id", "?")
            pid = _row(row, "project_id")
            target = f"文件索引 #{fid}"
            if pid not in projects:
                self.add(ERROR, "孤立文件", target,
                         f"文件索引指向不存在的项目 #{pid}：{_row(row, 'rel_path')}",
                         "核对文件索引与项目归属；不要自动删除索引")
                continue
            self._check_day(target, "mtime", _row(row, "mtime"), timestamp=True)
            folder = projects[pid]
            rel = str(_row(row, "rel_path", "") or "")
            if not folder:
                self.add(WARNING, "附件与报告", target,
                         f"项目「{names.get(pid, pid)}」没有旧项目文件夹，无法定位 {rel}",
                         "若仍使用这份旧文件索引，请人工确认文件位置")
                continue
            self._check_reference("项目文件", target, f"{folder.rstrip('/\\')}/{rel.lstrip('/\\')}")

    def _check_srm(self) -> None:
        path = self.root / DB_SRM
        category = "门户数据库"
        if not path.exists():
            self.add(WARNING, category, DB_SRM, "尚未创建门户数据库",
                     "未使用门户功能可忽略；已使用则确认数据位置或备份")
            return
        if not path.is_file() or path.stat().st_size == 0:
            self.add(ERROR, category, DB_SRM, "门户数据库不存在或为空",
                     "不要新建空库覆盖；先确认原文件并检查备份")
            return
        before = len(self.items)
        try:
            with closing(_connect(path)) as conn:
                quick = _quick_check(conn)
                if quick != ["ok"]:
                    self.add(ERROR, category, DB_SRM,
                             "quick_check 未通过：" + "；".join(quick),
                             "不要覆盖原库；先验证可用备份")
                fk = _foreign_key_problems(conn)
                if fk:
                    self.add(ERROR, category, DB_SRM,
                             f"发现 {len(fk)} 条外键异常：" + "；".join(fk[:5]),
                             "核对接口数据关联，修复前先备份")
                tables = _table_names(conn)
                missing = {"pqa_process", "pqa_item"} - tables
                if missing:
                    self.add(ERROR, category, DB_SRM,
                             "缺少数据表：" + "、".join(sorted(missing)),
                             "确认数据库版本与数据位置，不要自动重建覆盖")
                    return
                self._check_srm_dates(conn)
        except (sqlite3.Error, OSError) as exc:
            self.add(ERROR, category, DB_SRM,
                     f"数据库无法只读打开或检查：{_short(exc)}",
                     "不要覆盖原文件；先保留副本并验证备份")
            return
        if not any(x.severity == ERROR for x in self.items[before:]):
            self.add(NORMAL, category, DB_SRM,
                     "quick_check 与外键检查通过，门户数据可读取", "无需处理")

    def _check_srm_dates(self, conn: sqlite3.Connection) -> None:
        for row in conn.execute("SELECT * FROM pqa_process"):
            target = f"门户零件 {_row(row, 'part_no') or _row(row, 'process_id')}"
            for column in ("supplier_fpdr", "tooling_launch", "fetched_at",
                           "soco_date", "svrf_date", "desv_date", "prov_date",
                           "sisv_date", "pqag_date", "sl_date"):
                self._check_day(target, column, _row(row, column),
                                timestamp=column == "fetched_at")
        for row in conn.execute("SELECT * FROM pqa_item"):
            target = (f"门户事项 {_row(row, 'process_id')} / "
                      f"{_row(row, 'stage')} / {_row(row, 'item_id')}")
            for column in ("performed_at", "action_date", "deadline", "plan_date", "fetched_at"):
                self._check_day(target, column, _row(row, column),
                                timestamp=column == "fetched_at")
            plan, deadline = _row(row, "plan_date"), _row(row, "deadline")
            if plan and deadline:
                pd, dd = _parse_day(plan), _parse_day(deadline)
                if pd is not None and dd is not None and pd.date() > dd.date():
                    self.add(WARNING, "异常日期", target,
                             f"计划完成时间 {plan} 晚于截止日 {deadline}",
                             "确认手填计划是否有意晚于截止日")

    def _check_json(self) -> None:
        count = 0
        seen: set[Path] = set()
        for path in _json_files(self.root):
            if path in seen:
                continue
            seen.add(path)
            count += 1
            rel = path.relative_to(self.root).as_posix()
            try:
                self.json_data[rel] = _read_json(path)
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
                self.add(ERROR, "JSON", rel, f"JSON 不可读：{_short(exc)}",
                         "保留原文件，从备份对照恢复；本检查没有留底或改写")
        if count and not any(x.category == "JSON" and x.target in
                             {p.relative_to(self.root).as_posix() for p in seen}
                             for x in self.items):
            self.add(NORMAL, "JSON", f"{count} 个 JSON 文件", "全部可按 UTF-8 JSON 读取", "无需处理")
        elif not count:
            self.add(NORMAL, "JSON", "数据目录", "没有需要检查的独立 JSON 文件", "无需处理")

    def _check_shipping_docs_and_dates(self) -> None:
        raw = self.json_data.get("发货台账.json")
        if isinstance(raw, list):
            rows = raw
        elif isinstance(raw, dict):
            rows = raw.get("items") or []
        else:
            rows = []
        if not isinstance(rows, list):
            self.add(ERROR, "JSON", "发货台账.json / items", "发货记录应为数组",
                     "从备份核对台账结构")
            rows = []
        for index, item in enumerate(rows, 1):
            if not isinstance(item, dict):
                continue
            target = f"发货记录 {item.get('id') or index}"
            for column in ("plan_date", "actual_date", "created", "modified"):
                self._check_day(target, column, item.get(column),
                                timestamp=column in ("created", "modified"))
            docs = item.get("docs") or []
            if not isinstance(docs, list):
                self.add(ERROR, "JSON", target, "docs 应为报告路径数组", "从备份核对发货附件")
                continue
            for doc in docs:
                raw_path = doc if isinstance(doc, str) else doc.get("path") if isinstance(doc, dict) else ""
                if raw_path:
                    self._check_reference("发货报告", target, raw_path)
            for detail in item.get("items") or []:
                if isinstance(detail, dict):
                    self._check_day(target, f"零件 {detail.get('part_no') or ''} / prod_date",
                                    detail.get("prod_date"))
        todos = self.json_data.get("_待办.json")
        if isinstance(todos, list):
            for index, item in enumerate(todos, 1):
                if isinstance(item, dict):
                    target = f"手动待办 {item.get('id') or index}"
                    self._check_day(target, "due", item.get("due"))
                    self._check_day(target, "created", item.get("created"), timestamp=True)

    def _check_day(self, target: str, field_name: str, value, timestamp: bool = False) -> None:
        if value in (None, ""):
            return
        parsed = _parse_timestamp(value) if timestamp else _parse_day(value)
        if parsed is None:
            self.add(ERROR, "异常日期", f"{target} / {field_name}",
                     f"无法识别日期值：{value}",
                     "按 YYYY-MM-DD（时间戳用 ISO 格式）手工核对修正")

    def _check_reference(self, kind: str, target: str, raw: str) -> None:
        path, problem = _safe_path(self.root, raw)
        if problem:
            self.add(ERROR, "附件与报告", target, f"{kind}路径不安全：{raw}（{problem}）",
                     "改为数据目录内的相对路径，检查不会访问目录外文件")
        elif path is not None and not path.is_file():
            self.add(ERROR, "附件与报告", target, f"{kind}缺失：{raw}",
                     "在原位置、旧数据目录或备份中查找；不要自动删除引用")

    def _check_orphans(self) -> None:
        # 主库不可读时无法知道哪些图片仍被引用，不能把整批附件误报为孤立。
        if not self.projects_readable:
            return
        notes = self.root / "_备注"
        if notes.is_dir():
            for dirpath, dirs, files in os.walk(notes, followlinks=False):
                dirs[:] = [d for d in dirs if not (Path(dirpath) / d).is_symlink()]
                for name in files:
                    path = Path(dirpath) / name
                    if path.is_symlink() or not path.is_file():
                        continue
                    rel = path.relative_to(self.root).as_posix()
                    if _norm_rel(rel) not in self.note_references:
                        self.add(WARNING, "孤立文件", rel, "备注图片存在，但没有项目备注引用它",
                                 "确认是否为历史遗留；人工备份后再决定是否整理")
        generated = self.root / "_生成文件"
        known = set(self.part_owners)
        if generated.is_dir():
            for dirpath, dirs, files in os.walk(generated, followlinks=False):
                dirs[:] = [d for d in dirs if not (Path(dirpath) / d).is_symlink()]
                for name in files:
                    path = Path(dirpath) / name
                    if path.is_symlink() or not path.is_file():
                        continue
                    rel = path.relative_to(generated)
                    # 按零件号归档的报告：_生成文件/类别/零件号/文件。
                    if len(rel.parts) >= 3 and rel.parts[1].casefold() not in known:
                        self.add(WARNING, "孤立文件", path.relative_to(self.root).as_posix(),
                                 f"报告归档零件「{rel.parts[1]}」已不在项目零件清单中",
                                 "确认是否为已删除项目的历史报告；本检查不会删除文件")

    def _normal_summaries(self) -> None:
        for category, target, message in (
            ("附件与报告", "附件、项目文件与发货报告", "已登记路径均可定位"),
            ("重复零件号", "项目零件清单", "未发现跨项目或项目内重复零件号"),
            ("异常日期", "项目、门户、发货与待办", "已登记日期均可解析"),
            ("孤立文件", "文件索引、备注图片与报告", "未发现孤立索引或文件"),
        ):
            if category in {"重复零件号", "孤立文件"} and not self.projects_readable:
                continue
            if not any(x.category == category for x in self.items):
                self.add(NORMAL, category, target, message, "无需处理")


def _backup_item(name: str, severity: str, message: str, suggestion: str) -> HealthItem:
    return HealthItem(severity, "备份", name, message, suggestion)


def _inspect_backup(path: Path) -> BackupInfo:
    files, size, problems = _walk_snapshot(path)
    info = BackupInfo(path, path.name, _snapshot_time(path), size, len(files), None, problems)
    if info.created_at is None:
        info.problems.append("快照目录名不是有效的备份时间")
    if not files:
        info.problems.append("快照中没有可读取文件")
    for item in files:
        rel = item.relative_to(path).as_posix()
        if item.name.startswith(".") and item.name.endswith(".tmp"):
            info.problems.append(f"存在未完成临时文件：{rel}")
        if item.name in BACKUP_FILES and item.stat().st_size == 0:
            info.problems.append(f"数据文件为空：{rel}")
        if item.suffix.lower() == ".json":
            try:
                _read_json(item)
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
                info.problems.append(f"JSON 不可读：{rel}（{_short(exc)}）")
    db = path / DB_PROJECTS
    if not db.is_file() or db.is_symlink():
        info.problems.append("缺少 projects.db，不能作为完整项目库恢复来源")
    else:
        try:
            with closing(_connect(db)) as conn:
                quick = _quick_check(conn)
            info.projects_db_ok = quick == ["ok"]
            if not info.projects_db_ok:
                info.problems.append("projects.db quick_check 未通过：" + "；".join(quick))
        except (sqlite3.Error, OSError) as exc:
            info.projects_db_ok = False
            info.problems.append(f"projects.db 无法打开：{_short(exc)}")
    return info


def list_backups(root) -> list[BackupInfo]:
    """列出并验证全部自动快照，新的在前；不读取「损坏留底」为自动快照。"""
    return [_inspect_backup(p) for p in reversed(_snapshot_dirs(Path(root)))]


def check_health(root, *, now: datetime | None = None,
                 backup_max_age_days: int = 7) -> HealthReport:
    """执行完整只读检查并返回三级报告。

    backup_max_age_days 只影响「最近备份过旧」的提示，不会触发备份或修复。
    """
    root = Path(root)
    checked_at = now or datetime.now()
    report = HealthReport(root, checked_at)
    report.items.extend(_DataChecker(root).run())
    report.backups = list_backups(root)
    if not report.backups:
        has_data = any((root / name).is_file() for name in BACKUP_FILES)
        report.items.append(_backup_item(
            BACKUP_DIR, ERROR if has_data else WARNING, "没有自动备份快照",
            "先确认软件自动备份是否可用；重要操作前手工保留数据目录副本"))
    else:
        latest = report.backups[0]
        if latest.created_at is None:
            report.items.append(_backup_item(latest.name, ERROR, "快照目录名不是有效时间",
                                             "核对快照来源，不要仅凭目录名判断新旧"))
        else:
            stamp = latest.created_at
            compare_now = checked_at.replace(tzinfo=None) if checked_at.tzinfo else checked_at
            age = compare_now - stamp
            if age > timedelta(days=backup_max_age_days):
                report.items.append(_backup_item(
                    latest.name, WARNING,
                    f"最近备份时间为 {stamp:%Y-%m-%d %H:%M:%S}，已超过 {backup_max_age_days} 天",
                    "确认自动备份正常，并在重要操作前生成新备份"))
            elif age < timedelta(minutes=-5):
                report.items.append(_backup_item(
                    latest.name, WARNING, f"最近备份时间晚于当前时间：{stamp:%Y-%m-%d %H:%M:%S}",
                    "核对电脑系统时间和快照来源"))
        if latest.size_bytes <= 0:
            report.items.append(_backup_item(latest.name, ERROR, "最近备份大小为 0",
                                             "选择其他快照演练，并重新建立备份"))
        for problem in latest.problems:
            report.items.append(_backup_item(
                latest.name, ERROR, problem, "不要依赖这份快照；选择通过验证的备份并重新备份"))
        if not latest.problems and latest.size_bytes > 0 and latest.created_at is not None:
            report.items.append(_backup_item(
                latest.name, NORMAL,
                f"最近备份 {latest.created_at:%Y-%m-%d %H:%M:%S}，{_human_size(latest.size_bytes)}，"
                f"{latest.file_count} 个文件；projects.db quick_check 通过",
                "可再做恢复演练确认实际可用性"))
        for info in report.backups[1:]:
            for problem in info.problems:
                report.items.append(_backup_item(
                    info.name, ERROR, problem, "保留原始快照，优先选择通过验证的其他备份"))
        if latest.created_at is not None:
            for name in BACKUP_FILES:
                current = root / name
                if current.is_file() and current.stat().st_size > 0 and not (latest.path / name).is_file():
                    report.items.append(_backup_item(
                        latest.name, WARNING, f"当前数据文件 {name} 未包含在最近快照中",
                        "确认文件是否在备份后新增，并生成一份新的完整备份"))
    return report


def _drill_snapshot(root: Path, snapshot) -> Path:
    value = snapshot.path if isinstance(snapshot, BackupInfo) else snapshot
    base = (root / BACKUP_DIR).resolve()
    if isinstance(value, str) and not Path(value).is_absolute():
        if "/" in value or "\\" in value:
            raise ValueError("快照必须是 _备份 下的单级时间戳目录")
        candidate = base / value
    else:
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = base / candidate
    if candidate.is_symlink():
        raise ValueError("不能对符号链接快照做恢复演练")
    resolved = candidate.resolve()
    if resolved.parent != base or not SNAPSHOT_NAME.match(resolved.name):
        raise ValueError("快照必须直接位于数据目录的 _备份 下")
    if not resolved.is_dir():
        raise ValueError("指定快照不存在")
    _files, _size, problems = _walk_snapshot(resolved)
    if any("符号链接" in p for p in problems):
        raise ValueError("快照包含符号链接，已拒绝恢复演练")
    return resolved


def _temp_destination(root: Path, temp_dir) -> Path:
    destination = Path(temp_dir).resolve()
    system_temp = Path(tempfile.gettempdir()).resolve()
    try:
        destination.relative_to(system_temp)
    except ValueError as exc:
        raise ValueError("恢复演练目录必须位于系统临时目录内") from exc
    if not destination.is_dir():
        raise ValueError("调用方提供的临时目录不存在")
    try:
        destination.relative_to(root.resolve())
    except ValueError:
        pass
    else:
        raise ValueError("临时目录不能位于正式数据目录内")
    return destination


def rehearse_restore(root, snapshot, temp_dir) -> RecoveryDrillResult:
    """把指定快照复制到调用方临时目录、完整验证，然后删除副本。

    验证失败也返回结果并清理；参数、复制或清理失败会抛异常。函数不返回临时副本
    路径，因为路径在返回前已经删除，调用方不能误把它当正式恢复结果使用。
    """
    root = Path(root)
    source = _drill_snapshot(root, snapshot)
    destination = _temp_destination(root, temp_dir)
    work = Path(tempfile.mkdtemp(prefix="pm-health-drill-", dir=destination))
    copied = work / "snapshot"
    items: list[HealthItem] = []
    checked_files = 0
    try:
        shutil.copytree(source, copied, symlinks=True)
        files, _size, structure_problems = _walk_snapshot(copied)
        checked_files = len(files)
        for problem in structure_problems:
            items.append(HealthItem(ERROR, "恢复演练", source.name, problem,
                                    "该快照不适合作为恢复来源"))
        items.extend(_DataChecker(copied).run())
        ok = not any(x.severity == ERROR for x in items)
        items.append(HealthItem(NORMAL if ok else WARNING, "恢复演练", source.name,
                                f"已在临时副本验证 {checked_files} 个文件；正式数据未被写入",
                                "验证通过也只代表快照可读，真正恢复前仍应另存当前数据"))
    finally:
        shutil.rmtree(work)
    items.append(HealthItem(NORMAL, "恢复演练", source.name,
                            "临时副本已删除，没有留下永久恢复副本", "无需处理"))
    return RecoveryDrillResult(
        source.name,
        not any(x.severity == ERROR for x in items),
        checked_files,
        True,
        items,
    )


def format_text_report(report: HealthReport) -> str:
    """生成可保存为 UTF-8 文本的报告；本函数不写文件。"""
    counts = report.counts
    lines = [
        "PMWorkbench 数据健康报告",
        "=" * 32,
        f"检查时间：{report.checked_at:%Y-%m-%d %H:%M:%S}",
        f"数据目录：{report.root}",
        f"汇总：正常 {counts[NORMAL]} / 提示 {counts[WARNING]} / 需处理 {counts[ERROR]}",
        "说明：检查只读，不自动修复；恢复演练仅使用临时副本。",
        "",
        "备份列表",
        "-" * 32,
    ]
    if not report.backups:
        lines.append("（没有自动备份快照）")
    for b in report.backups:
        stamp = f"{b.created_at:%Y-%m-%d %H:%M:%S}" if b.created_at else "时间无效"
        db = {True: "通过", False: "未通过", None: "缺失"}[b.projects_db_ok]
        lines.append(f"{b.name}｜{stamp}｜{_human_size(b.size_bytes)}｜"
                     f"{b.file_count} 文件｜projects.db：{db}｜{'可用' if b.ok else '需处理'}")
    for severity in SEVERITIES:
        lines.extend(["", f"{severity}（{counts[severity]}）", "-" * 32])
        rows = report.by_severity(severity)
        if not rows:
            lines.append("（无）")
        for index, item in enumerate(rows, 1):
            lines.append(f"{index}. [{item.category}] {item.target}")
            lines.append(f"   {item.message}")
            if item.suggestion:
                lines.append(f"   建议：{item.suggestion}")
    lines.append("")
    return "\n".join(lines)
