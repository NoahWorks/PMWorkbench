"""SQLite + FTS5 索引库管理。

约定：
- 数据库文件固定为 <数据根目录>/projects.db。
- FTS 表 rowid 与主表 id 一一对应，写入时同步维护。
- 所有路径字段存相对路径（相对数据根目录 / 相对项目文件夹）。
- schema 升级自动迁移：缺列补列、FTS 结构变化时重建（数据源在文件夹，索引可重建）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from .notice import notify
from .models import FileEntry, Milestone, NoteItem, Part, Project
from .taxonomy import category_of
from .tokenize import tokenize_cjk

DB_FILENAME = "projects.db"

PROJECT_COLUMNS = [
    ("project_no", "TEXT NOT NULL DEFAULT ''"),
    ("name", "TEXT NOT NULL DEFAULT ''"),
    ("code", "TEXT NOT NULL DEFAULT ''"),
    ("oem", "TEXT NOT NULL DEFAULT ''"),
    ("plant", "TEXT NOT NULL DEFAULT ''"),
    ("customer", "TEXT NOT NULL DEFAULT ''"),
    ("status", "TEXT NOT NULL DEFAULT ''"),
    ("start_date", "TEXT NOT NULL DEFAULT ''"),
    ("keywords", "TEXT NOT NULL DEFAULT ''"),
    ("notes", "TEXT NOT NULL DEFAULT ''"),
    ("parts", "TEXT NOT NULL DEFAULT '[]'"),
    ("milestones", "TEXT NOT NULL DEFAULT '[]'"),
    ("mold_supplier", "TEXT NOT NULL DEFAULT ''"),
    ("mold_po", "TEXT NOT NULL DEFAULT ''"),
    ("mold_isr", "TEXT NOT NULL DEFAULT ''"),
    ("mold_cbd", "TEXT NOT NULL DEFAULT ''"),
    ("mold_fee_ratios", "TEXT NOT NULL DEFAULT '[]'"),
    ("annual_qty", "TEXT NOT NULL DEFAULT ''"),
    ("contact", "TEXT NOT NULL DEFAULT ''"),
    ("note_items", "TEXT NOT NULL DEFAULT '[]'"),
    ("folder_rel_path", "TEXT NOT NULL DEFAULT ''"),
    ("created_at", "TEXT NOT NULL"),
    ("updated_at", "TEXT NOT NULL"),
]
# 简单标量列（直接从 Project 属性取）
_SCALAR_COLS = ["project_no", "name", "code", "oem", "plant", "customer", "status",
                "start_date", "keywords", "notes", "mold_supplier", "mold_po",
                "mold_isr", "mold_cbd", "annual_qty", "contact"]

FILE_COLUMNS = [
    ("project_id", "INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE"),
    ("rel_path", "TEXT NOT NULL"),
    ("filename", "TEXT NOT NULL"),
    ("size", "INTEGER NOT NULL DEFAULT 0"),
    ("mtime", "TEXT NOT NULL DEFAULT ''"),
    ("category", "TEXT NOT NULL DEFAULT ''"),
    ("folder", "TEXT NOT NULL DEFAULT ''"),
]

FTS_FIELDS = ["project_no", "name", "code", "customer", "plant", "oem", "status",
              "part_nos", "keywords", "notes", "mold_supplier"]
_FTS_VERSION = 2  # FTS 列结构版本；变化时自动重建 FTS 表
#: 零件号查重索引的结构版本；变化时从 projects.parts 重建
#: 迁移整体版本号。改表结构 / 索引重建逻辑时加一，否则老库不会再跑迁移。
_DATA_VERSION = "4"

_PART_INDEX_VERSION = "2"


def _notes_text(p) -> str:
    """备注全文（按天分条后，把各条正文拼起来供 FTS 检索）。"""
    parts = [n.text for n in (p.note_items or []) if n.text]
    if p.notes:
        parts.append(p.notes)
    return " ".join(parts)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class ProjectDatabase:
    """索引库。只负责存取，不负责扫描（见 scanner）与业务（见 archiver）。"""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / DB_FILENAME
        # timeout/busy_timeout：界面线程、定时扫描线程与备份可能同时碰库，
        # 默认 5 秒等待太短，稍长的写入就会直接抛 "database is locked"。
        self.conn = sqlite3.connect(self.path, timeout=15)
        self.conn.row_factory = sqlite3.Row
        self._broken: dict[int, dict[str, str]] = {}   # 读出时格式不对的字段原文（见 _mark_broken）
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA busy_timeout = 15000")
        self.conn.execute("PRAGMA synchronous = NORMAL")
        self._create_schema()
        self._migrate()
        self.conn.commit()

    def integrity_check(self) -> tuple[bool, str]:
        """U23：数据文件自检（SQLite quick_check）。返回 (是否正常, 说明)。"""
        try:
            rows = self.conn.execute("PRAGMA quick_check").fetchall()
        except sqlite3.Error as exc:
            return False, f"无法执行自检：{exc}"
        text = "; ".join(str(r[0]) for r in rows).strip()
        ok = text.lower() == "ok"
        return ok, ("一切正常" if ok else text or "自检未通过")

    def close(self) -> None:
        self.conn.close()

    # ---------- schema ----------

    def _create_schema(self):
        cols = ", ".join(f"{c} {t}" for c, t in PROJECT_COLUMNS)
        self.conn.execute(
            f"CREATE TABLE IF NOT EXISTS projects (id INTEGER PRIMARY KEY, {cols})")
        cols = ", ".join(f"{c} {t}" for c, t in FILE_COLUMNS)
        self.conn.execute(
            f"CREATE TABLE IF NOT EXISTS files (id INTEGER PRIMARY KEY, {cols}, "
            "UNIQUE (project_id, rel_path))")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        self.conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS file_fts USING fts5(filename)")
        # 零件号查重索引：只存 casefold 后的零件号与所属项目，批量导入时不再逐条解析全部项目的
        # parts JSON（原来每次查重都要把整库解析一遍，数量一多就是平方级开销）
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS part_index ("
            "part_no TEXT NOT NULL, project_id INTEGER NOT NULL, "
            "PRIMARY KEY (part_no, project_id))")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_part_index_no ON part_index(part_no)")

    #: 文件索引的内容版本。改了「往文件索引里写什么」就把它加一，老库打开时会自动清空重建
    _FILE_FTS_VERSION = "2"

    @classmethod
    def file_index_text(cls, e) -> str:
        """文件索引里存的文本：所在文件夹的路径 + 文件名。

        旧项目的文件夹名里带大量信息（零件号、客户、阶段……），只索引文件名会漏掉，
        所以搜文件夹名也能找到里面的文件。
        """
        # 既接受 FileEntry，也接受数据库查询返回的行（后者只能按列名取值）
        rel = e.rel_path if hasattr(e, "rel_path") else e["rel_path"]
        return tokenize_cjk(rel)

    def _migrate(self):
        """补齐缺失列；FTS 结构版本不一致时重建 FTS 表。"""
        # 数据版本一致时直接跳过：每次开库都跑全量迁移（可能重建 projects 表、
        # DROP+回填 FTS、重建 part_index）在项目多时会把启动拖成几秒。
        # 迁移逻辑或索引格式有改动时把 _DATA_VERSION 加一。
        row = self.conn.execute("SELECT value FROM meta WHERE key='data_version'").fetchone()
        if row is not None and row["value"] == _DATA_VERSION:
            return
        self._drop_folder_unique()
        for table, spec in (("projects", PROJECT_COLUMNS), ("files", FILE_COLUMNS)):
            existing = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for col, typ in spec:
                if col not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")

        row = self.conn.execute("SELECT value FROM meta WHERE key='fts_version'").fetchone()
        if row is None or row["value"] != str(_FTS_VERSION):
            self.conn.execute("DROP TABLE IF EXISTS project_fts")
            fields = ", ".join(FTS_FIELDS)
            self.conn.execute(
                f"CREATE VIRTUAL TABLE project_fts USING fts5({fields})")
            self.conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('fts_version', ?)",
                (str(_FTS_VERSION),))
            # 从主表回填
            for p in self._iter_all_projects_raw():
                self._write_fts(p)
            self.conn.commit()
            # 文件索引由下面按它自己的版本号管理，这里不再追加（追加会让老库出现重复行）

        # 文件索引：内容版本不一致（老库只索引了文件名）→ 清空重建
        row = self.conn.execute("SELECT value FROM meta WHERE key='file_fts_version'").fetchone()
        if row is None or row["value"] != self._FILE_FTS_VERSION:
            self.conn.execute("DROP TABLE IF EXISTS file_fts")
            self.conn.execute("CREATE VIRTUAL TABLE file_fts USING fts5(filename)")
            self.conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('file_fts_version', ?)",
                (self._FILE_FTS_VERSION,))
            for f in self.conn.execute("SELECT * FROM files"):
                self.conn.execute("INSERT INTO file_fts (rowid, filename) VALUES (?,?)",
                                  (f["id"], self.file_index_text(f)))
            self.conn.commit()

        # 老库文件没有分类信息：从路径回填 category / folder
        blank = self.conn.execute(
            "SELECT id, rel_path FROM files WHERE category = '' OR category IS NULL").fetchall()
        for f in blank:
            folder, code = category_of(f["rel_path"])
            self.conn.execute("UPDATE files SET category=?, folder=? WHERE id=?",
                              (code, folder, f["id"]))
        if blank:
            self.conn.commit()

        # 零件号查重索引：版本不一致（老库没有这个索引）→ 从 projects.parts 重建
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key='part_index_version'").fetchone()
        if row is None or row["value"] != _PART_INDEX_VERSION:
            self.conn.execute("DELETE FROM part_index")
            for p in self.conn.execute("SELECT id, parts FROM projects"):
                self._write_part_index(p["id"], p["parts"])
            self.conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('part_index_version', ?)",
                (_PART_INDEX_VERSION,))
            self.conn.commit()

        self.conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('data_version', ?)",
            (_DATA_VERSION,))
        self.conn.commit()

    def _drop_folder_unique(self):
        """老库的 folder_rel_path 带 UNIQUE 约束：项目不再有文件夹后，多条空值会冲突。

        重建 projects 表去掉该约束；id 保持不变，files 的外键仍然有效。
        """
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='projects'").fetchone()
        if not row or not row["sql"] or "folder_rel_path" not in row["sql"]:
            return
        if "UNIQUE" not in row["sql"].upper():
            return
        cols = [c for c, _ in PROJECT_COLUMNS]
        col_list = ", ".join(cols)
        spec = ", ".join(f"{c} {t}" for c, t in PROJECT_COLUMNS)
        self.conn.commit()
        self.conn.execute("PRAGMA foreign_keys = OFF")
        try:
            self.conn.execute("BEGIN")
            self.conn.execute(f"CREATE TABLE projects_new (id INTEGER PRIMARY KEY, {spec})")
            self.conn.execute(
                f"INSERT INTO projects_new (id, {col_list}) SELECT id, {col_list} FROM projects")
            self.conn.execute("DROP TABLE projects")
            self.conn.execute("ALTER TABLE projects_new RENAME TO projects")
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        finally:
            self.conn.execute("PRAGMA foreign_keys = ON")

    def _iter_all_projects_raw(self):
        rows = self.conn.execute("SELECT * FROM projects").fetchall()
        for row in rows:
            yield self._row_to_project(row)

    # ---------- 项目 ----------

    def _write_fts(self, p: Project):
        self.conn.execute("DELETE FROM project_fts WHERE rowid = ?", (p.id,))
        self.conn.execute(
            f"INSERT INTO project_fts (rowid, {', '.join(FTS_FIELDS)}) "
            f"VALUES (?, {', '.join('?' * len(FTS_FIELDS))})",
            (p.id,
             tokenize_cjk(p.project_no), tokenize_cjk(p.name), tokenize_cjk(p.code),
             tokenize_cjk(p.customer), tokenize_cjk(p.plant), tokenize_cjk(p.oem),
             tokenize_cjk(p.status), tokenize_cjk(" ".join(p.part_nos)),
             tokenize_cjk(p.keywords), tokenize_cjk(_notes_text(p)),
             tokenize_cjk(p.mold_supplier)))

    def upsert_project(self, p: Project) -> Project:
        """按 id 插入或更新（项目不再有文件夹），同步维护 FTS。返回带 id 的 Project。

        p.id 指向库里已有的项目 → 更新；p.id 有值但库里没有 → 按这个编号新建
        （回收站恢复用，保证恢复后主表 id 不变、全文索引 rowid 与主表 id 一致）；
        p.id 为空 → 自动分配新编号。
        """
        ts = now_iso()
        row = None
        if p.id:
            row = self.conn.execute(
                "SELECT id, created_at FROM projects WHERE id = ?", (p.id,)).fetchone()
        values = [getattr(p, c) or "" for c in _SCALAR_COLS]
        folder = getattr(p, "folder_rel_path", "") or ""
        p.parts = list(p.parts or [])
        p.milestones = list(p.milestones or [])
        parts_json = json.dumps([x.to_dict() for x in p.parts], ensure_ascii=False)
        ms_json = json.dumps([x.to_dict() for x in p.milestones], ensure_ascii=False)
        fee_json = json.dumps([str(x) for x in (p.mold_fee_ratios or [])], ensure_ascii=False)
        notes_json = json.dumps([x.to_dict() for x in (p.note_items or [])], ensure_ascii=False)
        # 这一行的某个清单字段读出来格式不对（见 _row_to_project）：读的时候只能按空处理，
        # 但写回时如果它仍是空的，就原样保留数据库里的原文，避免一次无关的保存把原内容覆盖掉。
        # 损坏原文只对「更新已存在的行」有效：新建（哪怕指定了编号）是新项目，
        # 不能把同编号旧项目留下的损坏原文写到它身上（删除后编号被复用时尤其如此）。
        broken = self._broken.get(p.id, {}) if row else {}
        if not p.parts and "parts" in broken:
            parts_json = broken["parts"]
        if not p.milestones and "milestones" in broken:
            ms_json = broken["milestones"]
        if not p.mold_fee_ratios and "mold_fee_ratios" in broken:
            fee_json = broken["mold_fee_ratios"]
        if not p.note_items and "note_items" in broken:
            notes_json = broken["note_items"]
        if row:
            p.id, created = row["id"], row["created_at"]
            sets = ", ".join(f"{c}=?" for c in _SCALAR_COLS)
            self.conn.execute(
                f"UPDATE projects SET {sets}, parts=?, milestones=?, mold_fee_ratios=?, "
                f"note_items=?, folder_rel_path=?, updated_at=? WHERE id=?",
                (*values, parts_json, ms_json, fee_json, notes_json, folder, ts, p.id))
        elif p.id:
            # 指定编号的新建：上面按 id 查不到，说明编号还没被占用
            placeholders = ", ".join("?" * (len(_SCALAR_COLS) + 8))
            self.conn.execute(
                f"INSERT INTO projects (id, {', '.join(_SCALAR_COLS)}, parts, milestones, "
                f"mold_fee_ratios, note_items, folder_rel_path, created_at, updated_at) "
                f"VALUES ({placeholders})",
                (p.id, *values, parts_json, ms_json, fee_json, notes_json,
                 folder, getattr(p, "created_at", "") or ts, ts))
            created = getattr(p, "created_at", "") or ts
        else:
            placeholders = ", ".join("?" * (len(_SCALAR_COLS) + 7))
            cur = self.conn.execute(
                f"INSERT INTO projects ({', '.join(_SCALAR_COLS)}, parts, milestones, "
                f"mold_fee_ratios, note_items, folder_rel_path, created_at, updated_at) VALUES ({placeholders})",
                (*values, parts_json, ms_json, fee_json, notes_json, folder,
                 getattr(p, "created_at", "") or ts, ts))
            p.id, created = cur.lastrowid, getattr(p, "created_at", "") or ts
        p.created_at, p.updated_at = created, ts
        if p.id in self._broken:
            written = {"parts": parts_json, "milestones": ms_json,
                       "mold_fee_ratios": fee_json, "note_items": notes_json}
            keep = {k: v for k, v in self._broken[p.id].items()
                    if written.get(k) == v}
            if keep:
                self._broken[p.id] = keep
            else:
                del self._broken[p.id]
        self._write_fts(p)
        self._write_part_index(p.id, parts_json)
        self.conn.commit()
        return p

    def copy_project(self, project_id: int, name: str = "") -> Project:
        """复制项目为「副本」（O6）：复制零件/节点/模具/备注，编号与状态清空，
        日期保留——用来做新项目的起点，而不是复制一份已完成项目冒充进度。
        """
        src = self.get_project(project_id)
        if src is None:
            raise ValueError("项目不存在，可能已被其他窗口删除")
        base = (src.name or src.display_name).strip() or "项目"
        wanted = (name or "").strip()
        taken = {p.name for p in self.list_projects()}
        if not wanted:
            wanted, n = f"{base} - 副本", 2
            while wanted in taken:
                wanted, n = f"{base} - 副本{n}", n + 1
        meta = src.to_meta
        meta["name"] = wanted
        meta["project_no"] = ""          # 编号是唯一标识：副本让用户自己填
        meta["code"] = ""
        meta["status"] = "未登记"
        new = Project.from_meta("", meta)
        new.id = None
        new.created_at = ""
        return self.upsert_project(new)

    def delete_project(self, project_id: int) -> None:
        self._broken.pop(project_id, None)
        self.conn.execute("DELETE FROM project_fts WHERE rowid = ?", (project_id,))
        self.conn.execute("DELETE FROM part_index WHERE project_id = ?", (project_id,))
        self.conn.execute(
            "DELETE FROM file_fts WHERE rowid IN (SELECT id FROM files WHERE project_id = ?)",
            (project_id,))
        self.conn.execute("DELETE FROM files WHERE project_id = ?", (project_id,))
        self.conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        self.conn.commit()

    def all_project_folders(self) -> set[str]:
        """有文件夹的项目的相对路径（不含没有文件夹的项目）。"""
        rows = self.conn.execute(
            "SELECT folder_rel_path FROM projects WHERE folder_rel_path <> ''").fetchall()
        return {r["folder_rel_path"] for r in rows}

    def get_project(self, project_id: int) -> Project | None:
        row = self.conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return self._row_to_project(row) if row else None

    def get_projects(self, project_ids) -> dict[int, Project]:
        """按 id 批量取项目（含文件统计），返回 {id: Project}，不存在的 id 不在结果里。

        搜索等场景一次要补齐一批项目时用，避免逐个 get_project 的 N+1 查询；
        单个项目的字段填充与 get_project 一致。
        """
        ids = list(dict.fromkeys(project_ids))   # 去重保序
        out: dict[int, Project] = {}
        # 分批绑定参数，避开 SQLite 变量数上限
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ", ".join("?" * len(chunk))
            # 项目行与文件统计分开查：直接 LEFT JOIN files 再 GROUP BY 会把
            # 项目宽行按文件数复制一遍，反而比逐个查还慢。
            stats = {
                r["project_id"]: (r["n"], r["s"]) for r in self.conn.execute(
                    f"SELECT project_id, COUNT(*) AS n, COALESCE(SUM(size), 0) AS s "
                    f"FROM files WHERE project_id IN ({marks}) GROUP BY project_id",
                    chunk)}
            for row in self.conn.execute(
                    f"SELECT * FROM projects WHERE id IN ({marks})", chunk):
                p = self._row_to_project(row, with_stats=False)
                p.file_count, p.total_size = stats.get(p.id, (0, 0))
                out[p.id] = p
        return out

    def _write_part_index(self, project_id: int, parts_json) -> None:
        """重写某项目的零件号索引行（parts_json 为即将落库的 parts 原文）。"""
        self.conn.execute("DELETE FROM part_index WHERE project_id = ?", (project_id,))
        try:
            parts = json.loads(parts_json or "[]")
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(parts, list):
            return
        for x in parts:
            if not isinstance(x, dict):
                continue
            no = str(x.get("part_no") or "").strip().casefold()
            if no:
                self.conn.execute(
                    "INSERT OR IGNORE INTO part_index (part_no, project_id) VALUES (?, ?)",
                    (no, project_id))

    def find_part_owner(self, part_no: str, exclude_id: int | None = None) -> Project | None:
        """零件号全局唯一：返回已占用该零件号的项目（走索引，一次查询）。"""
        key = str(part_no or "").strip().casefold()
        if not key:
            return None
        sql = "SELECT project_id FROM part_index WHERE part_no = ?"
        args: list = [key]
        if exclude_id is not None:
            sql += " AND project_id <> ?"
            args.append(exclude_id)
        row = self.conn.execute(sql + " ORDER BY project_id LIMIT 1", args).fetchone()
        if row is None:
            return None
        project = self.conn.execute(
            "SELECT * FROM projects WHERE id = ?", (row["project_id"],)).fetchone()
        return self._row_to_project(project, with_stats=False) if project else None

    def _mark_broken(self, row, column: str) -> None:
        """记下某个项目里格式不对的字段原文；写回时如果它仍为空就原样保留。"""
        if self._broken.get(row["id"], {}).get(column) == row[column]:
            return                      # 同一原文已记过，不要每次列表刷新都重复提示
        self._broken.setdefault(row["id"], {})[column] = row[column]
        label = {"parts": "零件清单", "milestones": "开发节点", "mold_fee_ratios": "模具费用比例",
                 "note_items": "备注"}.get(column, column)
        notify(f"项目「{row['name']}」的{label}内容格式不正确，读取时按空处理；"
               f"原内容仍保留在数据库中，未被覆盖")

    def _load_list(self, row, column: str) -> list:
        """解析清单字段。顶层不是数组（对象/字符串/数字）同样按损坏隔离：
        读取时按空处理并记下原文，写回时保留原文，不能悄悄清空。
        解析成功则清掉旧标记（外部已修复时旧原文不能再复活）。"""
        try:
            data = json.loads(row[column] or "[]")
        except (json.JSONDecodeError, TypeError):
            self._mark_broken(row, column)
            return []
        if not isinstance(data, list):
            self._mark_broken(row, column)
            return []
        marks = self._broken.get(row["id"])
        if marks and column in marks:
            del marks[column]
            if not marks:
                del self._broken[row["id"]]
        return data

    def _row_to_project(self, row: sqlite3.Row, with_stats: bool = True) -> Project:
        """数据库行转 Project 对象，零件和节点一并装配。"""
        try:
            parts = [Part.from_dict(x) for x in self._load_list(row, "parts")
                     if isinstance(x, dict)]
        except (TypeError, ValueError, AttributeError):
            parts = []
            self._mark_broken(row, "parts")
        try:
            ms = [Milestone.from_dict(x) for x in self._load_list(row, "milestones")
                  if isinstance(x, dict)]
        except (TypeError, ValueError, AttributeError):
            ms = []
            self._mark_broken(row, "milestones")
        fees = [str(x) for x in self._load_list(row, "mold_fee_ratios")
                if isinstance(x, (str, int, float)) and not isinstance(x, bool)
                and str(x).strip()]
        try:
            notes = [NoteItem.from_dict(x) for x in self._load_list(row, "note_items")
                     if isinstance(x, dict)]
        except (TypeError, ValueError, AttributeError, KeyError, IndexError):
            notes = []
            self._mark_broken(row, "note_items")
        n, size = 0, 0
        if with_stats:
            stats = self.conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(size),0) AS s FROM files WHERE project_id = ?",
                (row["id"],)).fetchone()
            n, size = stats["n"], stats["s"]
        return Project(
            id=row["id"], **{c: (row[c] or "") for c in _SCALAR_COLS},
            folder_rel_path=row["folder_rel_path"] or "",
            created_at=row["created_at"] or "", updated_at=row["updated_at"] or "",
            parts=parts, milestones=ms, mold_fee_ratios=fees, note_items=notes,
            file_count=n, total_size=size)

    # ---------- 文件 ----------

    def replace_files(self, project_id: int, entries: list[FileEntry]) -> None:
        """整体替换某项目的文件清单（扫描同步用）。"""
        self.conn.execute(
            "DELETE FROM file_fts WHERE rowid IN (SELECT id FROM files WHERE project_id = ?)",
            (project_id,))
        self.conn.execute("DELETE FROM files WHERE project_id = ?", (project_id,))
        for e in entries:
            cur = self.conn.execute(
                "INSERT INTO files (project_id, rel_path, filename, size, mtime, category, folder) "
                "VALUES (?,?,?,?,?,?,?)",
                (project_id, e.rel_path, e.filename, e.size, e.mtime, e.category, e.folder))
            e.id, e.project_id = cur.lastrowid, project_id
            self.conn.execute("INSERT INTO file_fts (rowid, filename) VALUES (?,?)",
                              (e.id, self.file_index_text(e)))
        self.conn.commit()

    def sync_files(self, project_id: int, entries: list[FileEntry]) -> tuple[int, int, int]:
        """把某项目扫描到的文件清单同步到索引，只写有差异的行。

        与 replace_files 的区别：那个整批删除重建（每条都算改动），这个按
        「路径 / 大小 / 修改时间 / 分类」比对，没变化的文件不动。
        返回 (新增, 更新, 移除) 的文件数；全部为 0 表示这个项目的文件没有任何变化。
        """
        existing = {
            r["rel_path"]: (r["id"], r["size"], r["mtime"], r["category"], r["folder"])
            for r in self.conn.execute(
                "SELECT id, rel_path, size, mtime, category, folder FROM files WHERE project_id = ?",
                (project_id,))}
        seen: set[str] = set()
        fresh: list[FileEntry] = []
        added = updated = 0
        for e in entries:
            seen.add(e.rel_path)
            old = existing.get(e.rel_path)
            if old is None:
                fresh.append(e)
            elif old[1:] != (e.size, e.mtime, e.category, e.folder):
                self.conn.execute(
                    "UPDATE files SET size=?, mtime=?, category=?, folder=? WHERE id=?",
                    (e.size, e.mtime, e.category, e.folder, old[0]))
                e.id, e.project_id = old[0], project_id
                updated += 1
            else:
                e.id, e.project_id = old[0], project_id
        removed = 0
        for rel, (fid, *_rest) in existing.items():
            if rel not in seen:
                self.conn.execute("DELETE FROM file_fts WHERE rowid = ?", (fid,))
                self.conn.execute("DELETE FROM files WHERE id = ?", (fid,))
                removed += 1
        for e in fresh:
            cur = self.conn.execute(
                "INSERT INTO files (project_id, rel_path, filename, size, mtime, category, folder) "
                "VALUES (?,?,?,?,?,?,?)",
                (project_id, e.rel_path, e.filename, e.size, e.mtime, e.category, e.folder))
            e.id, e.project_id = cur.lastrowid, project_id
            self.conn.execute("INSERT INTO file_fts (rowid, filename) VALUES (?,?)",
                              (e.id, self.file_index_text(e)))
            added += 1
        if added or updated or removed:
            self.conn.commit()
        return added, updated, removed

    def add_file(self, project_id: int, e: FileEntry) -> FileEntry:
        cur = self.conn.execute(
            "INSERT INTO files (project_id, rel_path, filename, size, mtime, category, folder) "
            "VALUES (?,?,?,?,?,?,?)",
            (project_id, e.rel_path, e.filename, e.size, e.mtime, e.category, e.folder))
        e.id, e.project_id = cur.lastrowid, project_id
        self.conn.execute("INSERT INTO file_fts (rowid, filename) VALUES (?,?)",
                          (e.id, self.file_index_text(e)))
        self.conn.commit()
        return e

    # ---------- 查询 ----------

    def list_projects(self) -> list[Project]:
        # 文件数和总大小一次聚合查出来，不再每个项目查一遍（项目多时省下大量小查询）
        stats = {
            r["project_id"]: (r["n"], r["s"]) for r in self.conn.execute(
                "SELECT project_id, COUNT(*) AS n, COALESCE(SUM(size), 0) AS s "
                "FROM files GROUP BY project_id")}
        rows = self.conn.execute(
            "SELECT * FROM projects ORDER BY project_no, name").fetchall()
        out = []
        for r in rows:
            p = self._row_to_project(r, with_stats=False)
            p.file_count, p.total_size = stats.get(p.id, (0, 0))
            out.append(p)
        return out

    def search_projects_fts(self, match_expr: str) -> list[Project]:
        # 一次 JOIN 取回项目行 + 文件统计（旧版逐 id 查项目、再逐个查文件统计，
        # 命中多少项目就是 2 倍条数的小查询）；仍按 FTS rank 排序。
        # 文件统计用聚合子查询一次算好再 JOIN：直接 LEFT JOIN files 明细
        # 再 GROUP BY 会把项目宽行按文件数复制，反而更慢。
        rows = self.conn.execute(
            """SELECT p.*, COALESCE(s.n, 0) AS _file_count,
                      COALESCE(s.s, 0) AS _total_size
               FROM project_fts
               JOIN projects p ON p.id = project_fts.rowid
               LEFT JOIN (SELECT project_id, COUNT(*) AS n,
                                 COALESCE(SUM(size), 0) AS s
                          FROM files GROUP BY project_id) s
                      ON s.project_id = p.id
               WHERE project_fts MATCH ?
               ORDER BY rank""",
            (match_expr,)).fetchall()
        out = []
        for row in rows:
            p = self._row_to_project(row, with_stats=False)
            p.file_count, p.total_size = row["_file_count"], row["_total_size"]
            out.append(p)
        return out

    def search_file_rows(self, match_expr: str, limit: int = 50000) -> list[sqlite3.Row]:
        """文件名命中的原始行（项目 id / 相对路径 / 文件名），按相关度排序，调用方自行按项目归并。"""
        return self.conn.execute(
            """SELECT f.project_id, f.rel_path, f.filename
               FROM file_fts JOIN files f ON f.id = file_fts.rowid
               WHERE file_fts MATCH ? ORDER BY rank LIMIT ?""",
            (match_expr, limit)).fetchall()

    def search_files_fts(self, match_expr: str, limit: int = 500) -> list[FileEntry]:
        rows = self.conn.execute(
            """SELECT f.id, f.project_id, f.rel_path, f.filename, f.size, f.mtime,
                      f.category, f.folder
               FROM file_fts JOIN files f ON f.id = file_fts.rowid
               WHERE file_fts MATCH ? ORDER BY rank LIMIT ?""",
            (match_expr, limit)).fetchall()
        # 所属项目批量取回，不再逐个 get_project
        proj_cache = self.get_projects([r["project_id"] for r in rows])
        out = []
        for r in rows:
            pid = r["project_id"]
            out.append(FileEntry(
                id=r["id"], project_id=pid, rel_path=r["rel_path"],
                filename=r["filename"], size=r["size"], mtime=r["mtime"],
                category=r["category"], folder=r["folder"],
                project=proj_cache.get(pid)))
        return out
