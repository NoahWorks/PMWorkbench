"""变更历史：记录"什么字段 从什么 改成什么"，只记真正变了的字段。

移植自 Web 版 engine/history.py，去掉对 paths.py 的耦合，存储路径由调用方传入。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .jsonstore import dump_json, load_json

MAX_ENTRIES = 3000

SHIP_FIELDS = ('status', 'plan_date', 'actual_date', 'customer', 'destination',
               'carrier', 'tracking', 'ship_type', 'doc_no', 'remark', 'items', 'dest_type')
PROJ_FIELDS = ('name', 'project_no', 'code', 'oem', 'plant', 'status', 'mold_po',
               'mold_isr', 'mold_cbd', 'mold_supplier', 'milestones', 'parts',
               'start_date', 'annual_qty', 'contact', 'keywords', 'notes')


def _brief(v, limit: int = 120) -> str:
    if v is None:
        return ''
    s = json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else str(v)
    return s if len(s) <= limit else s[:limit] + '…'


def _brief_items(v) -> str:
    rows = [f"{x.get('part_no', '')}×{x.get('qty', '')}{x.get('unit', '')}"
            for x in (v or []) if isinstance(x, dict)]
    return '；'.join(rows)


def _same(a, b) -> bool:
    if isinstance(a, (list, dict)) or isinstance(b, (list, dict)):
        return json.dumps(a, ensure_ascii=False, sort_keys=True, default=str) == \
               json.dumps(b, ensure_ascii=False, sort_keys=True, default=str)
    return str(a or '') == str(b or '')


def diff(before: dict, after: dict, fields) -> list[dict]:
    """比对两个 dict，返回真正变化的字段。"""
    out = []
    for f in fields:
        a, b = before.get(f), after.get(f)
        if f == 'items':
            ka = [(x.get('part_no'), x.get('qty'), x.get('unit')) for x in (a or []) if isinstance(x, dict)]
            kb = [(x.get('part_no'), x.get('qty'), x.get('unit')) for x in (b or []) if isinstance(x, dict)]
            if ka == kb:
                continue
            out.append({'field': f, 'from': _brief_items(a), 'to': _brief_items(b)})
            continue
        if _same(a, b):
            continue
        out.append({'field': f, 'from': _brief(a), 'to': _brief(b)})
    return out


FILENAME = 'history.json'             # 数据根目录下的文件名


def _valid(raw) -> bool:
    if isinstance(raw, list):
        return True
    return isinstance(raw, dict) and isinstance(raw.get('entries', []), list)


class History:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 内存副本：连续记录变更时不必每次都把整个 history.json 读一遍。
        # 用「修改时间 + 大小」判断文件是否被别的窗口改过，改过就重新读。
        self._cache: dict | None = None
        self._sig: tuple | None = None

    def _signature(self):
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def load(self) -> dict:
        sig = self._signature()
        if self._cache is not None and sig is not None and sig == self._sig:
            return self._cache
        raw, _err = load_json(self.path, None, label='变更历史（history.json）', check=_valid)
        if raw is None:
            data = {'schema_version': 1, 'entries': []}
        elif isinstance(raw, list):
            data = {'schema_version': 1, 'entries': raw}
        else:
            raw.setdefault('entries', [])
            data = raw
        self._cache, self._sig = data, sig
        return data

    def save(self, d: dict) -> None:
        d['schema_version'] = 1
        dump_json(self.path, d)
        self._cache, self._sig = d, self._signature()

    def log(self, kind: str, rid: str, action: str,
            changes: list[dict] | None = None, title: str = '') -> None:
        d = self.load()
        d['entries'].append({
            'ts': datetime.now().isoformat(timespec='seconds'),
            'kind': kind, 'rid': rid, 'action': action,
            'title': title, 'changes': changes or [],
        })
        if len(d['entries']) > MAX_ENTRIES:
            d['entries'] = d['entries'][-MAX_ENTRIES:]
        self.save(d)

    def recent(self, kind: str, rid: str, limit: int = 20) -> list[dict]:
        out = [e for e in self.load()['entries'] if e.get('kind') == kind and e.get('rid') == rid]
        return out[-limit:][::-1]
