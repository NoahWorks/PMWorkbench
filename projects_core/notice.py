"""全软件共用的提示通道。

核心层不认识界面：数据读取失败这类「不该静默、又不值得弹窗」的情况，
通过 notify() 发出去，由界面层决定怎么显示（状态栏 / 轻提示 / 消息框）。
同一条提示 60 秒内只发一次，避免反复刷新界面时刷屏。
"""

from __future__ import annotations

import sys
import time

_notifier = None
_last: dict[str, float] = {}
THROTTLE_SECONDS = 60.0


def set_notifier(fn) -> None:
    """fn(message: str) -> None；传入 None 恢复为输出到错误输出。"""
    global _notifier
    _notifier = fn


def notify(message: str) -> None:
    now = time.monotonic()
    if now - _last.get(message, 0.0) < THROTTLE_SECONDS:
        return
    _last[message] = now
    if len(_last) > 50:
        for k in list(_last)[: len(_last) - 50]:
            _last.pop(k, None)
    if _notifier is not None:
        try:
            _notifier(message)
            return
        except Exception:
            pass
    print(f"[提示] {message}", file=sys.stderr)


def data_error(what: str, exc=None) -> None:
    """「读取 XX 数据失败，当前显示可能不完整」类的统一提示。"""
    from .errtext import explain
    detail = f"（{explain(exc)}）" if exc is not None and str(exc).strip() else ""
    text = f"{what}读取失败{detail}，相关内容当前显示为空；如原数据仍在，请先备份再操作"
    notify(text[:200])
