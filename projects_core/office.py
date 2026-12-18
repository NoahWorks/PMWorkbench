"""LibreOffice 定位与调用。

CPK/PPK 报告要用 LibreOffice 无头重算模板并读回真实值；收货单要用它把 xlsx 转成 A4 PDF。
用户机器上 LibreOffice 不一定装在 C 盘，也可能是便携版，所以查找顺序与原版一致：

  1. 设置里手填的路径（最优先，一填就准）
  2. 环境变量 SOFFICE_PATH
  3. PATH 里的 soffice / libreoffice
  4. Windows 注册表里的安装路径
  5. 常见安装位置
  6. 各盘符扫描（较慢，只在前面全部落空时才做）

同一时刻只允许一个 LibreOffice 进程在跑（机器资源有限），调用方不必自己加锁。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

_LOCK = threading.Lock()

#: 盘符扫描结果缓存：一次全盘扫描要遍历所有盘符的常见目录，很慢。
#: 失败（返回空）也要缓存，否则每次「快速查找落空」都会再扫一遍。
_SCAN_TTL = 24 * 3600
_scan_cache: dict[str, float | str | None] = {"at": 0.0, "path": None}
_scan_lock = threading.Lock()

_EXE_NAMES = ("soffice", "soffice.exe", "libreoffice", "libreoffice.exe")

_FIXED = [
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    r"C:\Program Files\LibreOffice 7\program\soffice.exe",
    r"C:\Program Files\LibreOffice 24\program\soffice.exe",
    r"C:\Program Files\LibreOffice 25\program\soffice.exe",
    "/opt/libreoffice/program/soffice",
    "/opt/libreoffice25.8/program/soffice",
    "/usr/bin/soffice",
    "/usr/lib/libreoffice/program/soffice",
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
]

# 盘符扫描用的相对位置（Windows）
_DRIVE_REL = [
    r"LibreOffice\program\soffice.exe",
    r"Program Files\LibreOffice\program\soffice.exe",
    r"Program Files (x86)\LibreOffice\program\soffice.exe",
    r"Apps\LibreOffice\program\soffice.exe",
    r"PortableApps\LibreOfficePortable\App\libreoffice\program\soffice.exe",
    r"Software\LibreOffice\program\soffice.exe",
]


def _from_registry() -> str:
    if os.name != "nt":
        return ""
    try:
        import winreg
    except ImportError:
        return ""
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for key in (r"SOFTWARE\LibreOffice\UNO\InstallPath",
                    r"SOFTWARE\Wow6432Node\LibreOffice\UNO\InstallPath"):
            try:
                with winreg.OpenKey(root, key) as k:
                    p, _ = winreg.QueryValueEx(k, "")
            except OSError:
                continue
            if p:
                exe = Path(p) / "soffice.exe"
                if exe.exists():
                    return str(exe)
    return ""


def _scan_drives() -> str:
    if os.name != "nt":
        return ""
    import string
    for letter in string.ascii_uppercase:
        drive = Path(f"{letter}:\\")
        if not drive.exists():
            continue
        for rel in _DRIVE_REL:
            exe = drive / rel
            if exe.exists():
                return str(exe)
    return ""


def _scan_drives_cached() -> str:
    """带 24 小时缓存的盘符扫描；同时只允许一个线程真正去扫。"""
    now = time.time()
    with _scan_lock:
        if now - float(_scan_cache["at"] or 0.0) < _SCAN_TTL:
            return _scan_cache["path"] or ""
        found = _scan_drives()
        _scan_cache["at"], _scan_cache["path"] = now, found or None
        return found


def find_soffice(configured: str = "", scan_drives: bool = True) -> str | None:
    """返回 LibreOffice 可执行文件路径；找不到返回 None。

    scan_drives=False 时不扫各盘符（很快，适合软件启动时用）；
    全盘扫描较慢，只在前面几步都落空、且用户允许等待时再做。
    """
    cfg = (configured or "").strip().strip('"')
    if cfg and Path(cfg).exists():
        return cfg
    env = os.environ.get("SOFFICE_PATH")
    if env and Path(env).exists():
        return env
    for name in _EXE_NAMES:
        found = shutil.which(name)
        if found:
            return found
    for cand in (_from_registry(), *[p for p in _FIXED if Path(p).exists()]):
        if cand:
            return cand
    return (_scan_drives_cached() or None) if scan_drives else None


def version(exe: str) -> str:
    """读 LibreOffice 版本号（如 25.8），用于设置页展示；失败返回空串。"""
    try:
        info = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30)
        text = (info.stdout or "") + (info.stderr or "")
        m = re.search(r"(\d+\.\d+(?:\.\d+)?)", text)
        return m.group(1) if m else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def convert(exe: str, src: Path, out_dir: Path, fmt: str, timeout: int = 180) -> Path:
    """无头转换：把 src 另存为指定格式到 out_dir，返回产出文件。

    每次用独立的用户配置目录（临时目录），避免与用户正在开的 LibreOffice 抢锁；
    转换完即清理。找不到产出文件时抛 RuntimeError 并带上 LibreOffice 的输出。
    """
    src, out_dir = Path(src), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    produced = out_dir / (src.stem + "." + fmt.split(":")[0])
    with _LOCK:
        profile = Path(tempfile.mkdtemp(prefix="lo_profile_"))
        # 先转到 out_dir 内的临时目录，成功后再改名到位：旧同名产物不会
        # 让失败的转换误报成功，失败时旧产物也原样保留。
        tmp_out = Path(tempfile.mkdtemp(prefix=".lo_out_", dir=out_dir))
        try:
            cmd = [exe, "--headless", "--norestore", "--nologo", "--nolockcheck",
                   f"-env:UserInstallation={profile.as_uri()}",
                   "--convert-to", fmt, "--outdir", str(tmp_out), str(src)]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            tmp_produced = tmp_out / produced.name
            if r.returncode != 0 or not tmp_produced.is_file():
                detail = (r.stderr or r.stdout or "").strip()[:300]
                raise RuntimeError(f"LibreOffice 转换失败（exit {r.returncode}）：{detail}")
            tmp_produced.replace(produced)
            return produced
        finally:
            shutil.rmtree(profile, ignore_errors=True)
            shutil.rmtree(tmp_out, ignore_errors=True)
