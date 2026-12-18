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
    """先写临时文件再替换。返回写入的路径。"""
    path = Path(path)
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
