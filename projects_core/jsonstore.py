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
    try:
        raw = path.read_bytes()
        digest = hashlib.sha1(raw).hexdigest()[:10]
        dest = path.parent / KEEP_DIR / QUARANTINE_DIR / f"{path.name}.{digest}.bak"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            dest.write_bytes(raw)
        return dest
    except OSError:
        return None


def load_json(path, default, *, label: str | None = None, check=None):
    """读取 JSON。返回 (数据, 错误说明)；错误说明为 None 表示读取正常（含文件不存在）。

    check(data) 返回 False 表示内容结构不对，同样按损坏处理。"""
    path = Path(path)
    name = label or path.name
    if not path.exists():
        return default, None
    try:
        text = path.read_text(encoding="utf-8-sig")
        if not text.strip():
            raise ValueError("文件内容为空")
        data = json.loads(text)
        if check is not None and not check(data):
            raise ValueError("文件内容格式不正确")
        return data, None
    except (OSError, ValueError) as exc:
        kept = quarantine(path)
        if kept is None:
            _unquarantined.add(str(path.resolve()))
        where = f"，原文件已留底到 {KEEP_DIR}/{QUARANTINE_DIR}" if kept else ""
        how = "" if kept else "；请立即备份该文件后再继续使用"
        notify(f"{name} 读取失败（{_short(exc)}）{where}，当前按空数据处理{how}")
        return default, f"{name} 读取失败：{_short(exc)}"


def dump_json(path, data) -> Path:
    """先写临时文件再替换。返回写入的路径。"""
    path = Path(path)
    if str(path.resolve()) in _unquarantined:
        raise OSError(
            f"{path.name} 已损坏且没能留底，为避免覆盖原内容已停止写入；"
            f"请先把该文件复制到别处或从 {KEEP_DIR} 恢复后再操作")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def _short(exc) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    return text if len(text) <= 80 else text[:77] + "…"
