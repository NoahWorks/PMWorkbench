"""回收站：删除的数据先进 `<数据目录>/_回收站/`，可以恢复。

每删除一条记录，在回收站里建一个文件夹：

    _回收站/<时间>-<编号>/
        meta.json     记录类型、标题、删除时间、原数据、附带文件的原路径
        files/        被删除的附带文件（如备注配图）

恢复方法按类型登记（register）。恢复成功后该条目从回收站移除。

原子性约定（界面层与各数据模块都依赖这一点）：
    put() 成功返回之后，条目一定完整落盘；put() 抛异常时，回收站里不会留下
    半成品目录，已经搬走的附带文件会被放回原处。
    调用方应当「先 put() 成功，再删除主数据」；主数据保存失败时用 rollback()
    把刚放进回收站的条目撤回，保证不出现「主数据没了、回收站里也没有」。
"""

from __future__ import annotations

import json
import filecmp
import shutil
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

from .jsonstore import dump_json

TRASH_DIR = "_回收站"

#: 项目删除时一并快照进 meta.json 的文件索引行的键名（恢复时用来重建文件搜索）
FILE_INDEX_KEY = "_file_index"


def register(kind: str, restorer) -> None:
    """restorer(root, data, files: list[tuple[原相对路径, 回收站内文件路径]]) -> None。

    恢复失败时抛异常，回收站条目会保留。
    """
    _restorers[kind] = restorer


def _base(root) -> Path:
    return Path(root) / TRASH_DIR


def _reason(exc: BaseException) -> str:
    """把系统异常压成一句中文原因（不出现英文原文与堆栈）。"""
    if isinstance(exc, PermissionError):
        return "没有写入权限"
    if isinstance(exc, FileNotFoundError):
        return "目录不存在"
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == 28:
        return "磁盘空间不足"
    if isinstance(exc, sqlite3.Error):
        return "数据库文件无法读取"
    if isinstance(exc, ValueError):
        return "内容格式不正确"
    return "写入失败"


def _inside(root: Path, rel) -> Path | None:
    """把相对路径解析到 root 内；越界（../、绝对路径、符号链接跳出）返回 None。

    附带文件路径来自备注图片等数据字段，内容可能被改坏，不能据此把
    数据目录之外的文件搬进回收站、或把附件写到数据目录之外。
    """
    rel = str(rel or "").replace("\\", "/").strip()
    if not rel or rel.startswith("/") or ":" in rel.split("/")[0]:
        return None
    base = Path(root).resolve()
    cand = (base / rel).resolve()
    return cand if cand == base or base in cand.parents else None


def _undo_files(root: Path, folder: Path, moved: list) -> None:
    """把已经搬进回收站的文件放回原路径（put 失败 / rollback 时用）。"""
    for rel, rel_in in moved:
        src = _inside(folder, rel_in)
        dst = _inside(root, rel)
        if src is None or dst is None:
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_file():
                shutil.move(str(src), str(dst))
        except OSError:
            continue


def put(root, kind: str, title: str, data, files=(), by: str = "") -> dict:
    """放入回收站。files 为相对数据根目录的路径列表，会被移动到回收站。

    成功返回 meta 字典（含 id）。任何一步失败都抛 OSError（信息为中文），
    此时回收站里不留半成品目录、已搬走的文件已放回原处 —— 调用方据此可以
    放心地「put 成功后再删主数据」。

    kind == "project" 时，会把该项目的文件索引行（projects.db 的 files 表）
    一并快照进 meta["data"]["_file_index"]，恢复时才能重建「按文件名搜索」。
    快照失败不影响放入（恢复时会退回按项目文件夹补扫）。
    """
    root = Path(root)
    eid = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
    folder = _base(root) / eid
    moved: list = []
    try:
        (folder / "files").mkdir(parents=True, exist_ok=True)
        lost = []
        for rel in files:
            rel = str(rel).replace("\\", "/")
            src = _inside(root, rel)
            if src is None:
                lost.append(rel)        # 路径越界：不搬，记入未搬走清单
                continue
            if not src.is_file():
                continue
            dst = folder / "files" / f"{len(moved):02d}-{src.name}"
            try:
                shutil.move(str(src), str(dst))
                moved.append([rel, str(dst.relative_to(folder))])
            except OSError:
                lost.append(rel)
        payload = data
        if kind == "project":
            payload = _with_file_index(root, data)
        meta = {"id": eid, "kind": kind, "title": title or "", "by": by,
                "deleted_at": datetime.now().isoformat(timespec="seconds"),
                "data": payload, "files": moved, "files_not_moved": lost}
        dump_json(folder / "meta.json", meta)
    except Exception as exc:                       # noqa: BLE001  统一转成中文异常
        _undo_files(root, folder, moved)
        shutil.rmtree(folder, ignore_errors=True)
        raise OSError(f"回收站写入失败（{_reason(exc)}），数据未删除") from exc
    return meta


def rollback(root, meta) -> None:
    """撤回一条刚放进回收站的条目：已搬走的附带文件放回原路径，条目目录删除。

    用于「回收站写成功、主数据保存失败」时，保证不出现「主数据没了、回收站里也没有」。
    撤回过程中的个别失败被忽略（条目目录仍会被删除），不抛异常。
    """
    root = Path(root)
    folder = _base(root) / str((meta or {}).get("id") or "")
    _undo_files(root, folder, (meta or {}).get("files", []) or [])
    shutil.rmtree(folder, ignore_errors=True)


def _with_file_index(root: Path, data):
    """给项目条目补一份文件索引快照（projects.db 里 files 表的该项目的行）。

    同时补 folder_rel_path 与 created_at：调用方传的 to_meta 里没有这两项，
    不补的话恢复后项目文件夹锚点丢失；created_at 还是恢复重试时
    识别「上次已恢复的那条」的依据，避免误认领内容相同的其他项目。
    """
    if not isinstance(data, dict):
        return data
    pid = data.get("id")
    if pid in (None, ""):
        return data
    db_path = Path(root) / "projects.db"
    if not db_path.is_file():
        return data
    try:
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            proj = conn.execute(
                "SELECT folder_rel_path, created_at FROM projects WHERE id = ?",
                (int(pid),)).fetchone()
            rows = conn.execute(
                "SELECT rel_path, filename, size, mtime, category, folder "
                "FROM files WHERE project_id = ?", (int(pid),)).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return data
    out = dict(data)
    if proj is not None:
        if proj[0] and not out.get("folder_rel_path"):
            out["folder_rel_path"] = proj[0]
        if proj[1] and not out.get("created_at"):
            out["created_at"] = proj[1]
    out[FILE_INDEX_KEY] = [dict(zip(("rel_path", "filename", "size", "mtime",
                                     "category", "folder"), r)) for r in rows]
    return out


def entries(root) -> list[dict]:
    """回收站条目，新的在前。meta.json 读不出来的文件夹跳过。"""
    base = _base(root)
    if not base.is_dir():
        return []
    out = []
    for folder in base.iterdir():
        if not folder.is_dir():
            continue
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
            if isinstance(meta, dict) and meta.get("kind"):
                meta["_folder"] = str(folder)
                if not meta.get("id"):
                    meta["id"] = folder.name
                out.append(meta)
        except (OSError, ValueError):
            continue
    out.sort(key=lambda m: str(m.get("deleted_at") or ""), reverse=True)
    return out


def restore(root, meta_or_id) -> None:
    """恢复一条。找不到对应的恢复方法时抛 ValueError。"""
    root = Path(root)
    meta = _resolve(root, meta_or_id)
    kind = meta.get("kind")
    fn = _restorers.get(kind)
    if fn is None:
        raise ValueError(f"软件当前不支持恢复「{kind}」类型的数据，请联系开发人员")
    folder = Path(meta["_folder"])
    files = [(rel, folder / rel_in) for rel, rel_in in meta.get("files", [])]
    fn(root, meta.get("data"), files)
    shutil.rmtree(folder, ignore_errors=True)


def purge(root, meta_or_id) -> None:
    """彻底删除回收站里的一条，不可恢复。"""
    root = Path(root)
    shutil.rmtree(Path(_resolve(root, meta_or_id)["_folder"]), ignore_errors=True)


def restore_files(root, files) -> list[str]:
    """把附件放回原路径；任一失败都抛错，由 restore() 保留回收站条目。

    前一次已经复制成功的附件按内容识别，重试时直接复用，不再制造副本。
    """
    root = Path(root).resolve()
    back = []
    for rel, src in files:
        src = Path(src)
        tmp = None
        try:
            if not src.is_file():
                raise FileNotFoundError("回收站中的附件不存在")
            dst = _inside(root, rel)
            if dst is None:
                raise OSError("附件原路径不在数据目录内，已拦截")
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists() and not (dst.is_file() and filecmp.cmp(src, dst, shallow=False)):
                base, n = dst, 1
                while True:
                    suffix = f"-{src.stem[:8]}" + (f"-{n}" if n > 1 else "")
                    candidate = base.with_name(f"{base.stem}{suffix}{base.suffix}")
                    if not candidate.exists():
                        dst = candidate
                        break
                    if candidate.is_file() and filecmp.cmp(src, candidate, shallow=False):
                        dst = candidate
                        break
                    n += 1
            if dst.exists():             # 上一次已复制完成，本次直接复用
                back.append(str(dst.relative_to(root)))
                continue
            tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex}.tmp")
            shutil.copy2(src, tmp)       # 先写临时文件，失败不会留下半截附件
            tmp.replace(dst)
            tmp = None
            back.append(str(dst.relative_to(root)))
        except Exception as exc:          # noqa: BLE001  统一成可直接展示的中文原因
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            reason = "回收站中的附件不存在" if not src.is_file() else _reason(exc)
            raise OSError(
                f"附件恢复失败：{rel}（{reason}）；回收站条目仍保留，可直接重试") from exc
    return back


# ---------------------------------------------------------------- 各类型的恢复方法

KIND_LABELS = {
    "ship": "发货记录",
    "project": "项目",
    "note": "备注",
    "image": "备注图片",
    "todo": "待办",
    "srm_process": "门户零件",
}
TITLE = "PMWorkbench 回收站"


def _restore_ship(root, data, files):
    from .shipping import ShipStore
    store = ShipStore(root / "发货台账.json")
    d = store.load()
    item = dict(data or {})
    # 上次恢复已落盘、只是回收站条目没删掉时重试：同 id 且内容完全一致
    # 说明就是那一条，不要再复制一份改名记录出来。
    if item.get("id") and any(
            o.get("id") == item["id"]
            and all(o.get(k) == v for k, v in item.items())
            for o in d["items"] if isinstance(o, dict)):
        return
    used = {o.get("id") for o in d["items"] if isinstance(o, dict)}
    if item.get("id") in used:
        base, n = item.get("id", "SHP"), 1
        while f"{base}-R{n}" in used:
            n += 1
        item["id"] = f"{base}-R{n}"
    d["items"].append(item)
    store.save(d)


def _restore_project(root, data, files):
    """恢复项目。

    - 原编号没被占用：主表 id 保持不变（备注配图路径、文件索引都按原编号归位）；
    - 原编号已被占用：重新分配编号，并按新编号重建该项目的全文索引与文件索引；
    - 无论哪种情况，恢复后「按名称搜索」「按文件名搜索」都必须命中正确的项目。

    文件索引优先用删除时存下的快照（meta.data._file_index）；老回收站条目没有快照时，
    项目还有文件夹就按文件夹补扫一次。
    """
    from .database import ProjectDatabase
    from .models import FileEntry, Project
    data = dict(data or {})
    old_id = data.get("id")
    try:
        old_id = int(old_id) if old_id not in (None, "") else None
    except (TypeError, ValueError):
        old_id = None
    index = data.pop(FILE_INDEX_KEY, None) or []
    # 附件全部就绪后再写项目；中途失败时重试不会先留下一个项目。
    restore_files(root, files)
    db = ProjectDatabase(root)
    try:
        folder = data.get("folder_rel_path")
        p = Project.from_meta(folder if isinstance(folder, str) else "", data)
        p.created_at = data.get("created_at") if isinstance(data.get("created_at"), str) else ""
        existing = db.get_project(old_id) if old_id is not None else None

        def _same(x) -> bool:
            # 内容 + 文件夹锚点都一致才算同一项目；status 空值与「未登记」等价
            a, b = dict(x.to_meta), dict(p.to_meta)
            a["status"] = a.get("status") or "未登记"
            b["status"] = b.get("status") or "未登记"
            return a == b and (x.folder_rel_path or "") == (p.folder_rel_path or "")

        # 上次可能在项目落库后、文件索引写完前中断，重试不能再新建一条；
        # 但认领条件必须够窄：只认「原编号且内容一致」，或「内容一致且
        # created_at 一致」（原编号被占、已分配新编号的情况，恢复时保留了
        # 原 created_at）。仅内容相同就认领会把另一个同内容项目误认成恢复
        # 结果，接着 replace_files 还会覆盖它的文件索引。
        prior = None
        if existing is not None and _same(existing) and (
                not p.created_at or existing.created_at == p.created_at):
            prior = existing
        elif p.created_at:
            prior = next((x for x in db.list_projects()
                          if x.id != old_id and _same(x)
                          and x.created_at == p.created_at), None)
        if prior is not None:
            p = prior
        else:
            p.id = old_id if old_id is not None and existing is None else None
            p = db.upsert_project(p)
        entries = []
        for row in index if isinstance(index, list) else []:
            if not isinstance(row, dict) or not row.get("rel_path"):
                continue
            try:
                size = int(row.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            entries.append(FileEntry(
                rel_path=str(row.get("rel_path") or ""),
                filename=str(row.get("filename") or ""),
                size=size,
                mtime=str(row.get("mtime") or ""),
                category=str(row.get("category") or ""),
                folder=str(row.get("folder") or "")))
        if not entries and (p.folder_rel_path or "").strip():
            from .scanner import collect_files
            folder = _inside(Path(root), p.folder_rel_path)
            if folder is not None and folder.is_dir():
                entries = collect_files(folder)
        if entries:
            db.replace_files(p.id, entries)
        return p
    finally:
        db.close()


def _restore_note(root, data, files):
    from .database import ProjectDatabase
    from .models import NoteItem
    db = ProjectDatabase(root)
    try:
        proj = db.get_project(int(data["project_id"]))
        if proj is None:
            raise ValueError("原项目已不存在，这条备注无法放回原处")
        restore_files(root, files)
        note = NoteItem.from_dict(dict(data["note"]))
        if all(n.to_dict() != note.to_dict() for n in proj.note_items):
            proj.note_items.append(note)
        proj.note_items.sort(key=lambda n: n.date)
        db.upsert_project(proj)
    finally:
        db.close()


def _restore_image(root, data, files):
    from .database import ProjectDatabase
    from .models import NoteItem
    db = ProjectDatabase(root)
    try:
        proj = db.get_project(int(data["project_id"]))
        if proj is None:
            raise ValueError("原项目已不存在，这张图片无法放回原处")
        back = restore_files(root, files)
        if not back:
            raise OSError("图片文件无法放回原目录")
        item = next((n for n in proj.note_items if n.date == data.get("date")), None)
        if item is None:
            item = NoteItem(date=data.get("date") or "", text="", images=[],
                            updated_at=datetime.now().strftime("%Y-%m-%d %H:%M"))
            proj.note_items.append(item)
            proj.note_items.sort(key=lambda n: n.date)
        for rel in back:
            if rel not in item.images:
                item.images.append(rel)
        db.upsert_project(proj)
    finally:
        db.close()


def _restore_todo(root, data, files):
    from .todos import ManualTodo, TodoStore, _as_bool, _as_int, _as_text
    store = TodoStore(root)
    data = dict(data or {})
    tid = _as_text(data.get("id")).strip()
    # 上次恢复已落盘时重试、或原条目其实还没删掉：同 id 已存在就不再复制一份
    if tid and any(t.id == tid for t in store.items):
        return
    store.items.append(ManualTodo(
        id=tid or uuid.uuid4().hex,
        project_id=_as_int(data.get("project_id")),
        project_name=_as_text(data.get("project_name")),
        part_no=_as_text(data.get("part_no")),
        text=_as_text(data.get("text")),
        due=_as_text(data.get("due")).strip(),
        done=_as_bool(data.get("done")),
        created=_as_text(data.get("created"))))
    store.save()


_restorers: dict[str, callable] = {
    "ship": _restore_ship,
    "project": _restore_project,
    "note": _restore_note,
    "image": _restore_image,
    "todo": _restore_todo,
}


def _resolve(root, meta_or_id) -> dict:
    if isinstance(meta_or_id, dict):
        return meta_or_id
    for meta in entries(root):
        if meta.get("id") == meta_or_id:
            return meta
    raise FileNotFoundError("该条目已不在回收站中")
