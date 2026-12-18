"""Valeo SRM 模块（只读抓取）。

- client：登录、抓取、解析门户页面
- store：SQLite 索引（可重建）
- export：Excel 导出
- settings：账号与同步间隔（1~7 天）

公开名字用 PEP 562 模块级 __getattr__ 懒加载：外壳 / 看板只用 Store 时，
不再连带加载 client（及其 requests 依赖），启动更快；
`from projects_core.srm import ValeoClient` 等写法保持不变。
"""
from importlib import import_module as _import_module

__all__ = ["ValeoClient", "FetchResult", "LoginExpired", "PortalAccessError", "PortalParseError", "PortalSyncError",
           "SyncCancelled", "StageItems", "Store", "StoreWriteError",
           "export_mod", "settings_mod"]

# 公开名 -> (子模块, 子模块内的属性名)；属性名为 None 表示公开名本身就是子模块
_LAZY = {
    "ValeoClient": (".client", "ValeoClient"),
    "FetchResult": (".client", "FetchResult"),
    "LoginExpired": (".client", "LoginExpired"),
    "PortalAccessError": (".client", "PortalAccessError"),
    "PortalParseError": (".client", "PortalParseError"),
    "PortalSyncError": (".client", "PortalSyncError"),
    "SyncCancelled": (".client", "SyncCancelled"),
    "StageItems": (".client", "StageItems"),
    "Store": (".store", "Store"),
    "StoreWriteError": (".store", "StoreWriteError"),
    "export_mod": (".export", None),
    "settings_mod": (".settings", None),
}


def __getattr__(name: str):
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr = target
    module = _import_module(module_name, __name__)
    value = module if attr is None else getattr(module, attr)
    globals()[name] = value     # 缓存：之后直接走模块字典，不再进 __getattr__
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
