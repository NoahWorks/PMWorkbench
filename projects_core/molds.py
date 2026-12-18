"""独立模具开发台账与启动单 / 邮件快照留档。

数据不写入 projects.db：

    <数据根目录>/_模具/molds.json
    <数据根目录>/_模具快照/<模具 id>/001_原文件名

模具记录只能归档，不能永久删除；快照只复制、不解析，也绝不删除源文件。
"""

from __future__ import annotations

import copy
import hashlib
import os
import re
import shutil
import threading
import uuid
from datetime import date, datetime
from pathlib import Path

from .jsonstore import dump_json, file_lock, load_json

DATA_DIR = "_模具"
DATA_FILENAME = "molds.json"
SNAPSHOT_DIR = "_模具快照"
SNAPSHOT_KINDS = ("启动单", "邮件快照")
STATUS_ARCHIVED = "已归档"
STATUS_COMPLETED = "已完成"
STATUS_OVERDUE = "已延误"
STATUS_DUE_SOON = "7天内到期"
STATUS_DEVELOPING = "开发中"
STATUSES = (STATUS_ARCHIVED, STATUS_COMPLETED, STATUS_OVERDUE,
            STATUS_DUE_SOON, STATUS_DEVELOPING)

TEXT_FIELDS = (
    "project_name", "project_id", "part_no", "part_name", "mold_no", "mold_name",
    "supplier", "start_date", "planned_date", "actual_date", "t0_date", "remark",
)
DATE_FIELDS = {
    "start_date": "启动日期",
    "planned_date": "计划完成",
    "actual_date": "实际完成",
    "t0_date": "T0日期",
}
_ID_RE = re.compile(r"^M[0-9a-f]{12}$")
_SNAPSHOT_ID_RE = re.compile(r"^S[0-9a-f]{12}$")

# 多个 MoldStore 实例可能同时存在；进程内串行化读-改-写，
# 再配合保存前的签名检查，避免旧实例覆盖新记录。
_LOCK = threading.RLock()


def _text(value, field: str) -> str:
    """界面 payload 全部按字符串处理；异常类型不能静默变成 'None' 等文本。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field}必须是字符串")
    return value.strip()


def _date(value, field: str) -> tuple[str, date | None]:
    text = _text(value, field)
    if not text:
        return "", None
    try:
        parsed = date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field}日期无效：{text!r}，请使用 YYYY-MM-DD 并填写真实日期") from exc
    # fromisoformat 目前只接受完整 ISO 日期；再固定输出，避免今后接受其他形态。
    return parsed.isoformat(), parsed


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _today(value: date | None) -> date:
    if value is None:
        return date.today()
    if not isinstance(value, date):
        raise ValueError("统计日期必须是 date 对象")
    return value


def status_of(record: dict, today: date | None = None) -> str:
    """按统一口径计算显示状态；归档记录不参与其他状态。"""
    if record.get("archived") is True:
        return STATUS_ARCHIVED
    actual_text = _text(record.get("actual_date"), "实际完成")
    if actual_text:
        _date(actual_text, "实际完成")
        return STATUS_COMPLETED
    planned_text = _text(record.get("planned_date"), "计划完成")
    if planned_text:
        _, planned = _date(planned_text, "计划完成")
        days = (planned - _today(today)).days
        if days < 0:
            return STATUS_OVERDUE
        if days <= 7:
            return STATUS_DUE_SOON
    return STATUS_DEVELOPING


def kpis(records: list[dict], today: date | None = None) -> dict[str, int]:
    """总数含归档；其余四项均只统计未归档记录，与 status_of 完全一致。"""
    result = {"total": len(records), "developing": 0, "completed": 0,
              "due_soon": 0, "overdue": 0, "archived": 0}
    keys = {
        STATUS_DEVELOPING: "developing", STATUS_COMPLETED: "completed",
        STATUS_DUE_SOON: "due_soon", STATUS_OVERDUE: "overdue",
        STATUS_ARCHIVED: "archived",
    }
    for record in records:
        result[keys[status_of(record, today)]] += 1
    return result


def _clean_payload(payload: dict) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise ValueError("模具数据必须是字典")
    unknown = sorted(set(payload) - set(TEXT_FIELDS))
    if unknown:
        raise ValueError(f"不支持的模具字段：{'、'.join(unknown)}")
    result = {key: _text(payload.get(key, ""), key) for key in TEXT_FIELDS}
    for key, label in DATE_FIELDS.items():
        result[key], _ = _date(result[key], label)
    if not result["mold_no"] and not result["mold_name"]:
        raise ValueError("模具编号、模具名称至少填写一项")
    if result["actual_date"] and not result["t0_date"]:
        result["t0_date"] = result["actual_date"]
    return result


class MoldStore:
    """模具 JSON 台账。所有公开读取均返回副本，调用方不能绕过原子保存。"""

    def __init__(self, root: Path | str):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.data_dir = self.root / DATA_DIR
        self.path = self.data_dir / DATA_FILENAME
        self.snapshot_root = self.root / SNAPSHOT_DIR
        self._items: list[dict] = []
        self._sig: tuple | None = None
        self._load()

    def _signature(self):
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _load(self) -> None:
        sig = self._signature()       # 读前取签名，读期间被改过下次会重读
        data, error = load_json(
            self.path, {"version": 1, "items": []}, label="模具台账",
            check=lambda x: isinstance(x, dict) and isinstance(x.get("items"), list))
        if error:
            raise ValueError(f"{error}；为避免覆盖原数据，本次未保存任何修改")
        items: list[dict] = []
        seen: set[str] = set()
        for index, raw in enumerate(data["items"], 1):
            record = self._read_record(raw, index)
            if record["id"] in seen:
                # 重复 id 会让编辑/归档误伤另一条记录，按台账损坏处理
                raise ValueError(f"模具台账存在重复 ID：{record['id']}")
            seen.add(record["id"])
            items.append(record)
        self._items = items
        self._sig = sig

    def _reload_if_changed(self) -> None:
        """文件被别的实例改过时先重读，避免用旧台账覆盖新记录。"""
        if self._signature() != self._sig:
            self._load()

    def _read_record(self, raw: dict, index: int) -> dict:
        if not isinstance(raw, dict):
            raise ValueError(f"模具台账第 {index} 条不是对象")
        mold_id = raw.get("id", "")
        self._check_id(mold_id)
        record = _clean_payload({key: raw.get(key, "") for key in TEXT_FIELDS})
        if not isinstance(raw.get("archived", False), bool):
            raise ValueError(f"模具 {mold_id} 的归档状态必须是布尔值")
        snapshots = raw.get("snapshots", [])
        if not isinstance(snapshots, list):
            raise ValueError(f"模具 {mold_id} 的快照索引必须是列表")
        record.update({
            "id": mold_id,
            "archived": raw.get("archived", False),
            "created_at": _text(raw.get("created_at", ""), "创建时间"),
            "updated_at": _text(raw.get("updated_at", ""), "更新时间"),
            "snapshots": [],
        })
        seen_snaps: set[str] = set()
        for snap in snapshots:
            checked = self._read_snapshot(snap, mold_id)
            if checked["id"] in seen_snaps:
                raise ValueError(f"模具 {mold_id} 存在重复快照 ID：{checked['id']}")
            seen_snaps.add(checked["id"])
            self._snapshot_file(mold_id, checked["path"], must_exist=False)
            record["snapshots"].append(checked)
        return record

    def _read_snapshot(self, raw: dict, mold_id: str) -> dict:
        if not isinstance(raw, dict):
            raise ValueError(f"模具 {mold_id} 存在无效快照索引")
        snapshot_id = raw.get("id", "")
        if not isinstance(snapshot_id, str) or not _SNAPSHOT_ID_RE.fullmatch(snapshot_id):
            raise ValueError(f"模具 {mold_id} 存在无效快照 ID")
        kind = _text(raw.get("kind"), "快照类别")
        if kind not in SNAPSHOT_KINDS:
            raise ValueError(f"模具 {mold_id} 的快照类别无效：{kind}")
        size = raw.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError(f"快照 {snapshot_id} 的大小无效")
        sha256 = _text(raw.get("sha256"), "SHA256").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError(f"快照 {snapshot_id} 的 SHA256 无效")
        return {
            "id": snapshot_id,
            "original_name": _text(raw.get("original_name"), "原文件名"),
            "kind": kind,
            "added_at": _text(raw.get("added_at"), "留档时间"),
            "size": size,
            "sha256": sha256,
            "path": _text(raw.get("path"), "快照路径").replace("\\", "/"),
        }

    @staticmethod
    def _check_id(mold_id) -> str:
        if not isinstance(mold_id, str) or not _ID_RE.fullmatch(mold_id):
            raise ValueError("模具 ID 不合法，可能存在路径穿越")
        return mold_id

    def _save(self) -> None:
        dump_json(self.path, {"version": 1, "items": self._items})
        self._sig = self._signature()

    def _find(self, mold_id: str) -> dict:
        self._check_id(mold_id)
        for record in self._items:
            if record["id"] == mold_id:
                return record
        raise KeyError(f"模具记录不存在：{mold_id}")

    @staticmethod
    def _display(record: dict, today: date | None) -> dict:
        result = copy.deepcopy(record)
        result["status"] = status_of(result, today)
        planned = result.get("planned_date")
        result["days_left"] = ((date.fromisoformat(planned) - _today(today)).days
                               if planned and result["status"] in
                               (STATUS_OVERDUE, STATUS_DUE_SOON, STATUS_DEVELOPING) else None)
        return result

    def create(self, payload: dict) -> dict:
        with _LOCK, file_lock(self.path):  # 跨进程锁：两实例同开不互相覆盖
            self._reload_if_changed()
            return self._create(payload)

    def _create(self, payload: dict) -> dict:
        record = _clean_payload(payload)
        now = _now()
        record.update({
            "id": f"M{uuid.uuid4().hex[:12]}", "archived": False,
            "created_at": now, "updated_at": now, "snapshots": [],
        })
        self._items.append(record)
        try:
            self._save()
        except Exception:
            self._items.pop()
            raise
        return self.get(record["id"])

    def update(self, mold_id: str, payload: dict) -> dict:
        with _LOCK, file_lock(self.path):  # 跨进程锁：两实例同开不互相覆盖
            self._reload_if_changed()
            return self._update(mold_id, payload)

    def _update(self, mold_id: str, payload: dict) -> dict:
        record = self._find(mold_id)
        before = copy.deepcopy(record)
        try:
            if not isinstance(payload, dict):
                raise ValueError("模具数据必须是字典")
            # 编辑对话框提交完整字符串 payload；部分更新也只允许明确列出的业务字段。
            unknown = sorted(set(payload) - set(TEXT_FIELDS))
            if unknown:
                raise ValueError(f"不支持的模具字段：{'、'.join(unknown)}")
            merged = {key: payload.get(key, record.get(key, "")) for key in TEXT_FIELDS}
            cleaned = _clean_payload(merged)
            record.update(cleaned)
            record["updated_at"] = _now()
            self._save()
        except Exception:
            record.clear()
            record.update(before)
            raise
        return self.get(mold_id)

    def get(self, mold_id: str, today: date | None = None) -> dict:
        return self._display(self._find(mold_id), today)

    def list(self, include_archived: bool = True, today: date | None = None) -> list[dict]:
        records = [r for r in self._items if include_archived or not r["archived"]]
        records.sort(key=lambda r: (r["archived"], r.get("planned_date") or "9999-12-31",
                                    r.get("mold_no") or r.get("mold_name"), r["id"]))
        return [self._display(r, today) for r in records]

    def kpis(self, today: date | None = None) -> dict[str, int]:
        return kpis(self._items, today)

    def archive(self, mold_id: str) -> dict:
        """仅归档，不删除 JSON 记录、快照或任何源文件。"""
        with _LOCK, file_lock(self.path):  # 跨进程锁：两实例同开不互相覆盖
            self._reload_if_changed()
            return self._archive(mold_id)

    def _archive(self, mold_id: str) -> dict:
        record = self._find(mold_id)
        previous_archived = record["archived"]
        previous_time = record["updated_at"]
        record["archived"] = True
        record["updated_at"] = _now()
        try:
            self._save()
        except Exception:
            record["archived"] = previous_archived
            record["updated_at"] = previous_time
            raise
        return self.get(mold_id)

    def add_snapshot(self, mold_id: str, source_path: Path | str, kind: str) -> dict:
        """复制一个快照并登记 hash；同名文件用递增序号保留多个版本。"""
        with _LOCK, file_lock(self.path):  # 跨进程锁：两实例同开不互相覆盖
            self._reload_if_changed()
            return self._add_snapshot(mold_id, source_path, kind)

    def _add_snapshot(self, mold_id: str, source_path: Path | str, kind: str) -> dict:
        record = self._find(mold_id)
        kind = _text(kind, "快照类别")
        if kind not in SNAPSHOT_KINDS:
            raise ValueError(f"快照类别只能是：{'、'.join(SNAPSHOT_KINDS)}")
        src = Path(source_path).expanduser()
        if not src.is_file():
            raise ValueError(f"快照源文件不存在或不是普通文件：{src}")
        src = src.resolve(strict=True)
        original_name = src.name.replace("/", "_").replace("\\", "_").strip()
        if original_name in ("", ".", ".."):
            raise ValueError("快照原文件名无效")
        folder = self.snapshot_root / mold_id
        folder.mkdir(parents=True, exist_ok=True)
        # 序号让同名文件自然形成版本序列；exclusive create 保证即使重名也绝不覆盖。
        for number in range(1, 100000):
            dst = folder / f"{number:03d}_{original_name}"
            try:
                with src.open("rb") as source, dst.open("xb") as target:
                    digest = hashlib.sha256()
                    size = 0
                    try:
                        while chunk := source.read(1024 * 1024):
                            target.write(chunk)
                            digest.update(chunk)
                            size += len(chunk)
                        target.flush()
                        os.fsync(target.fileno())
                        shutil.copystat(src, dst)
                    except Exception:
                        dst.close()
                        dst.unlink(missing_ok=True)
                        raise
                break
            except FileExistsError:
                continue
        else:
            raise OSError("同名快照版本过多，无法分配新文件名")
        snapshot = {
            "id": f"S{uuid.uuid4().hex[:12]}",
            "original_name": original_name,
            "kind": kind,
            "added_at": _now(),
            "size": size,
            "sha256": digest.hexdigest(),
            "path": dst.relative_to(self.root).as_posix(),
        }
        previous_time = record["updated_at"]
        record["snapshots"].append(snapshot)
        record["updated_at"] = _now()
        try:
            self._save()
        except Exception:
            record["snapshots"].pop()
            record["updated_at"] = previous_time
            # 仅清理本次尚未登记成功的新副本；源文件与既有快照绝不动。
            dst.unlink(missing_ok=True)
            raise
        return copy.deepcopy(snapshot)

    def _snapshot_file(self, mold_id: str, relative: str, must_exist: bool = True) -> Path:
        """快照只能落在本模具目录；索引被篡改时明确拒绝路径穿越。"""
        self._check_id(mold_id)
        folder = (self.snapshot_root / mold_id).resolve()
        candidate = (self.root / relative).resolve()
        if candidate != folder and folder not in candidate.parents:
            raise ValueError(f"快照路径越界，已拦截：{relative}")
        if must_exist and not candidate.is_file():
            raise FileNotFoundError(f"快照文件不存在：{candidate}")
        return candidate

    def get_snapshot_path(self, mold_id: str, snapshot_id: str) -> Path:
        """只返回本地快照绝对路径，由调用方用 QDesktopServices 打开。"""
        record = self._find(mold_id)
        if not isinstance(snapshot_id, str) or not _SNAPSHOT_ID_RE.fullmatch(snapshot_id):
            raise ValueError("快照 ID 不合法")
        snapshot = next((s for s in record["snapshots"] if s["id"] == snapshot_id), None)
        if snapshot is None:
            raise KeyError(f"快照记录不存在：{snapshot_id}")
        return self._snapshot_file(mold_id, snapshot["path"])


__all__ = [
    "MoldStore", "SNAPSHOT_KINDS", "STATUSES", "STATUS_ARCHIVED", "STATUS_COMPLETED",
    "STATUS_OVERDUE", "STATUS_DUE_SOON", "STATUS_DEVELOPING", "status_of", "kpis",
]
