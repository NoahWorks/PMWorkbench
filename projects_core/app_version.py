"""软件版本号（覆盖更新用）。

版本号命名沿用安装包：v1210a = 2026 年 12 月 10 日第 a 版。
"""

from __future__ import annotations

__version__ = "1.2.1"
BUILD_DATE = "2026-12-14"


def version_text() -> str:
    """给界面显示用：v1.1.4 · 2026-12-13"""
    return f"v{__version__} · {BUILD_DATE}"


def version_tag() -> str:
    """给日志用：v1.1.4 (2026-12-13)"""
    return f"v{__version__} ({BUILD_DATE})"
