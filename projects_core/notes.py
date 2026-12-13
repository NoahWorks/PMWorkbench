"""备注图片存储。

图片不塞进数据库，按项目分目录落在数据根目录下，库索引只存相对路径。
这样数据目录整体搬移、数据库重建都不影响图片。

    <数据根目录>/_备注/<项目id>/20261211-104512-ab12cd.png
"""

from __future__ import annotations

import hashlib
import shutil
from datetime import datetime
from pathlib import Path

NOTE_DIR = "_备注"
_IMG_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def _project_dir(root: Path, project_id: int) -> Path:
    d = Path(root) / NOTE_DIR / str(project_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_image(root: Path, project_id: int, src: Path | str) -> str:
    """把外部图片复制进备注目录，返回相对数据根目录的路径。"""
    src = Path(src)
    if not src.is_file():
        raise ValueError(f"文件不存在：{src}")
    ext = src.suffix.lower()
    if ext not in _IMG_EXT:
        raise ValueError(f"不支持的图片格式：{ext or '未知'}")
    if src.stat().st_size > 20 * 1024 * 1024:
        raise ValueError("图片超过 20 MB")
    h = hashlib.md5(src.read_bytes()).hexdigest()[:8]
    name = f"{datetime.now():%Y%m%d-%H%M%S}-{h}{ext}"
    dst = _project_dir(root, project_id) / name
    if not dst.exists():
        shutil.copy2(src, dst)
    return str(dst.relative_to(Path(root)))


def save_image_bytes(root: Path, project_id: int, data: bytes, ext: str = ".png") -> str:
    """粘贴板图片直接落盘。"""
    if len(data) > 20 * 1024 * 1024:
        raise ValueError("图片超过 20 MB")
    h = hashlib.md5(data).hexdigest()[:8]
    name = f"{datetime.now():%Y%m%d-%H%M%S}-{h}{ext}"
    dst = _project_dir(root, project_id) / name
    if not dst.exists():
        dst.write_bytes(data)
    return str(dst.relative_to(Path(root)))


def abs_path(root: Path, rel: str) -> Path:
    return Path(root) / rel


def delete_image(root: Path, rel: str) -> None:
    """删除图片文件；失败静默（文件可能已被手动清理）。"""
    try:
        abs_path(root, rel).unlink(missing_ok=True)
    except OSError:
        pass
