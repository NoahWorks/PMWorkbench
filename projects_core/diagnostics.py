"""一键诊断包：把「问用户要信息」变成「打开软件点一下」。

包含：版本信息、运行环境、健康检查报告、最近日志（截断）、设置项
（webhook / 密码等敏感值只保留是否填写，不写明文）。生成到
<数据目录>/_生成文件/诊断包_YYYYmmdd_HHMMSS.zip，可直接发给维护人员。
"""
from __future__ import annotations

import platform
import shutil
import sys
import zipfile
from datetime import datetime
from pathlib import Path

from . import app_version, health

#: 设置里凡键名含这些词，一律打码，绝不把凭据写进诊断包
_SENSITIVE = ("webhook", "password", "passwd", "secret", "token", "key")
#: 日志只带每个文件最后 512 KB，避免诊断包过大
_LOG_TAIL_BYTES = 512 * 1024


def _mask_settings(data: dict) -> list[str]:
    lines = []
    for key in sorted(data):
        value = data.get(key)
        if any(w in str(key).lower() for w in _SENSITIVE):
            lines.append(f"{key} = {'（已填写，已隐藏）' if value else '（空）'}")
        else:
            lines.append(f"{key} = {value!r}")
    return lines


def _log_files(root: Path) -> list[Path]:
    folder = Path(root) / "_日志"
    if not folder.is_dir():
        return []
    try:
        return [p for p in folder.glob("*.log") if p.is_file()]
    except OSError:
        return []


def build_bundle(root, settings=None) -> Path:
    """生成诊断包并返回 zip 路径；调用方负责显示路径。"""
    root = Path(root)
    out_dir = root / "_生成文件"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = out_dir / f"诊断包_{stamp}.zip"
    tmp = out_dir / f"_diag_{stamp}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        lines = [
            "PMWorkbench 诊断包",
            "=" * 32,
            f"生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
            f"版本：{app_version.version_tag()}",
            f"数据目录：{root}",
            "",
            "运行环境",
            "-" * 32,
            f"Python：{sys.version}",
            f"可执行文件：{sys.executable}",
            f"操作系统：{platform.platform()}",
            f"处理架构：{platform.machine()}",
            f"PySide6：{_pyside_version()}",
            "",
            "健康检查",
            "-" * 32,
        ]
        try:
            report = health.check_health(root)
            lines.append(health.format_text_report(report))
        except Exception as exc:       # noqa: BLE001  诊断本身失败也要留痕
            lines.append(f"健康检查执行失败：{exc}")
        if settings is not None:
            lines += ["", "设置项（敏感值已隐藏）", "-" * 32]
            lines += _mask_settings(dict(getattr(settings, "data", {}) or {}))
        (tmp / "诊断信息.txt").write_text("\n".join(lines), encoding="utf-8")

        for log in _log_files(root):
            try:
                data = log.read_bytes()
                if len(data) > _LOG_TAIL_BYTES:
                    data = data[-_LOG_TAIL_BYTES:]
                (tmp / f"日志_{log.name}").write_bytes(data)
            except OSError:
                continue

        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in tmp.iterdir():
                zf.write(f, arcname=f.name)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return target


def _pyside_version() -> str:
    try:
        import PySide6
        return getattr(PySide6, "__version__", "已安装（版本未知）")
    except Exception:                  # noqa: BLE001
        return "未安装（无法验证界面）"
