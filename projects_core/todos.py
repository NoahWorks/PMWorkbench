"""手动待办：存在数据根目录下的 _待办.json，可关联到具体项目/零件。

与 dashboard 自动生成的待办（开发节点 / 待发货 / 待补资料）分开存放：
自动待办随项目数据变，手动待办是用户自己记的事，重新扫描不会被清掉。
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path

from .jsonstore import dump_json, load_json
from .trash import put, rollback

FILENAME = "_待办.json"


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
            return date.fromisoformat(self.due) if self.due else None
        except ValueError:
            return None


class TodoStore:
    def __init__(self, root: Path):
        self.path = Path(root) / FILENAME
        self.items: list[ManualTodo] = []
        self.load()

    # ---------------------------------------------------------------- IO
    def load(self):
        """读手动待办文件。文件损坏时原文件留底到 `_备份/损坏留底/`，再按空列表处理。"""
        self.items = []
        raw, _err = load_json(self.path, None, label="手动待办（_待办.json）",
                              check=lambda v: isinstance(v, list))
        for d in raw if isinstance(raw, list) else []:
            try:
                self.items.append(ManualTodo(
                    id=str(d.get("id") or uuid.uuid4().hex),
                    project_id=d.get("project_id"),
                    project_name=str(d.get("project_name") or ""),
                    part_no=str(d.get("part_no") or ""),
                    text=str(d.get("text") or ""),
                    due=str(d.get("due") or ""),
                    done=bool(d.get("done")),
                    created=str(d.get("created") or ""),
                ))
            except (TypeError, ValueError):
                continue

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        dump_json(self.path, [asdict(t) for t in self.items])

    # ---------------------------------------------------------------- 增删改
    def add(self, text: str, project_id: int | None = None, project_name: str = "",
            due: str = "", part_no: str = "") -> ManualTodo:
        t = ManualTodo(id=uuid.uuid4().hex[:12], project_id=project_id,
                       project_name=project_name, text=text.strip(), due=due.strip(),
                       part_no=part_no.strip())
        self.items.append(t)
        self.save()
        return t

    def update(self, tid: str, **changes) -> ManualTodo | None:
        t = next((x for x in self.items if x.id == tid), None)
        if not t:
            return None
        for k, v in changes.items():
            if hasattr(t, k):
                setattr(t, k, v)
        self.save()
        return t

    def remove(self, tid: str) -> bool:
        """删除一条待办（先进回收站，再从清单删除并保存）。

        顺序保证：
        - 回收站写入失败 → 抛 OSError（中文原因），清单与内存中的条目保持不变；
        - 清单保存失败 → 撤回刚放进回收站的条目并抛异常，清单保持不变。
        条目不存在时返回 False。
        """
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
        t = next((x for x in self.items if x.id == tid), None)
        if t:
            t.done = not t.done
            self.save()
        return t

    # ---------------------------------------------------------------- 查询
    def open_items(self) -> list[ManualTodo]:
        return [t for t in self.items if not t.done]

