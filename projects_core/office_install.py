"""LibreOffice 下载与静默安装（国内镜像）。

CPK / PPK 的模板重算、收货单转 PDF 都要用 LibreOffice。软件能自动检测已安装的
版本；没装的话，用户可以在这里一键下载官方安装包并装到数据目录下，不必自己去
官网找、也不必装进 Program Files。

只对 Windows 提供安装；其他平台返回明确提示。
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

# 国内镜像（都是官方 stable 目录的完整同步，速度快、不需要代理）
MIRRORS: list[tuple[str, str]] = [
    ("清华镜像", "https://mirrors.tuna.tsinghua.edu.cn/libreoffice/libreoffice/stable/"),
    ("腾讯云镜像", "https://mirrors.cloud.tencent.com/libreoffice/libreoffice/stable/"),
]
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) PMWorkbench"}
SUBDIR = "_LibreOffice"           # 装在数据目录下的这个子文件夹里
CHUNK = 512 * 1024


class Cancelled(Exception):
    """用户取消"""


def _get(url: str, timeout: float = 20) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def versions(base: str) -> list[str]:
    """镜像目录下的版本号列表，从新到旧。"""
    html = _get(base).decode("utf-8", "ignore")
    found = re.findall(r'href="(\d+\.\d+\.\d+)/"', html)
    def key(v: str):
        return tuple(int(x) for x in v.split("."))
    return sorted(set(found), key=key, reverse=True)


def msi_url(base: str, ver: str) -> str:
    return f"{base}{ver}/win/x86_64/LibreOffice_{ver}_Win_x86-64.msi"


def probe(mirror_name: str | None = None) -> tuple[str, str, str]:
    """探测可用版本。返回 (镜像名, 版本号, 下载地址)。

    指定的镜像失败时自动换下一个，全失败才抛异常。
    """
    order = [m for m in MIRRORS if mirror_name is None or m[0] == mirror_name]
    order += [m for m in MIRRORS if m not in order]
    errors = []
    for name, base in order:
        try:
            vs = versions(base)
            if not vs:
                errors.append(f"{name}：目录中没有可用版本")
                continue
            return name, vs[0], msi_url(base, vs[0])
        except (urllib.error.URLError, OSError, ValueError) as exc:
            errors.append(f"{name}：{exc}")
    raise OSError("；".join(errors) or "镜像不可用")


def candidates(mirror_name: str | None = None, max_versions: int = 3) -> list[tuple[str, str, str]]:
    """列出候选下载地址 [(镜像名, 版本号, 地址)]，按镜像顺序、版本从新到旧。

    镜像目录里列出的版本不一定都有 x86-64 的 msi（同步不全、只同步了 arm64 包等），
    下载时若某个地址返回 404，需要按这个列表继续试下一个，不能直接失败。
    """
    order = [m for m in MIRRORS if mirror_name is None or m[0] == mirror_name]
    order += [m for m in MIRRORS if m not in order]
    out: list[tuple[str, str, str]] = []
    for name, base in order:
        try:
            vs = versions(base)
        except (urllib.error.URLError, OSError, ValueError):
            continue
        for ver in vs[:max_versions]:
            out.append((name, ver, msi_url(base, ver)))
    return out


def download(url: str, dest: Path, progress=None, cancelled=None) -> Path:
    """流式下载，progress(已下载, 总字节, 速度说明)。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r, dest.open("wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            if cancelled and cancelled():
                raise Cancelled()
            chunk = r.read(CHUNK)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total, f"{done / 1048576:.0f} / {total / 1048576:.0f} MB"
                         if total else f"{done / 1048576:.0f} MB")
    if total and dest.stat().st_size != total:
        raise OSError(f"下载不完整：{dest.stat().st_size} / {total} 字节")
    return dest


def free_space(path: Path) -> int:
    try:
        return shutil.disk_usage(str(path)).free
    except OSError:
        return 0


def _registry_path() -> str | None:
    """从注册表读 LibreOffice 的实际安装路径（安装程序可能不认 INSTALLLOCATION）。"""
    if not sys.platform.startswith("win"):
        return None
    try:
        import winreg
    except ImportError:
        return None
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for flag in (winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0),
                     winreg.KEY_READ):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\LibreOffice\UNO\InstallPath",
                                    0, flag) as k:
                    val, _ = winreg.QueryValueEx(k, "")
                    if val:
                        return val
            except OSError:
                continue
    return None


def soffice_in(folder: Path) -> Path | None:
    """安装目录里的 soffice.exe。"""
    for rel in ("program/soffice.exe", "program/soffice.bin"):
        p = Path(folder) / rel
        if p.is_file():
            return p
    return None


def _stop(proc) -> None:
    """终止安装进程：先 terminate，等不到就 kill；都失败也不抛（调用方已有明确提示）。"""
    try:
        proc.terminate()
        proc.wait(10)
        return
    except Exception:                       # noqa: BLE001  进程可能已经退出或拒绝终止
        pass
    try:
        proc.kill()
    except Exception:                       # noqa: BLE001
        pass


def install(msi: Path, target: Path, progress=None, cancelled=None,
            timeout: float = 600) -> str:
    """静默安装到 target，返回 soffice 可执行文件路径。

    INSTALLLOCATION 由 LibreOffice 的 MSI 支持；若被忽略，回读注册表拿真实路径。

    cancelled() 返回真时终止安装进程并抛 Cancelled；超过 timeout 秒仍未结束则中止并抛 OSError。
    注意：msiexec 的实际安装由 Windows Installer 服务完成，终止进程后系统里可能仍有安装
    在收尾——所以取消或超时后，调用方必须提示用户稍后确认数据目录下的 _LibreOffice 状态，
    不要直接当作「已干净取消」。
    """
    if not sys.platform.startswith("win"):
        raise OSError("仅支持在 Windows 上自动安装，其他系统请用系统包管理器安装")
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    log = Path(tempfile.gettempdir()) / "pmwb_lo_install.log"
    cmd = ["msiexec", "/i", str(msi), "/qn", f'INSTALLLOCATION="{target}"',
           "REBOOT=ReallySuppress", "/l*v", str(log)]
    # 不捕获输出：msiexec 静默安装几乎不写标准输出，管道满了反而会卡住
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    started = time.monotonic()
    last_note = 0.0
    try:
        while proc.poll() is None:
            if cancelled and cancelled():
                _stop(proc)
                raise Cancelled("安装已取消")
            if time.monotonic() - started > timeout:
                _stop(proc)
                raise OSError(f"安装超过 {max(1, int(timeout // 60))} 分钟仍未结束，已中止。日志：{log}")
            if progress and time.monotonic() - last_note > 2:
                last_note = time.monotonic()
                progress(0, 1, "正在安装 LibreOffice（可能需要几分钟）…")
            time.sleep(0.3)
    finally:
        if proc.poll() is None:
            _stop(proc)
    rc = proc.returncode
    # 0 = 成功；3010 = 成功但需重启
    if rc not in (0, 3010):
        raise OSError(f"安装失败（返回码 {rc}）。"
                      f"可能是权限不足，请以管理员身份运行本软件后重试。日志：{log}")

    found = soffice_in(target)
    if found:
        return str(found)
    reg = _registry_path()
    if reg:
        found = soffice_in(Path(reg))
        if found:
            return str(found)
    raise OSError("安装已完成，但未找到 soffice.exe。请在设置中手动指定路径。")


def ensure(target_root: Path, mirror: str | None = None,
           progress=None, cancelled=None) -> str:
    """完整流程：探测 → 下载 → 安装。progress(已完成, 总量, 阶段文字)。

    下载按 candidates() 的顺序逐个尝试：镜像目录里列出的版本不一定都带 x86-64 的
    msi，某个地址返回 404 时自动换下一个地址（同镜像的其他版本 → 其他镜像），
    全部失败才报错，并给出中文说明与实际试过的地址。

    返回值：soffice 可执行文件路径。
    """
    target = Path(target_root) / SUBDIR
    if progress:
        progress(0, 0, "正在连接镜像…")
    cands = candidates(mirror)
    if not cands:
        raise OSError("无法连接到 LibreOffice 下载镜像，请检查网络，或在设置中手动指定 soffice.exe 路径。")

    need = 400 * 1048576                       # 安装包约 360 MB，留点余量
    if free_space(Path(target_root)) < need:
        raise OSError("磁盘剩余空间不足 400 MB，请清理后再试")

    tmp = Path(tempfile.mkdtemp(prefix="pmwb_lo_"))
    try:
        msi = None
        errors: list[str] = []
        for name, cand_ver, url in cands:
            if progress:
                progress(0, 0, f"正在从{name}下载 {cand_ver}…")
            dest = tmp / f"LibreOffice_{cand_ver}.msi"
            try:
                download(url, dest, progress=progress, cancelled=cancelled)
                msi = dest
                break
            except Cancelled:
                raise
            except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError) as exc:
                # 404 / 网络错误：换下一个地址重试，不能让用户卡在一个失效的链接上
                errors.append(f"{name} {cand_ver}：{exc}")
                dest.unlink(missing_ok=True)
                continue
        if msi is None:
            raise OSError("下载安装包失败：所有候选地址均不可用。\n"
                          + "\n".join(errors[:6])
                          + "\n可在设置中手动指定 soffice.exe 路径，或到官网下载安装。")
        if progress:
            progress(0, 1, "正在安装…")
        exe = install(msi, target, progress=progress, cancelled=cancelled)
        return exe
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cleanup_partial(target_root: Path) -> None:
    """卸载后或安装失败后清理残留（不动数据目录其他内容）。"""
    folder = Path(target_root) / SUBDIR
    if folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)
