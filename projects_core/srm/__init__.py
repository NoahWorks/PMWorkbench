"""Valeo SRM 模块（只读抓取）。

- client：登录、抓取、解析门户页面
- store：SQLite 索引（可重建）
- export：Excel 导出
- settings：账号与同步间隔（1~7 天）
"""
from .client import (ValeoClient, FetchResult, LoginExpired, PortalAccessError, PortalParseError,
                     PortalSyncError, SyncCancelled, StageItems)
from .store import Store, StoreWriteError
from . import export as export_mod
from . import settings as settings_mod

__all__ = ["ValeoClient", "FetchResult", "LoginExpired", "PortalAccessError", "PortalParseError", "PortalSyncError",
           "SyncCancelled", "StageItems", "Store", "StoreWriteError",
           "export_mod", "settings_mod"]
