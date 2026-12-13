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

from pathlib import Path

from .jsonstore import dump_json, load_json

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


class AppSettings:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.path = Path(root) / FILENAME
        self.legacy_path = Path(root) / LEGACY_FILENAME
        self.data: dict = dict(DEFAULTS)
        self._migrate_legacy()
        self.reload()

    def _migrate_legacy(self) -> None:
        """旧版隐藏文件 → 新文件名。只在旧文件存在、新文件不存在时执行一次。"""
        if self.path.exists() or not self.legacy_path.is_file():
            return
        raw, _err = load_json(self.legacy_path, None,
                              label="软件设置（.settings.json）",
                              check=lambda v: isinstance(v, dict))
        if not isinstance(raw, dict):
            return
        self.data.update({k: v for k, v in raw.items() if k in DEFAULTS})
        try:
            self.save()                      # 旧文件保留，避免迁移失败时丢设置
        except OSError:
            pass

    def reload(self) -> None:
        raw, _err = load_json(self.path, None, label="软件设置（settings.json）",
                              check=lambda v: isinstance(v, dict))
        if isinstance(raw, dict):
            self.data.update({k: v for k, v in raw.items() if k in DEFAULTS})

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def set(self, key: str, value) -> None:
        if key not in DEFAULTS:
            raise KeyError(f"未知设置项：{key}")
        self.data[key] = value
        self.save()

    def save(self) -> None:
        dump_json(self.path, self.data)
