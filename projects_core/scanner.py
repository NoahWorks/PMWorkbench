"""磁盘扫描工具：列出旧项目文件夹里的文件。

项目现在只存数据库、默认没有文件夹，这里**不再**把文件夹内容写回数据库：
旧版本的同步逻辑会把「读不到 project.json」的文件夹当成空资料覆盖回库，
在数据目录选错或文件被杀毒软件占用时会清掉项目信息。扫描回写已停用，
只保留只读的文件清单工具（collect_files），供旧项目补扫文件索引使用。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .database import ProjectDatabase
from .models import FileEntry
from .taxonomy import category_of


@dataclass
class SyncReport:
    added: int = 0            # 新入库的项目数
    updated: int = 0          # 元数据有变化的项目数
    removed: int = 0          # 被删除的项目数
    files_indexed: int = 0    # 扫描到的文件总数
    files_added: int = 0
    files_updated: int = 0
    files_removed: int = 0
    errors: list = field(default_factory=list)     # 读取失败的文件夹及原因

    @property
    def changed(self) -> bool:
        """这次同步有没有改动索引。没有改动时，界面不必刷新。"""
        return bool(self.added or self.updated or self.removed
                    or self.files_added or self.files_updated or self.files_removed)

    def summary(self) -> str:
        return (f"新增 {self.added}，更新 {self.updated}，移除 {self.removed}，"
                f"索引文件 {self.files_indexed} 个"
                f"（文件新增 {self.files_added} / 更新 {self.files_updated} / 移除 {self.files_removed}）")


def collect_files(folder: Path) -> list[FileEntry]:
    """遍历项目文件夹全部文件（含子目录），返回带分类信息的 FileEntry 列表。

    用 os.scandir 逐层展开：目录项自带类型和大小/时间，每个文件只多一次系统调用
    （rglob + is_file + stat 要三次）。文件多时差距明显，Windows 上尤其如此。
    """
    entries: list[FileEntry] = []
    stack = [folder]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                            continue
                        if not entry.is_file():
                            continue
                        st = entry.stat()
                    except OSError:
                        continue                # 扫描过程中被移走、或无权读取的条目，跳过
                    path = Path(entry.path)
                    rel = path.relative_to(folder).as_posix()
                    cat_folder, code = category_of(rel)
                    entries.append(FileEntry(
                        rel_path=rel,
                        filename=entry.name,
                        size=st.st_size,
                        mtime=datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds"),
                        category=code, folder=cat_folder))
        except OSError:
            continue                # 目录无权限/已消失：跳过该目录，不中断全扫描
    entries.sort(key=lambda e: e.rel_path)
    return entries


class Scanner:
    """保留类名供旧调用点构造；`sync()` 不再写库，只返回一份空报告。"""

    def __init__(self, db: ProjectDatabase, root: Path):
        self.db = db
        self.root = Path(root)

    def sync(self) -> SyncReport:
        """不写库：项目信息以数据库为准，磁盘文件夹不再回写。

        旧版本在这里按文件夹重建项目，读不到 project.json 时会把已有项目覆盖成空资料。
        现在返回空报告，调用方不需要做任何事。
        """
        return SyncReport()

    def rebuild(self) -> SyncReport:
        """同 `sync()`：不再重建，项目库以数据库为准。"""
        return self.sync()
