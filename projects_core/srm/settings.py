"""SRM 配置：账号、同步间隔、请求间隔。存于数据目录 srm_config.json。

密码只以 DPAPI 密文（password_enc）落盘：明文口令写进 JSON 等于把门户账号
交给任何能打开数据目录的人，而且 srm_config.json 还可能被备份/同步带走。
当前系统不能加密时，口令只保留在本次运行的内存里（不落盘），界面照常可用，
下次启动需要重新输入。读取密码统一用 SrmConfig.secret()，不要直接取 data.password。
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, asdict
from pathlib import Path

from .. import secrets
from ..jsonstore import dump_json, load_json

MIN_INTERVAL_DAYS = 1
MAX_INTERVAL_DAYS = 7
FILENAME = "srm_config.json"


def _as_text(value) -> str:
    """配置文本归一：None / 列表 / 字典 / 布尔视为未填写，数字转数字串。"""
    if value is None or isinstance(value, (bool, list, dict)):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _as_int(value, default: int) -> int:
    """配置整数归一：布尔与无法解析的值回退默认。"""
    if isinstance(value, bool):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


@dataclass
class SrmSettings:
    user: str = ""
    password: str = ""
    password_enc: str = ""
    interval_days: int = 1
    delay_seconds: float = 0.15
    workers: int = 3            # 并发抓取线程数：门户响应慢时是主要提速手段

    def clamp(self) -> "SrmSettings":
        """全部字段类型归一 + 范围钳制：手改 JSON 写错类型也不能让同步崩掉。"""
        self.user = _as_text(self.user).strip()
        self.password = _as_text(self.password)      # 密码不 strip，空格可能是密码的一部分
        self.password_enc = _as_text(self.password_enc).strip()
        self.interval_days = max(MIN_INTERVAL_DAYS, min(
            MAX_INTERVAL_DAYS, _as_int(self.interval_days, MIN_INTERVAL_DAYS)))
        self.workers = max(1, min(6, _as_int(self.workers, 3)))
        try:
            delay = float(self.delay_seconds)
        except (TypeError, ValueError):
            delay = 0.15
        if isinstance(self.delay_seconds, bool) or not math.isfinite(delay):
            delay = 0.15
        self.delay_seconds = max(0.0, min(5.0, delay))
        return self

    @property
    def configured(self) -> bool:
        return bool(_as_text(self.user).strip() and self.secret())

    def secret(self) -> str:
        """门户密码明文。只认密文；解不开时返回空串（原因见 SrmConfig.secret_error）。"""
        enc = _as_text(self.password_enc).strip()
        if enc:
            try:
                return secrets.decrypt(enc)
            except (OSError, ValueError):
                pass
        return ""


class SrmConfig:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.path = self.root / FILENAME
        self.data = SrmSettings()
        self.load_error: str | None = None      # 配置文件读取失败时的说明
        self.secret_error: str | None = None    # 已保存的密码解不开时的说明
        self.save_note: str | None = None       # 保存时给界面的提示（如密码无法加密）
        self._volatile_password = ""            # 无法加密时，仅在本次运行内保留的口令
        self._extra: dict = {}                  # 未知字段：新版写入的配置旧版保存时不丢
        self.load()

    def load(self) -> SrmSettings:
        self.load_error = None
        self._volatile_password = ""            # 重新读取时旧的内存口令不能残留
        self._extra = {}
        # 内容不是对象（列表 / 字符串等）按损坏处理：原文件留底，不悄悄覆盖
        raw, err = load_json(self.path, None, label="门户账号配置（srm_config.json）",
                             check=lambda data: isinstance(data, dict))
        if err:
            self.load_error = err
            self.data = SrmSettings()
        elif isinstance(raw, dict):
            # 未知字段原样保留，保存时写回，避免新旧版本交替使用时丢配置
            self._extra = {k: v for k, v in raw.items()
                           if k not in SrmSettings.__dataclass_fields__}
            self.data = SrmSettings(**{k: v for k, v in raw.items()
                                       if k in SrmSettings.__dataclass_fields__}).clamp()
            if self.data.password:
                # 旧版本/其他平台留下的明文口令：能加密就迁移成密文并清掉明文；
                # 不能加密就只留在内存里，绝不再写回磁盘。
                plain = self.data.password
                self.data.password = ""
                migrated = ""
                if secrets.available():
                    try:
                        migrated = secrets.encrypt(plain)
                    except OSError:
                        migrated = ""
                if migrated:
                    self.data.password_enc = migrated
                    try:
                        dump_json(self.path, {**self._extra, **asdict(self.data)})
                    except OSError:
                        pass
                else:
                    self._volatile_password = plain
        self.secret_error = None
        return self.data

    def secret(self) -> str:
        """取出门户密码。加密保存的解不开时返回空串，并在 secret_error 里说明原因。"""
        self.secret_error = None
        enc = _as_text(self.data.password_enc).strip()
        if enc:
            try:
                return secrets.decrypt(enc)
            except (OSError, ValueError):
                self.secret_error = ("门户密码无法解开（数据目录可能来自其他电脑或其他 Windows 账户），请重新输入密码")
        return self._volatile_password

    @property
    def configured(self) -> bool:
        """账号与密码是否都已配置（密码解不开时也视为未配置）。"""
        return bool(_as_text(self.data.user).strip() and self.secret())

    def require_secret(self) -> str:
        """取出密码；没有配置密码时抛 RuntimeError（中文原因），供同步前调用。

        已保存的密码解不开（数据目录来自其他电脑 / 其他 Windows 账户）时抛出的原因
        是 self.secret_error；根本没存过密码时提示先去设置里填写。
        """
        pwd = self.secret()
        if pwd:
            return pwd
        if self.secret_error:
            raise RuntimeError(self.secret_error)
        raise RuntimeError("尚未配置门户密码，请先在「设置 → Valeo 门户」中填写密码后再同步")

    def save(self) -> str:
        """保存配置。

        密码语义（界面层的密码框内容就是 self.data.password）：
        - 密码框为空时保存 = 清除已保存的密码：明文与密文一起清掉，之后同步会提示「未配置密码」，
          旧密码不会再生效；
        - 密码框非空：能加密就存密文（password_enc）；不能加密时口令只留在内存，
          并在 self.save_note 里说明——任何情况下都不把明文写进 JSON。
        """
        self.save_note = None
        self.root.mkdir(parents=True, exist_ok=True)
        self.data.clamp()
        pwd = _as_text(self.data.password)
        if not pwd:
            self.data.password = ""
            self.data.password_enc = ""
            self._volatile_password = ""
        else:
            enc = ""
            if secrets.available():
                try:
                    enc = secrets.encrypt(pwd)
                except OSError:
                    enc = ""            # 加密不可用时保持明文，登录功能照常可用
            if enc:
                self.data.password_enc = enc
                self.data.password = ""
                self._volatile_password = ""
            else:
                self.data.password_enc = ""
                self.data.password = ""
                self._volatile_password = pwd
                self.save_note = ("当前系统无法加密保存门户密码，密码只在本次运行期间有效，"
                                  "下次启动请重新输入（不会以明文写入磁盘）")
        # 未知字段一并写回；已知字段以当前值为准
        dump_json(self.path, {**self._extra, **asdict(self.data)})
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        return str(self.path)
