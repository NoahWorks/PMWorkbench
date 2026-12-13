"""把异常翻译成给使用者看的中文说明。

错误日志里始终记录完整堆栈；这里只负责界面上弹出的那一句话。
原则：先说「出了什么事、多半是因为什么」，原始英文放在最后，方便反馈时定位。
"""

from __future__ import annotations

import json
import os
import sqlite3
import zipfile


def _quote(text: object) -> str:
    text = str(text).strip()
    return f"（{text}）" if text else ""


def _os_error(exc: OSError) -> str:
    name = type(exc).__name__
    path = ""
    if getattr(exc, "filename", None):
        path = str(exc.filename)
    why = {
        "FileNotFoundError": "找不到文件或文件夹",
        "FileExistsError": "已有同名的文件或文件夹",
        "PermissionError": "没有权限访问，文件可能正被其他程序打开",
        "IsADirectoryError": "目标是一个文件夹，而不是文件",
        "NotADirectoryError": "路径中的一段不是文件夹",
        "FileTooLargeError": "文件超过大小限制",
    }.get(name)
    if why is None:
        code = getattr(exc, "winerror", None) or exc.errno
        why = os.strerror(code) if code else "文件操作失败"
        try:                                   # Windows 上系统语言可能是英文
            if why.isascii():
                why = {
                    2: "找不到文件或文件夹", 3: "找不到路径", 5: "没有权限访问",
                    13: "没有权限访问，文件可能正被其他程序打开", 32: "文件正被其他程序占用",
                    112: "磁盘空间不足", 183: "已有同名的文件或文件夹",
                    # POSIX 常用码：磁盘满、只读、路径过长这几类必须翻成中文，
                    # 否则界面会直接弹系统英文原文
                    20: "目标不是文件夹", 21: "目标是一个文件夹，而不是文件",
                    27: "文件超过系统大小限制", 28: "磁盘空间不足",
                    30: "磁盘或文件夹为只读，无法写入",
                    36: "路径或文件名过长，请缩短后重试",
                    39: "文件夹不是空的，无法删除", 122: "超出磁盘配额，请清理磁盘后重试",
                    145: "文件夹不是空的，无法删除", 206: "路径或文件名过长，请缩短后重试",
                }.get(int(code), why)
        except (TypeError, ValueError):
            pass
    return f"{why}{_quote(path)}"


def explain(exc: BaseException) -> str:
    """返回一句中文说明；认不出的异常也给出中文的类型说明并保留原文。"""
    try:
        return _explain(exc)
    except Exception:                          # 翻译本身不能再把界面弄崩
        return _quote(exc) or "未知错误"


def _explain(exc: BaseException) -> str:
    if isinstance(exc, (ConnectionError, TimeoutError)):      # 这两个也是 OSError 的子类，要先判断
        return "网络连接失败或超时，请检查网络后重试" + _quote(exc)
    if isinstance(exc, OSError):
        text = _os_error(exc)
        extra = str(exc).strip()
        # 已经翻成中文的，不再把系统英文原文拼在后面（界面只给中文）；
        # 没翻出来（整句仍是英文）时保留原文，方便反馈时定位。
        if extra and not text.endswith("）") and text.isascii():
            text += _quote(extra)
        return text

    if isinstance(exc, sqlite3.DatabaseError):
        msg = str(exc)
        if "not a database" in msg or "file is encrypted" in msg or "malformed" in msg:
            return "数据文件已损坏或不是本软件的数据文件"
        if "locked" in msg or "busy" in msg:
            return "数据文件正被其他程序使用，请关闭后重试"
        if "no such table" in msg or "no such column" in msg:
            return "数据结构与当前版本不一致，请更新软件后再试"
        return "数据库操作失败" + _quote(msg)

    if isinstance(exc, zipfile.BadZipFile):
        return "文件不是有效的 Excel 文件，可能已损坏，或扩展名与实际格式不符"
    if isinstance(exc, json.JSONDecodeError):
        return f"文件内容不是有效的数据格式（第 {exc.lineno} 行 第 {exc.colno} 列）"
    if isinstance(exc, UnicodeDecodeError):
        return "无法识别文件编码，请确认文件未被修改且扩展名正确"
    if isinstance(exc, KeyError):
        return f"缺少必需的信息：{exc.args[0] if exc.args else ''}"
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return "网络连接失败或超时，请检查网络后重试" + _quote(exc)
    if isinstance(exc, ImportError):
        return "缺少运行所需的组件" + _quote(getattr(exc, "name", "") or exc)
    if isinstance(exc, (AttributeError,)):
        return "功能执行时遇到内部错误" + _quote(exc)
    if isinstance(exc, StopIteration):
        return "没有找到需要的数据"
    if isinstance(exc, ValueError) and "invalid literal for" in str(exc):
        bad = str(exc).rsplit("'", 2)[1] if str(exc).count("'") >= 2 else str(exc)
        return f"数据格式不正确：「{bad}」不是有效的数字"
    if isinstance(exc, ValueError) and "time data" in str(exc):
        return "日期格式不正确，请按「年-月-日」填写"
    if isinstance(exc, (ValueError, TypeError, IndexError, ArithmeticError, AssertionError)):
        kind = {ValueError: "数据格式不正确", TypeError: "数据类型不符合预期", IndexError: "数据不完整",
                ArithmeticError: "计算出错", AssertionError: "未满足执行条件"}[type(exc)]
        return kind + _quote(exc)
    if not str(exc).strip():
        return f"操作未能完成（{type(exc).__name__}）"
    return "操作未能完成" + _quote(exc) or type(exc).__name__
