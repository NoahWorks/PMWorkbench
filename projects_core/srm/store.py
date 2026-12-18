"""SQLite 存储层：索引-实体分离，数据库可随时重建。"""
from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .client import (ProcessRow, ProcessDetail, StageItem,
                     SIGNATURE_FIELDS, process_signature)
from . import changes as changes_mod
from .. import trash

#: 门户已删除的零件进回收站时用的类型
TRASH_KIND = "srm_process"
#: 回收站里存放门户零件数据的文件名（与 meta.json 同目录）
SRM_DB_NAME = "valeo_srm.sqlite"

SCHEMA = """
CREATE TABLE IF NOT EXISTS pqa_process (
    process_id      TEXT PRIMARY KEY,
    project         TEXT, type TEXT, part_no TEXT, part_desc TEXT, rev_level TEXT,
    orgaloc         TEXT, supplier TEXT,
    vrf             TEXT, tooling_launch TEXT, supplier_fpdr TEXT, is_validation TEXT,
    soco            TEXT, svrf TEXT, desv TEXT, prov TEXT, sisv TEXT, pqag TEXT, sl TEXT,
    pqa_process_no  TEXT, part_name TEXT, has_electronics TEXT,
    segment_code    TEXT, complexity TEXT,
    soco_date TEXT, svrf_date TEXT, desv_date TEXT, prov_date TEXT,
    sisv_date TEXT, pqag_date TEXT, sl_date TEXT,
    soco_id TEXT, svrf_id TEXT, desv_id TEXT, prov_id TEXT, sisv_id TEXT, pqag_id TEXT, sl_id TEXT,
    fetched_at      TEXT
);

CREATE TABLE IF NOT EXISTS pqa_item (
    item_id     TEXT,
    process_id  TEXT,
    stage       TEXT,
    seq         TEXT,
    name        TEXT,
    performed_at TEXT,
    status      TEXT,
    action_date TEXT,
    deadline    TEXT,
    plan_date   TEXT,
    url         TEXT,
    fetched_at  TEXT,
    PRIMARY KEY (process_id, stage, item_id, seq)
);

-- 用户手填的「计划完成时间」单独存一份：同步重写事项时永远以它为准，
-- 不随门户数据被删掉，也不会被自动计算值覆盖。
CREATE TABLE IF NOT EXISTS pqa_item_manual (
    process_id  TEXT NOT NULL,
    stage       TEXT NOT NULL,
    item_id     TEXT NOT NULL,
    seq         TEXT NOT NULL,
    plan_date   TEXT NOT NULL,
    PRIMARY KEY (process_id, stage, item_id, seq)
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS idx_item_process ON pqa_item(process_id);
CREATE INDEX IF NOT EXISTS idx_proc_part ON pqa_process(part_no);
"""


def _text(value) -> str:
    """落库文本归一：None 转空串，整数 / 整数型浮点转数字串，日期转 ISO。

    门户抓来的都是字符串，但老库、回收站恢复、外部调用可能带 None 或数字；
    原样落库会让后续比较、排序、导出在类型上互相打架。
    """
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _stage_value(mapping, key: str) -> str:
    """按阶段名取 stageId / 阶段日期，键名大小写不敏感（SoCo 与 soco 等价）。"""
    if not isinstance(mapping, dict):
        return ""
    if key in mapping:
        return _text(mapping[key]).strip()
    upper = key.upper()
    for k, v in mapping.items():
        if str(k).strip().upper() == upper:
            return _text(v).strip()
    return ""


class StoreWriteError(RuntimeError):
    """门户数据整批写入失败，已整体回滚。信息是面向用户的中文说明。"""


def _reason(exc: BaseException) -> str:
    """把写入异常压成一句中文原因（不出现英文原文与堆栈）。"""
    if isinstance(exc, sqlite3.OperationalError):
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            return "数据库正被占用"
        if "disk" in text or "full" in text:
            return "磁盘空间不足"
        return "数据库无法写入"
    if isinstance(exc, sqlite3.Error):
        return "数据库写入失败"
    if isinstance(exc, PermissionError):
        return "没有写入权限"
    if isinstance(exc, OSError):
        return "文件无法写入"
    if isinstance(exc, ValueError):
        return str(exc) or "数据不完整"
    return "写入失败"


#: 门户库结构版本。SCHEMA 或 _migrate 有改动时加一，老库下次打开会重跑建表。
_SCHEMA_VERSION = "2"


class Store:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path, timeout=10)
        self.conn.row_factory = sqlite3.Row
        # 与 ProjectDatabase 对齐：同步时后台线程写、界面线程读，不加 WAL 容易
        # database is locked（门户抓取线程 + 页面刷新会撞车）
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=15000")
        # DDL 只在 schema 版本不一致时执行：每次构造都跑 executescript 会拿写锁，
        # 后台同步线程与界面刷新恰好同时开库时会互相等待。
        try:
            row = self.conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()
            current = row["value"] if row else None
        except sqlite3.Error:
            current = None
        if current != _SCHEMA_VERSION:
            self.conn.executescript(SCHEMA)
            self._migrate()
            changes_mod.ensure_schema(self.conn)
            self.conn.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version',?)",
                (_SCHEMA_VERSION,))
            self.conn.commit()

    def _migrate(self):
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(pqa_item)")}
        if "plan_date" not in cols:   # 老库补列：手动填的计划完成时间
            self.conn.execute("ALTER TABLE pqa_item ADD COLUMN plan_date TEXT DEFAULT ''")
        if "url" not in cols:         # 老库补列：事项门户页地址
            self.conn.execute("ALTER TABLE pqa_item ADD COLUMN url TEXT DEFAULT ''")

    def close(self):
        self.conn.close()

    # ---- meta ----
    def set_meta(self, key: str, value: str):
        self.conn.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (_text(key), _text(value)))
        self.conn.commit()

    def get_meta(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?",
                                (_text(key),)).fetchone()
        if not row or row["value"] is None:
            return default
        return _text(row["value"])

    # ---- 写入 ----
    def save(self, rows: list[ProcessRow], details: dict[str, ProcessDetail],
             items: dict[str, dict[str, list[StageItem]]]) -> tuple[int, int]:
        """整批写入抓取结果（全有或全无）。返回 (写入的零件数, 写入的事项数)。

        写入规则（都是为了不丢数据）：
        - 抓取失败的零件（不在 details 里）整行跳过：不动它已有的明细与手填计划时间；
        - 只重写本次真正抓到的阶段：没抓到的阶段保留原有事项，不再整段删除
          （门户某阶段取不到 stageId / 解析失败时，不会把该阶段的事项删掉）；
        - 手填的 plan_date 先存进独立的手填表，再按「阶段+事项编号+序号」精确回填；
          门户重排序号时按「阶段+事项编号」兜底，且只在唯一匹配时才用（同一个键下
          只有一条手填记录、本次该键只对应一个新事项）；事项编号为空的事项不参与兜底；
        - 未确认的阶段（页面正常但没能确认有没有事项）不动原有事项：既不新增也不清空；
        - 任何一步出错都整体回滚：数据库保持写入前的样子，并抛 StoreWriteError（中文原因）。
        """
        now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        # 详情 / 事项表的键统一成字符串流程号：调用方用整数键时也能对上
        details = {_text(k).strip(): v for k, v in (details or {}).items()}
        items = {_text(k).strip(): v for k, v in (items or {}).items()}
        rows = list(rows or [])
        proc_n = item_n = 0
        cur = self.conn.cursor()
        cur.execute("SAVEPOINT srm_sync")
        try:
            before_change_snapshot = changes_mod.snapshot(cur)
            for r in rows:
                pid = _text(getattr(r, "process_id", "")).strip()
                # 抓取失败的零件不在 details 里：整行跳过，保留上次的零件名 / 阶段日期，
                # 不能拿空对象覆盖（曾导致取消一次同步就把字段写成空串）
                if pid not in details:
                    continue
                if not pid:
                    raise ValueError("零件的流程号为空，详情数据不完整")
                d = details[pid]
                if d is None:
                    raise ValueError(f"零件 {getattr(r, 'part_no', '') or pid} 的详情数据不完整")
                stage_ids = getattr(r, "stage_ids", None)
                stage_dates = getattr(d, "stage_dates", None)
                # 先把库里现有的手填值备份到独立的手填表（该表不随同步删除）
                cur.execute(
                    "INSERT OR REPLACE INTO pqa_item_manual "
                    "(process_id, stage, item_id, seq, plan_date) "
                    "SELECT process_id, stage, item_id, seq, plan_date FROM pqa_item "
                    "WHERE process_id=? AND IFNULL(plan_date,'')<>''", (pid,))
                cur.execute("""
                    INSERT INTO pqa_process (
                        process_id, project, type, part_no, part_desc, rev_level, orgaloc, supplier,
                        vrf, tooling_launch, supplier_fpdr, is_validation,
                        soco, svrf, desv, prov, sisv, pqag, sl,
                        pqa_process_no, part_name, has_electronics, segment_code, complexity,
                        soco_date, svrf_date, desv_date, prov_date, sisv_date, pqag_date, sl_date,
                        soco_id, svrf_id, desv_id, prov_id, sisv_id, pqag_id, sl_id, fetched_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(process_id) DO UPDATE SET
                        project=excluded.project, type=excluded.type, part_no=excluded.part_no,
                        part_desc=excluded.part_desc, rev_level=excluded.rev_level,
                        orgaloc=excluded.orgaloc, supplier=excluded.supplier,
                        vrf=excluded.vrf, tooling_launch=excluded.tooling_launch,
                        supplier_fpdr=excluded.supplier_fpdr, is_validation=excluded.is_validation,
                        soco=excluded.soco, svrf=excluded.svrf, desv=excluded.desv,
                        prov=excluded.prov, sisv=excluded.sisv, pqag=excluded.pqag, sl=excluded.sl,
                        pqa_process_no=excluded.pqa_process_no, part_name=excluded.part_name,
                        has_electronics=excluded.has_electronics, segment_code=excluded.segment_code,
                        complexity=excluded.complexity,
                        soco_date=excluded.soco_date, svrf_date=excluded.svrf_date,
                        desv_date=excluded.desv_date, prov_date=excluded.prov_date,
                        sisv_date=excluded.sisv_date, pqag_date=excluded.pqag_date, sl_date=excluded.sl_date,
                        soco_id=excluded.soco_id, svrf_id=excluded.svrf_id, desv_id=excluded.desv_id,
                        prov_id=excluded.prov_id, sisv_id=excluded.sisv_id, pqag_id=excluded.pqag_id,
                        sl_id=excluded.sl_id, fetched_at=excluded.fetched_at
                """, (
                    pid,
                    *(_text(getattr(r, name, "")).strip() for name in (
                        "project", "type", "part_no", "part_desc", "rev_level", "orgaloc",
                        "supplier", "vrf", "tooling_launch", "supplier_fpdr", "is_validation",
                        "soco", "svrf", "desv", "prov", "sisv", "pqag", "sl")),
                    *(_text(getattr(d, name, "")).strip() for name in (
                        "pqa_process_no", "part_name", "has_electronics", "segment_code",
                        "complexity")),
                    *(_stage_value(stage_dates, key) for key in (
                        "SoCo", "SVRF", "DESV", "PROV", "SISV", "PQAG", "SL")),
                    *(_stage_value(stage_ids, key) for key in (
                        "SoCo", "SVRF", "DESV", "PROV", "SISV", "PQAG", "SL")),
                    now,
                ))
                proc_n += 1
                stages = items.get(pid) or {}
                if not isinstance(stages, dict):
                    raise ValueError(
                        f"零件 {getattr(r, 'part_no', '') or pid} 的事项数据格式不正确")
                if not stages:
                    # 本次没有抓到任何阶段（数据没变的零件）：不动它的明细，保留原有事项
                    continue
                # 手填值索引：精确（阶段+事项编号+序号）优先。
                # 兜底只在「唯一匹配」时才用：同一个（阶段+事项编号）下只有一条手填记录、
                # 且本次该键只对应一个新事项，才认为是门户重排了序号；否则宁可留空，
                # 也不把值串到别的事项上（事项编号为空的事项一律不参与兜底）。
                manual: dict[tuple, str] = {}
                loose_groups: dict[tuple, list[str]] = {}
                for row in cur.execute(
                        "SELECT stage, item_id, seq, plan_date FROM pqa_item_manual "
                        "WHERE process_id=?", (pid,)).fetchall():
                    m_stage = _text(row["stage"]).strip().upper()
                    m_item = _text(row["item_id"]).strip()
                    m_seq = _text(row["seq"]).strip()
                    m_plan = _text(row["plan_date"]).strip()
                    manual[(m_stage, m_item, m_seq)] = m_plan
                    if m_item:
                        loose_groups.setdefault((m_stage, m_item), []).append(m_plan)
                loose = {k: v[0] for k, v in loose_groups.items() if len(v) == 1}
                # 阶段名统一大写：外部传 "desv" 时不能存成与汇总口径不一致的阶段
                stages = {_text(stage).strip().upper(): its
                          for stage, its in stages.items()}
                # 本次每个（阶段+事项编号）出现几次：超过一次就不能靠兜底猜
                appear: dict[tuple, int] = {}
                for stage, its in stages.items():
                    if not isinstance(its, (list, tuple)):
                        continue
                    for it in its:
                        item_id = _text(getattr(it, "item_id", "")).strip()
                        if item_id:
                            key = (stage, item_id)
                            appear[key] = appear.get(key, 0) + 1
                # 只重写本次真正抓到、且已确认的阶段；未确认的阶段（页面正常但没能确认
                # 有没有事项）与没抓到的阶段一样保留原有事项（不再整段删除）
                for stage, its in stages.items():
                    if getattr(its, "confirmed", True) is False:
                        continue
                    cur.execute("DELETE FROM pqa_item WHERE process_id=? AND stage=?",
                                (pid, stage))
                for stage, its in stages.items():
                    if not isinstance(its, (list, tuple)):
                        raise ValueError(
                            f"零件 {getattr(r, 'part_no', '') or pid} 的 {stage} 阶段数据格式不正确")
                    if getattr(its, "confirmed", True) is False:
                        continue
                    for it in its:
                        item_id = _text(getattr(it, "item_id", "")).strip()
                        seq = _text(getattr(it, "seq", "")).strip()
                        plan = manual.get((stage, item_id, seq))
                        if plan is None and item_id:
                            key = (stage, item_id)
                            if key in loose and appear.get(key, 0) == 1:
                                plan = loose[key]
                        cur.execute("""INSERT OR REPLACE INTO pqa_item
                            (item_id, process_id, stage, seq, name, performed_at, status, action_date,
                             deadline, plan_date, url, fetched_at)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                                    (item_id, pid, stage, seq,
                                     _text(getattr(it, "name", "")).strip(),
                                     _text(getattr(it, "performed_at", "")).strip(),
                                     _text(getattr(it, "status", "")).strip(),
                                     _text(getattr(it, "action_date", "")).strip(),
                                     _text(getattr(it, "deadline", "")).strip(),
                                     _text(plan).strip(),
                                     _text(getattr(it, "url", "")).strip(), now))
                        item_n += 1
            cur.execute("INSERT INTO meta(key,value) VALUES('last_fetch',?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (now,))
            # 与主数据同一事务：旧库首次只建基线；后续无实际差异不新增批次。
            after_change_snapshot = changes_mod.snapshot(cur)
            changes_mod.record_save(cur, before_change_snapshot, after_change_snapshot, now)
            cur.execute("RELEASE SAVEPOINT srm_sync")
            self.conn.commit()
        except Exception as exc:                   # noqa: BLE001  整体回滚，不留半截数据
            try:
                cur.execute("ROLLBACK TO SAVEPOINT srm_sync")
                cur.execute("RELEASE SAVEPOINT srm_sync")
            except sqlite3.Error:
                pass
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass
            raise StoreWriteError(
                f"门户数据保存失败，已整体取消本次写入（{_reason(exc)}）") from exc
        return proc_n, item_n

    # ---- 读取 ----
    def signatures(self) -> dict[str, tuple]:
        """上次抓到的指纹表，用于增量同步：指纹一致就跳过明细抓取。

        与 ValeoClient.signature 共用 process_signature：字段表、阶段 ID
        全量输出与类型归一完全一致，同一零件两边算出的指纹必然可比。
        """
        out: dict[str, tuple] = {}
        for row in self.conn.execute("SELECT * FROM pqa_process"):
            keys = set(row.keys())
            values = {name: (row[name] if name in keys else "")
                      for name in SIGNATURE_FIELDS}
            ids = {name: (row[col + "_id"] if col + "_id" in keys else "")
                   for col, name in (("soco", "SoCo"), ("svrf", "SVRF"),
                                     ("desv", "DESV"), ("prov", "PROV"),
                                     ("sisv", "SISV"), ("pqag", "PQAG"), ("sl", "SL"))}
            out[_text(row["process_id"]).strip()] = process_signature(values, ids)
        return out

    def processes(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM pqa_process ORDER BY project, part_no").fetchall()

    def processes_without_item_url(self) -> set[str]:
        """明细里还没有门户地址的零件（老版本同步的数据要补抓一次）。"""
        rows = self.conn.execute(
            "SELECT DISTINCT process_id FROM pqa_item WHERE IFNULL(url,'')=''")
        return {_text(r["process_id"]).strip() for r in rows}

    def stage_ids(self, process_id: str) -> dict[str, str]:
        """该零件各阶段的 stageId（门户阶段页地址要用）。"""
        row = self.conn.execute(
            "SELECT soco_id, svrf_id, desv_id, prov_id, sisv_id, pqag_id, sl_id "
            "FROM pqa_process WHERE process_id=?", (process_id,)).fetchone()
        if not row:
            return {}
        return {k: _text(row[k]).strip() for k in
                ("soco_id", "svrf_id", "desv_id", "prov_id", "sisv_id", "pqag_id", "sl_id")}

    def items(self, process_id: str | None = None) -> list[sqlite3.Row]:
        if process_id:
            return self.conn.execute("SELECT * FROM pqa_item WHERE process_id=? ORDER BY stage, CAST(seq AS INTEGER)",
                                     (_text(process_id).strip(),)).fetchall()
        return self.conn.execute("SELECT * FROM pqa_item ORDER BY process_id, stage, CAST(seq AS INTEGER)").fetchall()

    def set_plan_date(self, process_id: str, stage: str, item_id: str, seq: str, value: str):
        """手动设置某事项的计划完成时间；传空字符串表示恢复自动计算。

        手填值同时写进独立的手填表（pqa_item_manual）：同步重写事项时永远以它为准，
        不会被自动计算值覆盖，也不会因为一次抓取失败而丢失。
        """
        raw = _text(value).strip()
        if raw in ("", "—"):
            value = ""
        else:
            parsed = parse_date(raw)
            if parsed is None:
                raise ValueError("计划完成时间格式不正确，请按 2026-12-01 填写；留空表示自动计算")
            value = parsed.isoformat()
        process_id = _text(process_id).strip()
        stage = _text(stage).strip().upper()
        item_id = _text(item_id).strip()
        seq = _text(seq).strip()
        self.conn.execute(
            "UPDATE pqa_item SET plan_date=? WHERE process_id=? AND stage=? AND item_id=? AND seq=?",
            (value, process_id, stage, item_id, seq))
        if value:
            self.conn.execute(
                "INSERT INTO pqa_item_manual (process_id, stage, item_id, seq, plan_date) "
                "VALUES (?,?,?,?,?) ON CONFLICT(process_id, stage, item_id, seq) "
                "DO UPDATE SET plan_date=excluded.plan_date",
                (process_id, stage, item_id, seq, value))
        else:
            self.conn.execute(
                "DELETE FROM pqa_item_manual WHERE process_id=? AND stage=? AND item_id=? AND seq=?",
                (process_id, stage, item_id, seq))
        self.conn.commit()

    def stats(self) -> dict:
        p = self.conn.execute("SELECT COUNT(*) c FROM pqa_process").fetchone()["c"]
        i = self.conn.execute("SELECT COUNT(*) c FROM pqa_item").fetchone()["c"]
        return {"processes": p, "items": i, "last_fetch": self.get_meta("last_fetch", "从未")}

    # ---- 门户变更中心（只读查询；导出不会修改门户或主数据） ----
    def change_batches(self, limit: int = 100) -> list[dict]:
        """最近的实际变更同步批次，最新在前；首次基线不在列表中。"""
        return changes_mod.batches(self.conn, limit)

    def changes(self, batch_id: int | None = None, change_type: str = "",
                stage: str = "", part_no: str = "") -> list[dict]:
        """查询批次内或全部变更，可按类型、阶段、零件号筛选。"""
        return changes_mod.events(self.conn, batch_id, change_type, stage, part_no)

    # 更明确的别名，便于外部集成方按“事件”理解返回结构。
    change_events = changes

    def change_trends(self, reference_date=None, weeks: int = 4) -> dict:
        """近四周门户新增/完成/逾期趋势，不读取或计算 CPK。"""
        return changes_mod.trends(self.conn, reference_date, weeks)

    def export_change_batch(self, batch_id: int, path: str) -> int:
        """导出指定批次 Excel，返回清单行数。"""
        return changes_mod.export_batch(self.conn, batch_id, path)

    def export_week_changes(self, path: str, reference_date=None) -> int:
        """导出参考日期所在自然周（周一至周日）的 Excel 变更清单。"""
        return changes_mod.export_week(self.conn, path, reference_date)

    # ---- 清理：门户里已删除的零件 ----
    def _snapshot_process(self, process_id: str) -> dict:
        """一个流程的完整快照（零件行 + 事项 + 手填计划时间），用于进回收站与恢复。"""
        proc = self.conn.execute("SELECT * FROM pqa_process WHERE process_id=?",
                                 (process_id,)).fetchone()
        items = self.conn.execute("SELECT * FROM pqa_item WHERE process_id=?",
                                  (process_id,)).fetchall()
        manual = self.conn.execute("SELECT * FROM pqa_item_manual WHERE process_id=?",
                                   (process_id,)).fetchall()
        return {
            "process": {k: proc[k] for k in proc.keys()} if proc else {},
            "items": [{k: r[k] for k in r.keys()} for r in items],
            "manual": [{k: r[k] for k in r.keys()} for r in manual],
        }

    def prune_missing(self, keep_ids, root=None) -> dict:
        """把本机库里已不在门户总表里的流程移出（先进回收站，可恢复）。

        只有在「总表完整抓取成功、且本次没有任何零件失败」的前提下才允许调用：
        抓取失败、取消、总表被截断时调用它会误删，调用方负责判断。

        返回 {"removed": 移出的流程数, "recoverable": 进了回收站的流程数}。
        任何一步失败都整体回滚：库里保持原样，已经放进回收站的条目会被撤回。
        """
        if keep_ids is None:
            # None 是调用方没拿到总表，不是「门户里一个零件都没有」：拒绝误删
            raise ValueError("未提供门户总表流程号，已取消清理")
        if isinstance(keep_ids, (str, bytes)):
            keep_ids = [keep_ids.decode("utf-8", "ignore")
                        if isinstance(keep_ids, bytes) else keep_ids]
        keep = {_text(x).strip() for x in keep_ids}
        rows = self.conn.execute(
            "SELECT process_id, part_no, project FROM pqa_process").fetchall()
        gone = [r for r in rows if _text(r["process_id"]).strip() not in keep]
        if not gone:
            return {"removed": 0, "recoverable": 0}
        metas: list[dict] = []
        cur = self.conn.cursor()
        cur.execute("SAVEPOINT srm_prune")
        try:
            for r in gone:
                pid = r["process_id"]
                data = self._snapshot_process(pid)
                if root is not None:
                    title = f"{r['part_no'] or pid}　{r['project'] or ''}".strip()
                    metas.append(trash.put(root, TRASH_KIND, title, data, by="门户同步"))
                cur.execute("DELETE FROM pqa_item WHERE process_id=?", (pid,))
                cur.execute("DELETE FROM pqa_item_manual WHERE process_id=?", (pid,))
                cur.execute("DELETE FROM pqa_process WHERE process_id=?", (pid,))
            cur.execute("RELEASE SAVEPOINT srm_prune")
            self.conn.commit()
        except Exception as exc:                   # noqa: BLE001  整体回滚，不留半截数据
            try:
                cur.execute("ROLLBACK TO SAVEPOINT srm_prune")
                cur.execute("RELEASE SAVEPOINT srm_prune")
            except sqlite3.Error:
                pass
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass
            for m in metas:
                try:
                    trash.rollback(root, m)
                except Exception:                  # noqa: BLE001  撤回失败不影响主数据
                    pass
            raise StoreWriteError(
                f"门户已删除零件的清理未完成，已全部保留（{_reason(exc)}）") from exc
        return {"removed": len(gone), "recoverable": len(metas)}

    def restore_process(self, data: dict) -> None:
        """从回收站把一个流程放回本机库。

        快照里缺失的已知字段补空串（不留 NULL，后续比较 / 导出口径一致），
        未知字段当前库结构存不下、只能忽略；值统一归一为文本。
        """
        if not isinstance(data, dict):
            raise ValueError("回收站条目内容不完整，无法恢复")
        proc = data.get("process") if isinstance(data.get("process"), dict) else {}
        pid = _text(proc.get("process_id")).strip()
        if not pid:
            raise ValueError("回收站条目内容不完整，无法恢复")
        if self.conn.execute("SELECT 1 FROM pqa_process WHERE process_id=?",
                             (pid,)).fetchone():
            raise ValueError("该零件已重新同步回本机库，无需恢复")
        cols = [r["name"] for r in self.conn.execute("PRAGMA table_info(pqa_process)")]
        cur = self.conn.cursor()
        cur.execute("SAVEPOINT srm_restore")
        try:
            cur.execute(
                f"INSERT INTO pqa_process ({','.join(cols)}) "
                f"VALUES ({','.join('?' * len(cols))})",
                [pid if c == "process_id" else _text(proc.get(c)) for c in cols])
            icols = [r["name"] for r in self.conn.execute("PRAGMA table_info(pqa_item)")]
            for it in data.get("items") or []:
                if not isinstance(it, dict):
                    continue
                row = {**it, "process_id": pid,
                       "stage": _text(it.get("stage")).strip().upper()}
                cur.execute(
                    f"INSERT OR REPLACE INTO pqa_item ({','.join(icols)}) "
                    f"VALUES ({','.join('?' * len(icols))})",
                    [_text(row.get(c)) for c in icols])
            mcols = [r["name"] for r in self.conn.execute("PRAGMA table_info(pqa_item_manual)")]
            for m in data.get("manual") or []:
                if not isinstance(m, dict) or not _text(m.get("plan_date")).strip():
                    continue
                row = {**m, "process_id": pid,
                       "stage": _text(m.get("stage")).strip().upper()}
                cur.execute(
                    f"INSERT OR REPLACE INTO pqa_item_manual ({','.join(mcols)}) "
                    f"VALUES ({','.join('?' * len(mcols))})",
                    [_text(row.get(c)) for c in mcols])
            cur.execute("RELEASE SAVEPOINT srm_restore")
            self.conn.commit()
        except Exception as exc:                   # noqa: BLE001
            try:
                cur.execute("ROLLBACK TO SAVEPOINT srm_restore")
                cur.execute("RELEASE SAVEPOINT srm_restore")
            except sqlite3.Error:
                pass
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass
            raise StoreWriteError(f"零件恢复未完成（{_reason(exc)}）") from exc


def _restore_srm_process(root, data, files):
    """回收站里「门户零件」的恢复方法。"""
    store = Store(str(Path(root) / SRM_DB_NAME))
    try:
        store.restore_process(data)
    finally:
        store.close()


trash.register(TRASH_KIND, _restore_srm_process)


LEAD_DAYS = 18          # 计划完成时间 = 截止日往前 18 天（15~20 天区间的中位）
LEAD_MIN, LEAD_MAX = 15, 20


def parse_date(text: str) -> date | None:
    """严格解析日期：必须写全「年-月-日」（2026-12-01 / 2026/12/1 / 20261201）。

    缺日（2026-12）与缺年（12/01）一律判为非法并返回 None —— 猜出来的日期会让
    计划完成时间、倒计时与逾期判定全部跟着错。
    """
    if isinstance(text, datetime):
        return text.date()
    if isinstance(text, date):
        return text
    if not text:
        return None
    txt = _text(text).strip().replace("-", "/").replace(".", "/")
    for fmt in ("%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(txt, fmt).date()
        except ValueError:
            continue
    return None


def auto_plan_date(deadline: str, today: date | None = None) -> str:
    """按截止日倒推计划完成时间。已进入窗口或已过期时，取今天（过期取截止日）。"""
    d = parse_date(deadline)
    if d is None:
        return ""
    if isinstance(today, datetime):
        today = today.date()
    t = today or date.today()
    plan = d - timedelta(days=LEAD_DAYS)
    if plan < t:
        plan = t if d >= t else d
    return plan.isoformat()


def _item_get(item, key) -> str:
    """读事项字段：dict 缺键 / 老库缺列时回空串。"""
    try:
        return _text(item[key])
    except (KeyError, IndexError, TypeError):
        return ""


def plan_of(item, today: date | None = None) -> tuple[str, bool]:
    """返回 (计划完成时间, 是否手动)。手动优先，没有则按截止日自动算。

    手填值若是合法日期统一成 ISO 写法；认不出的手填值原样返回，
    不悄悄改成自动值（那会掩盖数据问题）。
    """
    manual = _item_get(item, "plan_date").strip()
    if manual:
        parsed = parse_date(manual)
        return (parsed.isoformat() if parsed else manual), True
    return auto_plan_date(_item_get(item, "deadline"), today), False
