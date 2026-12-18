"""软件设置：存在数据根目录下的 settings.json（随数据目录整体搬移）。

旧版本用的是隐藏文件名 .settings.json，资源管理器默认不显示；启动时如果只找到旧文件，
会自动按旧内容写出一份 settings.json（旧文件原样保留，不删除），之后以新文件为准。

键说明：
  soffice_path   LibreOffice 可执行文件路径。收货单转 PDF、CPK 模板重算都依赖它。
                 留空 = 自动查找（环境变量 → PATH → 注册表 → 常见位置 → 各盘符）
  cpk_keep_xlsx  生成收货单 PDF 时是否同时保留填好的 xlsx（默认 True）
  cpk_verify_office  CPK/PPK 报告是否调用 LibreOffice 重算校验（默认 False）
                 关闭时用内置算法按模板口径算值后直接写模板，每份秒级出结果；
                 开启后每份需 1~3 分钟，用于对内置算法结果做独立复核。
  cpk_allow_upgrade  CPK/PPK 数据小数位不够时是否允许自动升位（默认 True）
                 关闭后严格按填写的小数位生成，做不到就报错并说明是哪几行。
"""

from __future__ import annotations

import threading
from pathlib import Path

from .jsonstore import dump_json, file_lock, load_json

# 多个 AppSettings 实例（主窗口、设置页、CPK 页各自建）可能同时保存；
# 进程内用同一把锁串行化「重读-合并-写入」，避免互相覆盖。
_LOCK = threading.RLock()

FILENAME = "settings.json"
#: 旧版本的隐藏文件名，只用于读取迁移，不再写入
LEGACY_FILENAME = ".settings.json"

DEFAULTS: dict[str, object] = {
    "soffice_path": "",
    "cpk_keep_xlsx": True,
    "cpk_verify_office": False,
    "cpk_allow_upgrade": True,
    # 到期提醒：每天最多三条（早/中/晚三个时段），推送到群机器人或微信推送服务
    "reminder_enabled": False,
    "reminder_kind": "wecom",
    "reminder_webhook": "",
    "reminder_muted": False,
    "reminder_morning": True,
    "reminder_noon": True,
    "reminder_evening": True,
    "update_repo": "NoahWorks/PMWorkbench",
    "update_check_hours": 6,
    # 自动更新：启动后检查一次（6 小时内不重复），有新版本直接下载并升级
    "update_auto_check": True,
    "update_auto_install": True,
    "update_last_check": "",
    "portal_visible": None,          # 门户页面是否显示；None=首次启动按账号配置迁移
    "shared_warned": False,
    "reminder_days": 3,
}


def _normalize(key: str, value):
    """按默认值类型归一一个设置值；类型不对又归一不了时回退默认值。

    手工改 settings.json 时很容易把布尔写成 "false"、把数字写成 "6"：
    前者在 Python 里是真值，后者会让 int(...) 之外的比较/运算出问题，
    所以读入和 set() 时都先过一遍这里。
    """
    default = DEFAULTS[key]
    if isinstance(default, bool) or default is None:
        # portal_visible 的默认值是 None，取值只能是 None 或布尔
        if value is None:
            return None if default is None else default
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            v = value.strip().casefold()
            if v in ("true", "1", "yes", "y", "是", "开"):
                return True
            if v in ("false", "0", "no", "n", "否", "关"):
                return False
        return default
    if isinstance(default, int):
        if isinstance(value, bool):
            return default
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str):
            try:
                return int(value.strip())
            except ValueError:
                try:
                    num = float(value.strip())
                except ValueError:
                    return default
                return int(num) if num.is_integer() else default
        return default
    # 字符串项：数字可以无损转成文本，列表/字典等一律回退默认
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return default


class AppSettings:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.path = Path(root) / FILENAME
        self.legacy_path = Path(root) / LEGACY_FILENAME
        self.data: dict = dict(DEFAULTS)
        # 文件里本版本不认识的键（新版本写入的设置等）原样保留，保存时写回，
        # 不能因为用旧版本打开一次就把它们抹掉。
        self._extra: dict = {}
        # 上次读入/保存时的快照：save() 据此判断本实例改了哪些键，
        # 只把这些键覆盖到文件最新内容上，不冲掉其他实例刚保存的修改。
        self._loaded: dict = dict(DEFAULTS)
        self._loaded_extra: dict = {}
        # 旧文件迁移后若新文件没写成，内存里保留旧设置，不再 reload 成默认值
        if not self._migrate_legacy() or self.path.exists():
            self.reload()

    @staticmethod
    def _absorb(raw) -> tuple[dict, dict]:
        """把文件内容拆成（已知键归一后的完整数据，未知键原样）。"""
        data = dict(DEFAULTS)
        extra: dict = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k in DEFAULTS:
                    data[k] = _normalize(k, v)
                else:
                    extra[k] = v
        return data, extra

    def _migrate_legacy(self) -> bool:
        """旧版隐藏文件 → 新文件名。只在旧文件存在、新文件不存在时执行一次。

        返回是否已把旧设置读进内存。
        """
        if self.path.exists() or not self.legacy_path.is_file():
            return False
        raw, _err = load_json(self.legacy_path, None,
                              label="软件设置（.settings.json）",
                              check=lambda v: isinstance(v, dict))
        if not isinstance(raw, dict):
            return False
        self.data, self._extra = self._absorb(raw)
        try:
            self.save()                      # 旧文件保留，避免迁移失败时丢设置
        except OSError:
            pass
        return True

    def reload(self) -> None:
        """重新读文件。文件不存在/损坏/删了某个键时对应项回到默认值，
        不保留内存里的旧值（否则「删掉设置想恢复默认」永远不生效）。"""
        with _LOCK, file_lock(self.path):  # 跨进程锁：两实例同开不互相覆盖
            raw, _err = load_json(self.path, None, label="软件设置（settings.json）",
                                  check=lambda v: isinstance(v, dict))
            self.data, self._extra = self._absorb(raw)
            self._loaded = dict(self.data)
            self._loaded_extra = dict(self._extra)

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def set(self, key: str, value) -> None:
        if key not in DEFAULTS:
            raise KeyError(f"未知设置项：{key}")
        self.data[key] = _normalize(key, value)
        self.save()

    def save(self) -> None:
        with _LOCK, file_lock(self.path):  # 跨进程锁：两实例同开不互相覆盖
            # 保存前重读：以文件最新内容为底，只覆盖本实例真正改过的键，
            # 未知键和其他实例刚保存的修改都保留下来。
            raw, _err = load_json(self.path, None, label="软件设置（settings.json）",
                                  check=lambda v: isinstance(v, dict))
            if isinstance(raw, dict):
                merged, extra = self._absorb(raw)
                for k in DEFAULTS:
                    if self.data.get(k) != self._loaded.get(k):
                        merged[k] = _normalize(k, self.data.get(k))
                if self._extra != self._loaded_extra:
                    extra = dict(self._extra)
            else:
                # 文件不存在或已损坏（损坏的原文件已由 load_json 留底）：
                # 以内存数据为准写入，不把现有设置重置成默认值。
                merged = {k: _normalize(k, self.data.get(k)) for k in DEFAULTS}
                extra = dict(self._extra)
            payload = dict(merged)
            payload.update(extra)
            dump_json(self.path, payload)
            self.data, self._extra = merged, extra
            self._loaded = dict(merged)
            self._loaded_extra = dict(extra)
