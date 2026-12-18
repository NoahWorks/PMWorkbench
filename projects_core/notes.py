"""备注图片存储。

图片不塞进数据库，按项目分目录落在数据根目录下，库索引只存相对路径。
这样数据目录整体搬移、数据库重建都不影响图片。

    <数据根目录>/_备注/<项目id>/20261211-104512-ab12cd.png
"""

from __future__ import annotations

import hashlib
import os
import shutil
from datetime import datetime
from pathlib import Path

NOTE_DIR = "_备注"
_IMG_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def _clean_project_id(project_id) -> str:
    """project_id 只接受非负整数（或其十进制字符串），杜绝 ../ 之类穿越。"""
    if isinstance(project_id, bool):
        raise ValueError(f"项目 id 无效：{project_id!r}")
    if isinstance(project_id, int):
        pid = project_id
    elif isinstance(project_id, str) and project_id.strip().isdigit():
        pid = int(project_id.strip())
    else:
        raise ValueError(f"项目 id 无效：{project_id!r}")
    if pid < 0:
        raise ValueError(f"项目 id 无效：{project_id!r}")
    return str(pid)


def _project_dir(root: Path, project_id: int) -> Path:
    d = Path(root) / NOTE_DIR / _clean_project_id(project_id)
    d.mkdir(parents=True, exist_ok=True)
    # 备注目录或项目目录被换成符号链接时，图片会写到数据根目录外，拒绝
    if d.is_symlink() or d.parent.is_symlink():
        raise ValueError("备注目录异常（符号链接）")
    return d


def _clean_ext(ext: str) -> str:
    """扩展名白名单：规范成小写带点形式，不在白名单内直接拒绝。"""
    e = str(ext or "").strip().lower()
    if e and not e.startswith("."):
        e = "." + e
    if e not in _IMG_EXT:
        raise ValueError(f"不支持的图片格式：{ext or '未知'}")
    return e


def _reserve(root: Path, project_id: int, stem: str, ext: str):
    """以 O_EXCL 占住一个不重名的目标文件，返回 (路径, fd)。

    同秒同内容前缀重名时递增后缀（-1、-2……），不复用、不覆盖已有文件；
    预置符号链接也算占用，不会跟随写到目录外。
    """
    folder = _project_dir(root, project_id)
    counter = 0
    while counter < 10000:
        name = f"{stem}{ext}" if counter == 0 else f"{stem}-{counter}{ext}"
        dst = folder / name
        try:
            fd = os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            counter += 1
            continue
        return dst, fd
    raise OSError("同名图片过多")


def save_image(root: Path, project_id: int, src: Path | str) -> str:
    """把外部图片复制进备注目录，返回相对数据根目录的路径。"""
    src = Path(src)
    if not src.is_file():
        raise ValueError(f"文件不存在：{src}")
    ext = _clean_ext(src.suffix)
    if src.stat().st_size > 20 * 1024 * 1024:
        raise ValueError("图片超过 20 MB")
    h = hashlib.md5(src.read_bytes()).hexdigest()[:8]
    stem = f"{datetime.now():%Y%m%d-%H%M%S}-{h}"
    dst, fd = _reserve(root, project_id, stem, ext)
    try:
        with os.fdopen(fd, "wb") as out, src.open("rb") as inp:
            shutil.copyfileobj(inp, out)
        shutil.copystat(src, dst)
    except BaseException:
        dst.unlink(missing_ok=True)
        raise
    return str(dst.relative_to(Path(root)))


def save_image_bytes(root: Path, project_id: int, data: bytes, ext: str = ".png") -> str:
    """粘贴板图片直接落盘。"""
    ext = _clean_ext(ext)
    if len(data) > 20 * 1024 * 1024:
        raise ValueError("图片超过 20 MB")
    h = hashlib.md5(data).hexdigest()[:8]
    stem = f"{datetime.now():%Y%m%d-%H%M%S}-{h}"
    dst, fd = _reserve(root, project_id, stem, ext)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
    except BaseException:
        dst.unlink(missing_ok=True)
        raise
    return str(dst.relative_to(Path(root)))


def abs_path(root: Path, rel: str) -> Path:
    """相对路径转绝对路径；解析后不在数据根目录内（含符号链接跳转）则拒绝。"""
    root_resolved = Path(root).resolve()
    target = (root_resolved / str(rel)).resolve()
    if target != root_resolved and root_resolved not in target.parents:
        raise ValueError(f"路径不在数据目录内：{rel}")
    return target


def delete_image(root: Path, rel: str) -> None:
    """删除图片文件；失败静默（文件可能已被手动清理）。目录外路径不删。"""
    try:
        abs_path(root, rel).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass
