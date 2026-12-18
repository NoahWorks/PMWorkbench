"""数据文件的安全读写。

两条规矩：
  1. 读取失败不当成「没有数据」悄悄吞掉——先把原文件复制一份到 `_备份/损坏留底/`，
     再返回默认值，并通过提示通道告诉用户。这样后续保存不会让原内容彻底消失。
  2. 保存一律先写临时文件再替换，写一半断电也不会留下残缺文件。

提示通过 notice 模块发出，由界面层决定显示方式。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

from . import notice

notify = notice.notify

KEEP_DIR = "_备份"
QUARANTINE_DIR = "损坏留底"

set_notifier = notice.set_notifier

#: 读坏了、又没能留底成功的文件。此时再写回会覆盖掉唯一一份原内容，
#: dump_json 见到它就拒绝写入，等用户手工备份后再决定。
_unquarantined: set[str] = set()

# ---------------------------------------------------------------- 跨进程锁
#
# 同一数据目录被两个软件实例同时打开时，各 store 的进程内 RLock 只能防本进程
# 线程，防不了另一个进程的「读-改-写」互相覆盖。file_lock 在数据文件旁放一个
# .<文件名>.lock 锁文件，用操作系统文件锁（Windows msvcrt / POSIX fcntl）把
# 临界区串行化。拿不到锁（超时/锁文件不可写）时降级为只靠进程内锁继续，
# 并通过提示通道记录——宁可冒小概率覆盖，也不能把软件卡死或存不了数据。

_LOCK_TIMEOUT = 5.0          # 等跨进程锁的最长秒数，超时降级不死等
_lock_registry: dict[str, threading.RLock] = {}
_lock_depth: dict[str, int] = {}
_lock_registry_guard = threading.Lock()


def _process_lock(key: str) -> threading.RLock:
    with _lock_registry_guard:
        lock = _lock_registry.get(key)
        if lock is None:
            lock = _lock_registry[key] = threading.RLock()
        return lock


class _FileLock:
    """可重入的跨进程文件锁（同一线程嵌套获取同一文件只真正加锁一次）。"""

    def __init__(self, path, timeout: float = _LOCK_TIMEOUT):
        self.path = Path(path)
        self.key = str(self.path.resolve())
        self.timeout = timeout
        self._rlock = _process_lock(self.key)
        self._fd: int | None = None
        self._held = False        # 是否真正拿到了操作系统锁（降级时为 False）

    def __enter__(self):
        self._rlock.acquire()
        try:
            depth = _lock_depth.get(self.key, 0)
            _lock_depth[self.key] = depth + 1
            if depth == 0:
                self._acquire_os_lock()
        except BaseException:
            depth = _lock_depth.get(self.key, 1) - 1
            if depth <= 0:
                _lock_depth.pop(self.key, None)
            else:
                _lock_depth[self.key] = depth
            self._rlock.release()
            raise
        return self

    def __exit__(self, *exc):
        try:
            depth = _lock_depth.get(self.key, 1) - 1
            if depth <= 0:
                _lock_depth.pop(self.key, None)
                self._release_os_lock()
            else:
                _lock_depth[self.key] = depth
        finally:
            self._rlock.release()
        return False

    def _acquire_os_lock(self) -> None:
        lock_path = self.path.parent / f".{self.path.name}.lock"
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        except OSError:
            notify(f"{self.path.name} 跨进程锁文件不可写，已降级为单进程保护；"
                   "请不要同时打开两个软件实例操作同一数据目录")
            return
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"0")     # msvcrt 按字节区间加锁，文件不能为空
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fd, self._held = fd, True
                return
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        os.close(fd)
        notify(f"{self.path.name} 正被另一个软件实例占用，等待超时后已继续保存；"
               "如同时打开了两个实例，请关掉其中一个")

    def _release_os_lock(self) -> None:
        if self._fd is None:
            return
        fd, self._fd, self._held = self._fd, None, False
        try:
            if sys.platform == "win32":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(fd)


def file_lock(path, timeout: float = _LOCK_TIMEOUT) -> _FileLock:
    """跨进程锁上下文：罩住某数据文件的「读-改-写」临界区。

    锁文件放在数据文件同目录（.<文件名>.lock），不删除（删锁文件有竞态）。
    超时/失败降级为进程内锁并提示，不抛异常、不死等。"""
    return _FileLock(path, timeout)

def quarantine(path: Path) -> Path | None:
    """把读不出来的文件复制到 `_备份/损坏留底/`。同一内容只留一份。返回留底路径，失败返回 None。"""
    path = Path(path)
    tmp = None
    try:
        raw = path.read_bytes()
        digest = hashlib.sha1(raw).hexdigest()[:10]
        dest = path.parent / KEEP_DIR / QUARANTINE_DIR / f"{path.name}.{digest}.bak"
        dest.parent.mkdir(parents=True, exist_ok=True)
        # 已有留底但内容不完整（上次写一半中断）时不能当作留底成功，要重新写一份完整的。
        if dest.is_file() and dest.read_bytes() == raw:
            return dest
        tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, dest)
        tmp = None
        return dest
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return None


def load_json(path, default, *, label: str | None = None, check=None):
    """读取 JSON。返回 (数据, 错误说明)；错误说明为 None 表示读取正常（含文件不存在）。

    check(data) 返回 False 表示内容结构不对，同样按损坏处理。"""
    path = Path(path)
    name = label or path.name
    if not path.exists():
        # 原文件已不在，没有需要保护的原内容，解除之前的写入封锁（自愈）。
        _unquarantined.discard(str(path.resolve()))
        return default, None
    try:
        text = path.read_text(encoding="utf-8-sig")
        if not text.strip():
            raise ValueError("文件内容为空")
        data = json.loads(text)
        if check is not None and not check(data):
            raise ValueError("文件内容格式不正确")
        # 文件已能正常读出（用户已修复/换回），之前的封锁不再成立。
        _unquarantined.discard(str(path.resolve()))
        return data, None
    except (OSError, ValueError) as exc:
        kept = quarantine(path)
        if kept is None:
            _unquarantined.add(str(path.resolve()))
        else:
            # 这次留底成功了，旧的封锁可以解除，后续保存不必反复失败。
            _unquarantined.discard(str(path.resolve()))
        where = f"，原文件已留底到 {KEEP_DIR}/{QUARANTINE_DIR}" if kept else ""
        how = "" if kept else "；请立即备份该文件后再继续使用"
        notify(f"{name} 读取失败（{_short(exc)}）{where}，当前按空数据处理{how}")
        return default, f"{name} 读取失败：{_short(exc)}"


def dump_json(path, data) -> Path:
    """先写临时文件再替换（跨进程锁内完成）。返回写入的路径。"""
    path = Path(path)
    with file_lock(path):
        return _dump_json_locked(path, data)


def _dump_json_locked(path: Path, data) -> Path:
    key = str(path.resolve())
    if key in _unquarantined:
        # 保存前再试一次留底：原文件已被删掉、或留底目录已恢复可写时自动解除封锁，
        # 不让一次留底失败把这个文件在本进程里永久锁死。
        if not path.exists() or quarantine(path) is not None:
            _unquarantined.discard(key)
        else:
            raise OSError(
                f"{path.name} 已损坏且没能留底，为避免覆盖原内容已停止写入；"
                f"请先把该文件复制到别处或从 {KEEP_DIR} 恢复后再操作")
    path.parent.mkdir(parents=True, exist_ok=True)
    # 临时名带随机后缀：多个窗口/线程同时保存同一文件时不会互相踩临时文件。
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _short(exc) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    return text if len(text) <= 80 else text[:77] + "…"
