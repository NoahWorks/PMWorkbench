"""启动时自动备份数据文件到 `<数据目录>/_备份/<时间>/`。

三种用法（界面层按需要选一种，不要同时调用两种备份）：

1. `safe_backup_before_open(root)`：打开数据库**之前**调用。库可能已损坏、被杀毒软件
   独占或目录暂时不可访问，所以按字节原样复制，不使用 SQLite 接口。返回 (备份目录, 错误说明)，
   失败不抛异常，适合放在启动流程里。
2. `safe_auto_backup(root)`：数据库能正常打开之后调用，用 SQLite 在线备份接口得到
   一致副本。返回 (备份目录, 错误说明)，失败不抛异常。
3. `auto_backup` / `backup_before_open`：上面两个的抛异常版本，失败时抛 `BackupError`。

备份范围：数据文件 + `_备注/`、`_生成文件/`、`_模板/` 三个目录。大目录中未变化的
文件与上一快照建立硬链接，变化文件重新复制，硬链接失败时回退复制；每份快照仍包含全部文件。
保留策略：最多保留最近 KEEP 份；备份总体积超过 max_total_bytes 时从最旧的一份开始删
（至少保留最新一份）。`_备份/损坏留底/` 永远不参与清理。

库打不开时不要自己修：用 `keep_broken(root, 文件名, 异常)` 把原文件原样留底，
并拿到一句可读的中文原因给用户看。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

BACKUP_DIR = "_备份"
QUARANTINE_DIR = "损坏留底"
KEEP = 14
#: 备份总体积上限（字节）。超过时从最旧的一份开始删，至少保留最新一份。
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024

# 相对数据根目录的文件名；不存在就跳过
FILES = [
    "projects.db",
    "发货台账.json",
    "history.json",
    "_待办.json",
    "settings.json",
    ".settings.json",          # 旧版本隐藏文件名：老数据目录里可能只有它，一并备份
    "valeo_srm.sqlite",
    "_valeo_fpdr.json",
]

# 注意：srm_config.json 故意不备份。里面是门户账号与 DPAPI 密文，密文换了
# 电脑/账户就解不开，但没必要把凭据副本散落到每份快照里；恢复数据后重新填一次
# 门户密码即可。settings.json 仍要备份（主题、列宽等偏好），但界面层不得往里面
# 写任何明文口令。

#: 备份时做增量快照的子目录（相对数据根目录）
BACKUP_DIRS = ["_备注", "_生成文件", "_模板", "_模具", "_模具快照", "_附件"]

#: SQLite 库的边车文件：原样备份时要一起带走，否则副本不完整
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")

# 更换数据位置时需要一起带走的子目录（不含 _LibreOffice：体积大，新位置重新检测或安装即可）
# 「_回收站」「文件互传」同样属于用户数据：换位置后必须跟着走，否则待恢复的记录和
# 已收到的文件会留在旧目录里，而界面却提示「已复制」。
DATA_DIRS = ["_备注", "_模板", "_生成文件", "_回收站", "文件互传", "_模具", "_模具快照", "_附件"]


class BackupError(OSError):
    """备份失败。信息是面向用户的中文说明，不含英文原文与堆栈。"""


# ---------------------------------------------------------------- 工具

def _safe_name(name: str) -> str:
    # 不能去掉开头的点：settings.json 与旧版 .settings.json 是两个文件，
    # 去掉点后同名，后备份的会把先备份的覆盖掉，恢复时只剩一份。
    return name.replace("/", "_").replace("\\", "_")


def _reason(exc: BaseException) -> str:
    """把系统异常压成一句中文原因。"""
    if isinstance(exc, PermissionError):
        return "没有写入权限"
    if isinstance(exc, FileNotFoundError):
        return "目录或文件不存在"
    if isinstance(exc, OSError):
        code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
        if code in (28, 39, 112):          # POSIX ENOSPC / Windows 磁盘满
            return "磁盘空间不足"
        if code in (5, 13):
            return "没有写入权限"
        if code in (32,):
            return "文件正被其他程序占用"
    if isinstance(exc, sqlite3.Error):
        return "数据库文件无法读取"
    return "写入失败"


def _ro_uri(path: Path) -> str:
    """只读打开用的 SQLite URI。路径里的 # ? % 等字符必须转义，否则会被当成查询串。"""
    return Path(path).resolve().as_uri() + "?mode=ro"


def _remove(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _dir_size(path: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += (Path(dirpath) / fn).stat().st_size
            except OSError:
                continue
    return total


def _copy_file(src: Path, target: Path) -> None:
    """按字节复制一个文件；先写临时文件再改名，失败不在目标位置留下残缺文件。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _copy_sqlite(src: Path, target: Path) -> None:
    """用 SQLite 在线备份接口复制一个库文件；先写临时文件再改名，失败不留残缺文件。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    for leftover in (tmp, Path(str(tmp) + "-journal"), Path(str(tmp) + "-wal")):
        try:
            leftover.unlink()
        except OSError:
            pass
    try:
        src_conn = sqlite3.connect(_ro_uri(src), uri=True)
        try:
            dst_conn = sqlite3.connect(tmp)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
        os.replace(tmp, target)
    except BaseException:
        for leftover in (tmp, Path(str(tmp) + "-journal"), Path(str(tmp) + "-wal")):
            try:
                leftover.unlink()
            except OSError:
                pass
        raise


def _copy_tree(src: Path, target: Path, previous: Path | None = None,
               overwrite: bool = False, prune_extra: bool = False) -> None:
    """复制完整目录；与上一快照相比未变化的文件优先用硬链接复用。

    大小或修改时间变化时必须重新复制。硬链接不可用时回退到普通复制，因此每个
    时间戳目录都可独立恢复，不依赖上一目录是否存在。

    overwrite=True 用于「从备份恢复」：目标文件已存在时用快照里的版本替换。
    备份本身必须保持 overwrite=False，否则会覆盖比上一份快照更新的现场文件。
    prune_extra=True 同样只用于恢复：快照里没有、目标里多出来的文件一并删掉，
    否则恢复后是「旧快照 + 恢复前新文件」的混杂状态（恢复前已自动备份当前状态）。
    """
    target.mkdir(parents=True, exist_ok=True)
    src_files: set[Path] = set()
    src_dirs: set[Path] = set()
    for dirpath, _dirs, files in os.walk(src):
        rel = Path(dirpath).relative_to(src)
        src_dirs.add(rel)
        (target / rel).mkdir(parents=True, exist_ok=True)
        for fn in files:
            src_files.add(rel / fn)
            s = Path(dirpath) / fn
            d = target / rel / fn
            if d.exists():
                if not overwrite:
                    continue
                try:
                    d.unlink()
                except OSError:
                    pass
            old = previous / rel / fn if previous is not None else None
            if old is not None and old.is_file():
                try:
                    current, earlier = s.stat(), old.stat()
                except OSError:
                    pass
                else:
                    if (current.st_size == earlier.st_size
                            and current.st_mtime_ns == earlier.st_mtime_ns):
                        try:
                            os.link(old, d)
                            continue
                        except OSError:
                            pass        # 文件系统不支持或拒绝硬链接时仍生成完整副本
            _copy_file(s, d)
    if prune_extra:
        for dirpath, dirs, files in os.walk(target, topdown=False):
            rel = Path(dirpath).relative_to(target)
            for fn in files:
                if rel / fn not in src_files:
                    try:
                        (Path(dirpath) / fn).unlink()
                    except OSError:
                        pass
            for dn in dirs:
                extra = Path(dirpath) / dn
                if rel / dn not in src_dirs:
                    try:
                        if extra.is_symlink():
                            extra.unlink()
                        else:
                            extra.rmdir()       # 只删已清空的空目录，不递归强删
                    except OSError:
                        pass


def _backup_folders(base: Path) -> list[Path]:
    """按时间顺序列出自动快照；损坏留底和其它目录不参与。"""
    if not base.is_dir():
        return []
    return sorted((p for p in base.iterdir()
                   if p.is_dir() and not p.is_symlink()
                   and p.name != QUARANTINE_DIR and p.name[:8].isdigit()),
                  key=lambda p: p.name)


def _new_dest(base: Path, now: datetime | None) -> Path:
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    dest = base / stamp
    n = 1
    while dest.exists():
        n += 1
        dest = base / f"{stamp}-{n}"
    return dest


def _prune(base: Path, keep: int, max_total_bytes: int | None = None) -> None:
    """清理旧备份。

    只处理名字以日期开头的时间戳目录；`_备份/损坏留底/` 以及其它非时间戳目录一律不动。
    先按份数删（保留最近 keep 份），再按总体积删（从最旧开始，至少保留最新一份）。
    """
    if not base.is_dir():
        return
    folders = _backup_folders(base)
    if keep > 0:
        while len(folders) > keep:
            _remove(folders.pop(0))
    if max_total_bytes and max_total_bytes > 0:
        sizes = {p: _dir_size(p) for p in folders}
        total = sum(sizes.values())
        while total > max_total_bytes and len(folders) > 1:
            old = folders.pop(0)
            total -= sizes.get(old, 0)
            _remove(old)


# ---------------------------------------------------------------- 常规备份（开库之后）

def auto_backup(root, keep: int = KEEP, now: datetime | None = None,
                max_total_bytes: int | None = MAX_TOTAL_BYTES) -> Path | None:
    """备份一份，清理超出份数 / 超出体积上限的旧备份。

    返回本次备份目录；没有任何数据文件时返回 None（不算失败）。
    失败（磁盘满、没有权限、库文件读不出来）时抛 `BackupError`，本次没写完的目录会被清掉。
    """
    root = Path(root)
    if not root.exists():
        return None
    base = root / BACKUP_DIR
    snapshots = _backup_folders(base)
    previous = snapshots[-1] if snapshots else None
    dest = _new_dest(base, now)
    made = []
    try:
        for name in FILES:
            src = root / name
            if not src.is_file() or src.stat().st_size == 0:
                continue
            dest.mkdir(parents=True, exist_ok=True)
            target = dest / _safe_name(name)
            if src.suffix in (".db", ".sqlite"):
                _copy_sqlite(src, target)
            else:
                _copy_file(src, target)
            made.append(target)
        for name in BACKUP_DIRS:
            src = root / name
            if not src.is_dir():
                continue
            dest.mkdir(parents=True, exist_ok=True)
            _copy_tree(src, dest / name, previous / name if previous else None)
            made.append(dest / name)
    except (OSError, sqlite3.Error) as exc:
        _remove(dest)
        raise BackupError(f"自动备份失败（{_reason(exc)}），本次没有生成备份") from exc
    if not made:
        return None
    try:
        _prune(base, keep, max_total_bytes)
    except OSError:
        pass                    # 清理失败不影响已经做好的这一份备份
    return dest


def safe_auto_backup(root, keep: int = KEEP, now: datetime | None = None,
                     max_total_bytes: int | None = MAX_TOTAL_BYTES
                     ) -> tuple[Path | None, str | None]:
    """`auto_backup` 的不抛异常版本。返回 (备份目录, 错误说明)；成功时错误说明为 None。

    界面层启动流程建议用这个：备份失败时把错误说明提示给用户，不要让软件直接退出。
    """
    try:
        return auto_backup(root, keep=keep, now=now, max_total_bytes=max_total_bytes), None
    except BackupError as exc:
        return None, str(exc)
    except Exception as exc:                       # noqa: BLE001  兜底：备份失败不能拖垮启动
        return None, f"自动备份失败（{_reason(exc)}），本次没有生成备份"


# ---------------------------------------------------------------- 开库之前的备份

def backup_before_open(root, keep: int = KEEP, now: datetime | None = None,
                       max_total_bytes: int | None = MAX_TOTAL_BYTES,
                       include_dirs: bool = True) -> Path | None:
    """开库之前的原样备份：把现有数据文件原样复制一份到 `_备份/<时间>/`。

    库可能已损坏、被独占或所在目录暂时不可访问，所以不使用 SQLite 接口，直接按字节复制，
    并把 `-wal` / `-shm` / `-journal` 边车文件一起复制。范围与 auto_backup 相同
    （数据文件 + `_备注/`、`_生成文件/`、`_模板/`、`_模具/`、`_模具快照/`）。

    没有任何数据文件时返回 None；失败时抛 `BackupError`（原因用中文给出）。
    """
    root = Path(root)
    if not root.exists():
        return None
    base = root / BACKUP_DIR
    snapshots = _backup_folders(base)
    previous = snapshots[-1] if snapshots else None
    dest = _new_dest(base, now)
    made = []
    try:
        for name in FILES:
            src = root / name
            if not src.is_file() or src.stat().st_size == 0:
                continue
            dest.mkdir(parents=True, exist_ok=True)
            _copy_file(src, dest / _safe_name(name))
            made.append(dest / _safe_name(name))
            for suffix in SIDECAR_SUFFIXES:
                side = root / (name + suffix)
                if side.is_file() and side.stat().st_size:
                    _copy_file(side, dest / _safe_name(name + suffix))
        if include_dirs:
            for name in BACKUP_DIRS:
                src = root / name
                if not src.is_dir():
                    continue
                dest.mkdir(parents=True, exist_ok=True)
                _copy_tree(src, dest / name, previous / name if previous else None)
                made.append(dest / name)
    except OSError as exc:
        _remove(dest)
        raise BackupError(f"启动备份失败（{_reason(exc)}），本次没有生成备份") from exc
    if not made:
        return None
    try:
        _prune(base, keep, max_total_bytes)
    except OSError:
        pass
    return dest


def safe_backup_before_open(root, keep: int = KEEP, now: datetime | None = None,
                            max_total_bytes: int | None = MAX_TOTAL_BYTES,
                            include_dirs: bool = True,
                            ) -> tuple[Path | None, str | None]:
    """`backup_before_open` 的不抛异常版本。返回 (备份目录, 错误说明)。

    启动流程用这个：库打不开时也要先把现有文件留一份，失败只提示不退出。
    """
    try:
        return backup_before_open(root, keep=keep, now=now,
                                  max_total_bytes=max_total_bytes,
                                  include_dirs=include_dirs), None
    except BackupError as exc:
        return None, str(exc)
    except Exception as exc:                       # noqa: BLE001
        return None, f"启动备份失败（{_reason(exc)}），本次没有生成备份"


# ---------------------------------------------------------------- 库打不开时的留底

def describe_open_failure(exc) -> str:
    """把「库打不开」的异常压成一句中文原因（不出现英文原文与堆栈）。"""
    if exc is None:
        return "原因未知"
    text = str(exc).lower()
    if isinstance(exc, PermissionError) or "permission" in text or "access is denied" in text:
        return "没有访问权限（文件可能被杀毒软件或备份程序占用）"
    if isinstance(exc, FileNotFoundError) or "no such file" in text:
        return "文件不存在"
    if "locked" in text or "being used" in text or "in use" in text:
        return "文件正被其他程序占用"
    if ("not a database" in text or "malformed" in text or "corrupt" in text
            or "encrypted" in text or "disk image" in text):
        return "文件内容已损坏，不是有效的数据库"
    if "unable to open database file" in text:
        return "文件无法打开（可能没有权限，或所在目录暂时不可访问）"
    if "disk" in text and "full" in text:
        return "磁盘空间不足"
    if isinstance(exc, sqlite3.Error):
        return "数据库文件无法打开"
    if isinstance(exc, OSError):
        return "文件无法读取"
    return "打开失败，原因未知"


def keep_broken(root, filename: str = "projects.db", exc=None) -> tuple[Path | None, str]:
    """库文件打不开时，把原文件原样留底到 `_备份/损坏留底/`，返回 (留底路径, 中文原因)。

    - 不尝试修复、不覆盖、不删除原文件；
    - 留底失败（磁盘满、没有权限）时返回 (None, 原因)，原因里会写明留底也失败了；
    - 界面层应把返回的中文原因直接提示给用户，并建议先手工把该文件复制一份。
    """
    root = Path(root)
    src = root / filename
    why = describe_open_failure(exc)
    kept: Path | None = None
    try:
        raw = src.read_bytes()
        digest = hashlib.sha1(raw).hexdigest()[:10]
        dest = root / BACKUP_DIR / QUARANTINE_DIR / f"{src.name}.{digest}.bak"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            _copy_file(src, dest)
        kept = dest
    except OSError as os_exc:
        return None, (f"数据文件「{filename}」无法打开（{why}）。"
                      f"原文件留底也失败了（{_reason(os_exc)}），"
                      f"请立即手工把这个文件单独复制一份保存，软件没有改动它。")
    return kept, (f"数据文件「{filename}」无法打开（{why}）。"
                  f"软件没有改动这个文件，原文件已原样留底到 {BACKUP_DIR}/{QUARANTINE_DIR}/。"
                  f"请先确认留底文件存在，再决定是否用备份恢复。")


# ---------------------------------------------------------------- 更换数据位置

def migrate_data_report(old_root, new_root) -> tuple[list[str], list[str], list[str]]:
    """把现有数据复制到新的数据目录（原目录原样保留，不做删除）。

    返回 (已复制, 已跳过, 复制失败) 三个清单，元素是相对数据根目录的路径：
    - 已复制：文件 / 目录名；
    - 已跳过：目标位置已有同名文件，一律不覆盖（界面承诺「不会覆盖」）；
    - 复制失败：原因用中文写在括号里；失败的文件不会在目标位置留下空文件或残缺文件。

    本函数不抛异常（目标目录建不出来也只记入「复制失败」），由界面层根据三个清单提示用户。
    """
    old_root, new_root = Path(old_root), Path(new_root)
    copied: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    try:
        new_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return [], [], [f"目标目录无法创建（{_reason(exc)}）"]

    for name in FILES:
        src, dst = old_root / name, new_root / name
        if not src.is_file() or src.stat().st_size == 0:
            continue
        if dst.exists():
            skipped.append(name)
            continue
        try:
            if src.suffix in (".db", ".sqlite"):
                # 目标位置若残留旧的边车文件（库文件本身不在），会被回放到
                # 刚复制过来的库上；复制前先清掉，复制出的库已是完整副本。
                for suffix in SIDECAR_SUFFIXES:
                    (new_root / f"{name}{suffix}").unlink(missing_ok=True)
                _copy_sqlite(src, dst)
            else:
                _copy_file(src, dst)
            copied.append(name)
        except (OSError, sqlite3.Error) as exc:
            _remove_partial(dst)
            failed.append(f"{name}（{_reason(exc)}）")

    for name in DATA_DIRS:
        src = old_root / name
        if not src.is_dir():
            continue
        any_copied = False
        for dirpath, _dirs, files in os.walk(src):
            rel_dir = Path(dirpath).relative_to(old_root)
            try:
                (new_root / rel_dir).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                failed.append(f"{rel_dir.as_posix()}/（{_reason(exc)}）")
                continue
            for fn in files:
                s = Path(dirpath) / fn
                d = new_root / rel_dir / fn
                rel = (rel_dir / fn).as_posix()
                if d.exists():
                    skipped.append(rel)
                    continue
                try:
                    _copy_file(s, d)
                    any_copied = True
                except OSError as exc:
                    _remove_partial(d)
                    failed.append(f"{rel}（{_reason(exc)}）")
        if any_copied:
            copied.append(name)
    return copied, skipped, failed


def _remove_partial(path: Path) -> None:
    """复制失败后清掉目标位置的残缺文件（绝不留下空的 projects.db）。"""
    try:
        if path.is_file():
            path.unlink()
    except OSError:
        pass


def migrate_data(old_root, new_root) -> list[str]:
    """`migrate_data_report` 的兼容版本：只返回「已复制」清单。

    界面层如果需要提示「跳过了哪些同名文件」「哪些复制失败」，请改用 migrate_data_report。
    """
    copied, _skipped, _failed = migrate_data_report(old_root, new_root)
    return copied


def latest(root) -> datetime | None:
    """最近一次备份的时间；从未备份返回 None。`损坏留底` 等非时间戳目录不参与。"""
    base = Path(root) / BACKUP_DIR
    if not base.is_dir():
        return None
    names = sorted((p.name for p in base.iterdir()
                    if p.is_dir() and not p.is_symlink()
                    and p.name != QUARANTINE_DIR and p.name[:8].isdigit()))
    if not names:
        return None
    try:
        return datetime.strptime(names[-1][:15], "%Y%m%d-%H%M%S")
    except ValueError:
        return None


# ---------------------------------------------------------------- 从备份恢复

#: 恢复请求先落这个标记文件，等下次启动、数据库还没打开时再真正覆盖。
#: 运行中直接盖 projects.db 会被 Windows 的文件锁挡住，硬盖又可能写坏正在用的库。
PENDING_RESTORE = "_待恢复.json"


def list_snapshots(root) -> list[dict]:
    """列出可恢复的快照（新的在前）。size 为快照总字节数，用于界面展示。"""
    base = Path(root) / BACKUP_DIR
    out = []
    for folder in reversed(_backup_folders(base)):
        try:
            size = _dir_size(folder)
        except OSError:
            size = 0
        out.append({
            "name": folder.name,
            "path": folder,
            "size": size,
            "has_db": (folder / "projects.db").is_file(),
        })
    return out


def stage_restore(root, snapshot_name: str) -> Path:
    """登记「下次启动时用哪份快照恢复」。只认 `_备份` 下真实存在的时间戳目录。"""
    from .jsonstore import dump_json

    root = Path(root)
    base = root / BACKUP_DIR
    valid = {p.name for p in _backup_folders(base)}
    if snapshot_name not in valid:
        raise BackupError("找不到这份备份，可能已被自动清理。请刷新后重选。")
    marker = root / PENDING_RESTORE
    dump_json(marker, {"snapshot": snapshot_name,
                       "staged": datetime.now().isoformat(timespec="seconds")})
    return marker


def pending_restore(root) -> str | None:
    """返回已登记待恢复的快照名；没有或标记损坏返回 None。"""
    from .jsonstore import load_json

    data, _err = load_json(Path(root) / PENDING_RESTORE, None,
                           label="恢复请求", check=lambda v: isinstance(v, dict))
    name = str((data or {}).get("snapshot") or "").strip()
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    return name


def apply_pending_restore(root) -> str | None:
    """启动时执行已登记的恢复：先给当前状态留底，再把快照内容覆盖回来。

    返回恢复的快照名；没有待执行请求返回 None。失败抛 BackupError（标记保留，
    用户处理好磁盘问题后重启会再试一次）。
    """
    from .jsonstore import dump_json

    root = Path(root)
    name = pending_restore(root)
    if not name:
        return None
    base = root / BACKUP_DIR
    source = base / name
    if not source.is_dir():
        (root / PENDING_RESTORE).unlink(missing_ok=True)
        raise BackupError(f"备份「{name}」已不存在，恢复请求已取消。")
    # 先给当前状态留一份：恢复本身也是一次破坏性操作，必须能再退回来。
    # 用开库前的原样备份（按字节复制）：当前库可能正是损坏/被占用才需要恢复，
    # 走 SQLite 接口的 auto_backup 会先失败，把恢复本身挡住。
    backup_before_open(root)
    if not source.is_dir():
        raise BackupError("所选备份在留底过程中被自动清理了，本次恢复已取消（当前数据未改动）。")
    try:
        for fname in FILES:
            src = source / fname
            if not src.is_file():
                continue
            if Path(fname).suffix in (".db", ".sqlite"):
                # 所有库（含 SRM 的 valeo_srm.sqlite）的边车文件都要处理：
                # 先清掉当前的旧 -wal/-shm/-journal，否则会被 SQLite 当成
                # 最新事务回放到恢复出来的库上，新旧混杂；快照里带了边车
                # （开库前原样备份）时再把快照的边车一并恢复。
                for suffix in SIDECAR_SUFFIXES:
                    side = root / f"{fname}{suffix}"
                    if side.exists():
                        side.unlink()
                _copy_file(src, root / fname)
                for suffix in SIDECAR_SUFFIXES:
                    snap_side = source / f"{fname}{suffix}"
                    if snap_side.is_file():
                        _copy_file(snap_side, root / f"{fname}{suffix}")
            else:
                _copy_file(src, root / fname)
        # settings.json 与旧版 .settings.json 是一对：快照里只有其中一个时，
        # 另一个若留着当前版本，启动时会优先读 settings.json，
        # 恢复出来的旧设置等于没生效。快照里没有的那个一并清掉。
        for present, absent in (("settings.json", ".settings.json"),
                                (".settings.json", "settings.json")):
            if (source / present).is_file() and not (source / absent).is_file():
                (root / absent).unlink(missing_ok=True)
        for dname in list(dict.fromkeys(BACKUP_DIRS + DATA_DIRS)):
            src = source / dname
            if src.is_dir():
                # 只对备份范围内的目录做「快照为准」的清理：_回收站/文件互传
                # 不在自动备份范围里，恢复前的留底也救不回它们，不能删。
                _copy_tree(src, root / dname, overwrite=True,
                           prune_extra=dname in BACKUP_DIRS)
    except OSError as exc:
        raise BackupError(f"恢复「{name}」时出错：{_reason(exc)}") from exc
    (root / PENDING_RESTORE).unlink(missing_ok=True)
    dump_json(root / BACKUP_DIR / "恢复记录.json",
              {"snapshot": name, "restored_at": datetime.now().isoformat(timespec="seconds")})
    return name
