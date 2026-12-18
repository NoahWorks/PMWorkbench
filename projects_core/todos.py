"""手动待办：存在数据根目录下的 _待办.json，可关联到具体项目/零件。

与 dashboard 自动生成的待办（开发节点 / 待发货 / 待补资料）分开存放：
自动待办随项目数据变，手动待办是用户自己记的事，重新扫描不会被清掉。
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path

from .jsonstore import dump_json, file_lock, load_json
from .trash import put, rollback

FILENAME = "_待办.json"

# 主窗口与回收站恢复等会各自建 TodoStore；进程内串行化读-改-写，
# 再配合保存前的签名检查，避免旧实例把新条目覆盖掉。
_LOCK = threading.RLock()


def _as_int(value) -> int | None:
    """project_id 归一：数字字符串转 int，其余（布尔/列表/乱码）按未关联处理。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _as_bool(value) -> bool:
    """done 归一：字符串 "false" 不能按真值处理。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().casefold() in ("true", "1", "yes", "y", "是", "完成")
    return False


def _as_text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


@dataclass
class ManualTodo:
    id: str = ""
    project_id: int | None = None
    project_name: str = ""          # 冗余存一份，项目改名后仍能显示
    part_no: str = ""               # 指定零件；留空表示对关联项目的所有零件生效
    text: str = ""
    due: str = ""                   # YYYY-MM-DD，可空
    done: bool = False
    created: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))

    @property
    def due_date(self) -> date | None:
        try:
            return date.fromisoformat(self.due) if isinstance(self.due, str) and self.due else None
        except ValueError:
            return None


class TodoStore:
    def __init__(self, root: Path):
        self.path = Path(root) / FILENAME
        self.items: list[ManualTodo] = []
        self._sig: tuple | None = None
        self.load()

    # ---------------------------------------------------------------- IO
    def _signature(self):
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def load(self):
        """读手动待办文件。文件损坏时原文件留底到 `_备份/损坏留底/`，再按空列表处理。"""
        with _LOCK, file_lock(self.path):  # 跨进程锁：两实例同开不互相覆盖
            sig = self._signature()   # 读前取签名，读期间被改过下次会重读
            self.items = []
            raw, _err = load_json(self.path, None, label="手动待办（_待办.json）",
                                  check=lambda v: isinstance(v, list))
            seen: set[str] = set()
            for d in raw if isinstance(raw, list) else []:
                if not isinstance(d, dict):
                    continue            # 非对象条目跳过，不能让整个清单读不出来
                tid = _as_text(d.get("id")).strip() or uuid.uuid4().hex
                if tid in seen:
                    # 重复 id 会让删除/切换误伤另一条：后出现的重新分配 id
                    tid = uuid.uuid4().hex
                seen.add(tid)
                self.items.append(ManualTodo(
                    id=tid,
                    project_id=_as_int(d.get("project_id")),
                    project_name=_as_text(d.get("project_name")),
                    part_no=_as_text(d.get("part_no")),
                    text=_as_text(d.get("text")),
                    due=_as_text(d.get("due")).strip(),
                    done=_as_bool(d.get("done")),
                    created=_as_text(d.get("created")),
                ))
            self._sig = sig

    def _reload_if_changed(self) -> None:
        """文件被别的实例改过时先重读，避免用旧清单覆盖新条目。"""
        if self._signature() != self._sig:
            self.load()

    def save(self):
        with _LOCK, file_lock(self.path):  # 跨进程锁：两实例同开不互相覆盖
            self.path.parent.mkdir(parents=True, exist_ok=True)
            dump_json(self.path, [asdict(t) for t in self.items])
            self._sig = self._signature()

    # ---------------------------------------------------------------- 增删改
    def add(self, text: str, project_id: int | None = None, project_name: str = "",
            due: str = "", part_no: str = "") -> ManualTodo:
        with _LOCK, file_lock(self.path):  # 跨进程锁：两实例同开不互相覆盖
            self._reload_if_changed()
            t = ManualTodo(id=uuid.uuid4().hex[:12], project_id=_as_int(project_id),
                           project_name=_as_text(project_name), text=_as_text(text).strip(),
                           due=_as_text(due).strip(), part_no=_as_text(part_no).strip())
            self.items.append(t)
            try:
                self.save()
            except Exception:
                self.items.remove(t)
                raise
            return t

    def update(self, tid: str, **changes) -> ManualTodo | None:
        with _LOCK, file_lock(self.path):  # 跨进程锁：两实例同开不互相覆盖
            self._reload_if_changed()
            t = next((x for x in self.items if x.id == tid), None)
            if not t:
                return None
            # 只允许改业务字段并归一类型；id/created 不能被改成重复值
            for k, v in changes.items():
                if k == "project_id":
                    t.project_id = _as_int(v)
                elif k == "done":
                    t.done = _as_bool(v)
                elif k in ("project_name", "part_no", "text", "due"):
                    setattr(t, k, _as_text(v).strip() if k in ("due", "part_no") else _as_text(v))
            self.save()
            return t

    def remove(self, tid: str) -> bool:
        """删除一条待办（先进回收站，再从清单删除并保存）。

        顺序保证：
        - 回收站写入失败 → 抛 OSError（中文原因），清单与内存中的条目保持不变；
        - 清单保存失败 → 撤回刚放进回收站的条目并抛异常，清单保持不变。
        条目不存在时返回 False。
        """
        with _LOCK, file_lock(self.path):  # 跨进程锁：两实例同开不互相覆盖
            self._reload_if_changed()
            gone = next((x for x in self.items if x.id == tid), None)
            if gone is None:
                return False
            meta = put(self.path.parent, "todo", gone.text[:40], asdict(gone))
            keep = self.items
            try:
                self.items = [x for x in self.items if x.id != tid]
                self.save()
            except Exception:
                self.items = keep          # 内存里的清单也恢复原样
                rollback(self.path.parent, meta)
                raise
            return True

    def toggle(self, tid: str) -> ManualTodo | None:
        with _LOCK, file_lock(self.path):  # 跨进程锁：两实例同开不互相覆盖
            self._reload_if_changed()
            t = next((x for x in self.items if x.id == tid), None)
            if t:
                t.done = not t.done
                try:
                    self.save()
                except Exception:
                    t.done = not t.done
                    raise
            return t

    # ---------------------------------------------------------------- 查询
    def open_items(self) -> list[ManualTodo]:
        return [t for t in self.items if not t.done]

