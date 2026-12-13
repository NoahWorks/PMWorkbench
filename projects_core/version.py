"""数据版本号：判断「各页面的数据有没有变」，没变就不重建界面。

页面每次被切到时会刷新。重建控件是切页变慢的原因之一，而大多数时候数据根本没变。
这里给出一个便宜的版本号，任一页刷新前先比一下，相同就跳过。

版本号由三部分组成：
  1. 数据库连接累计改动的行数——所有经过索引的写入（项目、文件、归档、里程碑……）都会让它变大；
  2. 一个手动递增的计数——给不经过本连接的改动用（例如后台线程用独立连接做的同步）；
  3. 发货台账、变更历史两个数据文件的修改时间与大小——它们不走数据库。
"""

from __future__ import annotations

import os

from .history import FILENAME as HISTORY_FILE
from .shipping import FILENAME as SHIP_FILE


class DataVersion:
    def __init__(self, db):
        self.db = db
        self.extra = 0

    def current(self) -> tuple:
        stamps = []
        for name in (SHIP_FILE, HISTORY_FILE):
            try:
                st = os.stat(self.db.root / name)
                stamps.append((st.st_mtime_ns, st.st_size))
            except OSError:
                stamps.append(None)
        return (self.db.conn.total_changes, self.extra, *stamps)


def stamp_of(version, *extra):
    """页面刷新前调用：返回当前版本号；version 为 None（页面单独构造、没挂版本号）时返回 None，表示每次都刷新。"""
    return None if version is None else (version.current(), *extra)


def is_unchanged(version, last, *extra) -> bool:
    """版本号存在且与上次相同 → 数据没变，页面可以不重建。"""
    return last is not None and stamp_of(version, *extra) == last
