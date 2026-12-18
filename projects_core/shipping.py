"""发货台账（移植自 Web 版 engine/ship_store.py，JSON 数据格式保持兼容）。

一条记录 = 一次发货（一票），可含多个零件明细行 items[]。
状态自动纠正：填了实际发货日 = 已发出；计划日已过未发 = 已延误。
"""

from __future__ import annotations

import os
import re
import threading
from contextlib import contextmanager
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

from .errtext import explain
from .history import SHIP_FIELDS, History, diff
from .jsonstore import dump_json, file_lock, load_json
from .notice import notify
from .trash import TRASH_DIR, entries as trash_entries, put, rollback

SCHEMA_VERSION = 1

STATUS = {
    'planned': ('计划中', 'grey'),
    'ready':   ('待发出', 'blue'),
    'shipped': ('已发出', 'green'),
    'delayed': ('已延误', 'red'),
}

SHIP_TYPES = ['样件 Prototype', 'OTS 样件', 'PPAP 样件', '量产件', '备件 Spare', '其他']
FILENAME = '发货台账.json'          # 数据根目录下的文件名

CARRIERS = ['DHL', 'FedEx', 'UPS', '顺丰', '德邦', '海运', '陆运', '客户自提', '其他']
DEST_TYPES = [('domestic', '国内'), ('overseas', '国外')]

#: 界面表单里没有、但台账里可能在用的字段。编辑时必须原样保留，否则一次保存就丢。
EXTRA_KEYS = ('ship_type',)

# 历史数据 / Excel 里出现过 export、进口、出口等写法，统一归一到两个标准值，
# 否则界面会直接显示英文内部值，编辑时下拉框也找不到对应项。
DEST_ALIAS = {
    "domestic": "domestic", "国内": "domestic", "进口": "domestic", "import": "domestic",
    "overseas": "overseas", "国外": "overseas", "出口": "overseas", "export": "overseas",
}


def norm_dest(value: str) -> str:
    """把任意写法的发货地归一成 domestic / overseas。"""
    return DEST_ALIAS.get((value or "").strip().lower(), "domestic")

HEAD_FIELDS = [
    ('project',     '项目',        'text',  True,  '如 星海 A1 连杆总成'),
    ('dest_type',   '发货地',      'select', True, '国内使用收货单，国外使用箱单发票'),
    ('customer',    '收货工厂',    'text',  True,  '如 示例一厂 / 示例二厂'),
    ('destination', '目的地',      'text',  False, '如 华东仓 / 海外仓'),
    ('carrier',     '承运方式',    'select', False, 'DHL / FedEx / 海运 …'),
    ('tracking',    '运单号',      'text',  False, ''),
    ('plan_date',   '计划发货日',  'date',  True,  ''),
    ('actual_date', '实际发货日',  'date',  False, ''),
    ('status',      '状态',        'select', True, ''),
    ('doc_no',      '发票/送货单号', 'text', False, ''),
    ('remark',      '备注',        'text',  False, ''),
    # 签收闭环（O8）：发出不算结束，客户签收才算；三项都可空，老数据不受影响
    ('recv_state',  '签收状态',    'select', False, '已签收 / 部分签收 / 异常'),
    ('recv_date',   '签收日期',    'date',  False, ''),
    ('recv_by',     '签收人',      'text',  False, ''),
]

ITEM_FIELDS = [
    ('part_no',       '零件号',      'text',   True,  '如 P-1001'),
    ('part_name',     '零件名称',    'text',   False, '中文名，如 连杆'),
    ('name_en',       '英文名称',    'text',   False, '收货单用，如 Linkrod'),
    ('qty',           '发货数量',    'number', True,  ''),
    ('unit',          '单位',        'text',   False, '件 / 套 / 箱'),
    ('box_qty',       '箱数',        'number', False, '收货单用'),
    ('project_name',  '项目名称',    'text',   False, '收货单用，留空则取项目'),
    ('order_type',    '订单类型',    'select', False, 'Free / C1 / Close / Open'),
    ('po_no',         '订单号 PO',   'text',   False, '收货单用'),
    ('sample_status', '样件状态',    'select', False, 'Pro / OTS / IS / T0 / T1'),
    ('prod_date',     '生产日期',    'date',   False, '收货单用'),
]

# 导出列序：单头 + 明细。台账里已有的明细字段全部导出（与 ITEM_FIELDS 一一对应），
# 缺一个字段就意味着导出的表没法和收货单 / 门户对账。
def _field(group, key):
    return next(f for f in group if f[0] == key)


FIELDS = [
    _field(HEAD_FIELDS, 'project'),       # 项目
    _field(ITEM_FIELDS, 'part_no'),       # 零件号
    _field(ITEM_FIELDS, 'part_name'),     # 零件名称
    _field(ITEM_FIELDS, 'name_en'),       # 英文名称
    _field(HEAD_FIELDS, 'dest_type'),     # 发货地
    _field(ITEM_FIELDS, 'qty'),           # 发货数量
    _field(ITEM_FIELDS, 'unit'),          # 单位
    _field(ITEM_FIELDS, 'box_qty'),       # 箱数
    _field(ITEM_FIELDS, 'project_name'),  # 项目名称
    _field(ITEM_FIELDS, 'order_type'),    # 订单类型
    _field(ITEM_FIELDS, 'po_no'),         # 订单号 PO
    _field(ITEM_FIELDS, 'sample_status'),  # 样件状态
    _field(ITEM_FIELDS, 'prod_date'),     # 生产日期
] + HEAD_FIELDS[2:]                       # 收货工厂 … 备注

HEAD_KEYS = [f[0] for f in HEAD_FIELDS]
ITEM_KEYS = [f[0] for f in ITEM_FIELDS]
FIELD_KEYS = [f[0] for f in FIELDS]
LABELS = {f[0]: f[1] for f in FIELDS}


# ---------------------------------------------------------------- 工具

def today() -> date:
    return date.today()


#: Excel 单元格不接受的控制字符（与 openpyxl 的判定一致：制表、换行、回车除外）
_ILLEGAL_TEXT = re.compile(r"[\000-\010]|[\013-\014]|[\016-\037]")


class ExportError(Exception):
    """导出失败。str(exc) 已经是可以直接展示给使用者的中文说明。"""


def write_reason(exc: BaseException) -> str:
    """把写入类异常压成一句中文原因，不带英文原文与堆栈。"""
    if isinstance(exc, OSError):
        code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
        table = {
            28: "磁盘空间不足", 112: "磁盘空间不足",
            13: "没有写入权限", 5: "没有写入权限",
            32: "文件正被其他程序占用",
            2: "找不到文件或文件夹", 3: "找不到路径",
            30: "路径过长", 36: "文件名过长",
        }
        if code in table:
            return table[code]
        if isinstance(exc, PermissionError):
            return "没有写入权限，文件可能正被其他程序打开"
        return "写入失败，请检查磁盘空间与目录权限后重试"
    return explain(exc)


def parse_date(s):
    """严格解析日期：必须写全「年-月-日」。

    缺年（12/01）、缺日（2026-12）一律判为非法，不猜——猜出来的日期会让
    计划发货日、倒计时、逾期判定全部跟着错。
    入参可以是字符串 / date / datetime / 数字 / None，先统一转文本再解析
    （与旧行为一致：datetime 带秒的字符串仍判非法，数字 20261201 可解析）。
    """
    if not s:
        return None
    return _parse_date_text(str(s).strip().replace('/', '-').replace('.', '-'))


@lru_cache(maxsize=8192)
def _parse_date_text(s: str):
    """parse_date 的文本核心：规范格式手工解析，其余回退 strptime。

    台账里日期高度重复（计划日就那么几十个），缓存后列表刷新不再反复
    strptime；快速路径只认与 strptime 等价的规范形状（YYYY-MM-DD、
    YYYY-MM-DD HH:MM、YYYYMMDD，均为 ASCII 数字），校验不过或形状
    不规范（个位月/日、双空格、7 位紧凑式等）一律走原来的 strptime
    循环，保证接受/拒绝的语义与旧版逐字一致。
    """
    n = len(s)
    if s.isascii():
        try:
            if n == 10 and s[4] == '-' and s[7] == '-' \
                    and (s[:4] + s[5:7] + s[8:]).isdigit():
                return date(int(s[:4]), int(s[5:7]), int(s[8:]))
            if n == 16 and s[4] == '-' and s[7] == '-' and s[10] == ' ' \
                    and s[13] == ':' and (s[:4] + s[5:7] + s[8:10]).isdigit() \
                    and (s[11:13] + s[14:]).isdigit() \
                    and int(s[11:13]) < 24 and int(s[14:]) < 60:
                return date(int(s[:4]), int(s[5:7]), int(s[8:10]))
            if n == 8 and s.isdigit():
                return date(int(s[:4]), int(s[4:6]), int(s[6:]))
        except ValueError:
            pass                        # 如 2026-02-30：交给下面 strptime 判非法
    for fmt in ('%Y-%m-%d', '%Y-%m-%d %H:%M', '%Y%m%d'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def date_problem(text) -> str:
    """返回日期填写问题的中文说明；没有问题返回空串。"""
    raw = str(text or "").strip()
    if not raw:
        return "未填写日期"
    if parse_date(raw) is None:
        return f"「{raw}」不是有效日期，需写全年、月、日（如 2026-12-01）"
    return ""


def _auto_status(st: str, plan, actual, _today: date) -> str:
    """auto_status 的已解析版：list() 里日期只解析一次，状态/倒计时/排序共用。"""
    if actual:
        return 'shipped'
    if plan and plan < _today and st in ('', 'planned', 'ready'):
        return 'delayed'
    return st or 'planned'


def auto_status(item: dict, _today: date | None = None) -> str:
    """按日期自动纠正状态，避免台账长期不动就失真。"""
    return _auto_status((item.get('status') or '').strip(),
                        parse_date(item.get('plan_date')),
                        parse_date(item.get('actual_date')),
                        _today or today())


def _days_left(plan, actual, _today: date):
    if not plan or actual:
        return None
    return (plan - _today).days


def days_left(item: dict, _today: date | None = None):
    """距离计划发货日的天数；已发出的返回 None。"""
    return _days_left(parse_date(item.get('plan_date')),
                      parse_date(item.get('actual_date')),
                      _today or today())


def _num_or_blank(v):
    if v in (None, ''):
        return ''
    try:
        f = float(v)
        return int(f) if f == int(f) else f
    except (TypeError, ValueError):
        return ''


def normalize_items(it: dict) -> list[dict]:
    """把一条发货记录的零件明细归一成 items 数组（兼容旧版扁平字段）。"""
    raw = it.get('items')
    out = []
    if isinstance(raw, list) and raw:
        for r in raw:
            if not isinstance(r, dict):
                continue
            pn = str(r.get('part_no') or '').strip()
            nm = str(r.get('part_name') or '').strip()
            qty = r.get('qty', '')
            if isinstance(qty, str):
                qty = qty.strip()
            try:
                qty = float(qty) if str(qty) not in ('', 'None') else ''
            except (TypeError, ValueError):
                qty = ''
            unit = str(r.get('unit') or '').strip()
            if pn or nm or qty != '':
                # 未知键原样保留：保存一次不能把外部系统/新版字段静默丢掉
                row = {k: v for k, v in r.items()
                       if k not in ITEM_KEYS and not str(k).startswith('_')}
                row.update({'part_no': pn, 'part_name': nm, 'qty': qty, 'unit': unit})
                for k in ('name_en', 'project_name', 'order_type', 'po_no',
                          'sample_status', 'prod_date'):
                    row[k] = str(r.get(k) or '').strip()
                row['box_qty'] = _num_or_blank(r.get('box_qty'))
                out.append(row)
    if not out:
        pn = str(it.get('part_no') or '').strip()
        nm = str(it.get('part_name') or '').strip()
        if pn or nm:
            out.append({'part_no': pn, 'part_name': nm,
                        'qty': _num_or_blank(it.get('qty')),
                        'unit': str(it.get('unit') or '').strip()})
    return out


def total_qty(items: list[dict]):
    """明细数量合计；单位不一致时返回 None（避免误导）。"""
    units = {i.get('unit') or '' for i in items}
    if len(units) > 1:
        return None
    return sum(i['qty'] for i in items if isinstance(i.get('qty'), (int, float)))


def _format_total(total) -> str:
    return '多单位' if total is None else f'{total:g}'


def format_total_qty(items: list[dict]) -> str:
    """列表与详情共用的数量文本；多单位不做无意义的跨单位相加。"""
    return _format_total(total_qty(items))


# ---------------------------------------------------------------- 存储

class ShipStore:
    #: 同一个台账文件在同一进程内可能被多个 ShipStore 实例操作（主窗口、发货对话框、
    #: 定时任务、导出），读-改-写必须串行，否则后保存的一方会用旧数据覆盖前一方。
    #: 用 RLock：保存、删除时内部的 save/load 可以重入。
    _LOCKS: dict[str, threading.RLock] = {}
    _LOCKS_GUARD = threading.Lock()

    def __init__(self, path: Path, history: History | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.history = history

    def _process_lock(self) -> threading.RLock:
        key = str(self.path.resolve())
        with ShipStore._LOCKS_GUARD:
            lock = ShipStore._LOCKS.get(key)
            if lock is None:
                lock = ShipStore._LOCKS[key] = threading.RLock()
            return lock

    @contextmanager
    def _guard(self):
        """台账读-改-写临界区：进程内 RLock + 跨进程 file_lock 同时持有。

        两个软件实例打开同一数据目录时，只靠进程内锁防不住另一进程的
        读-改-写互相覆盖；file_lock 可重入、超时降级（见 jsonstore），
        嵌套的 save()/dump_json 再取同一把锁不会自锁。调用方均为
        ``with self._guard():``，接口不变。
        """
        with self._process_lock(), file_lock(self.path):
            yield

    def _log(self, *a, **kw):
        if self.history:
            try:
                self.history.log(*a, **kw)
            except Exception as exc:       # noqa: BLE001  台账已落库，不能向上误报保存失败
                action = a[2] if len(a) > 2 else kw.get('action', '')
                label = {'create': '新建', 'update': '编辑', 'delete': '删除'}.get(action, '操作')
                notify(f'发货台账已保存，历史未写入（{label}）：{write_reason(exc)}')

    def load(self) -> dict:
        raw, _err = load_json(
            self.path, None, label='发货台账（发货台账.json）',
            check=lambda v: isinstance(v, list)
            or (isinstance(v, dict) and isinstance(v.get('items', []), list)))
        if raw is None:
            raw = []
        if isinstance(raw, list):
            raw = {'items': raw, 'updated': ''}
        raw.setdefault('items', [])
        raw.setdefault('updated', '')
        # 已用过的单号单独记一份：删除（甚至回收站清空）后也不会被重新分配
        if not isinstance(raw.get('used_ids'), list):
            raw['used_ids'] = []
        return raw

    def save(self, data: dict) -> dict:
        # 单独调用 save 时组装+落盘也在跨进程锁内（dump_json 内部还会再取，
        # 可重入没问题）；已在 _guard 里时同样只是深度 +1。
        with file_lock(self.path):
            data['schema_version'] = SCHEMA_VERSION
            data['updated'] = datetime.now().strftime('%Y-%m-%d %H:%M')
            dump_json(self.path, data)
        return data

    # ---------------- 业务 ----------------

    def list(self) -> dict:
        """台账列表 + 汇总（待发 / 延误 / 已发出 / 总数），按计划发货日排序。"""
        data = self.load()
        _today = today()                # 整表共用同一个「今天」，也免得逐条取
        decorated = []
        for it in data.get('items', []):
            row = dict(it)
            items = normalize_items(row)
            row['items'] = items
            row['part_count'] = len(items)
            total = total_qty(items)    # 合计只算一次，文本直接由它格式化
            row['qty_total'] = total
            row['qty_total_text'] = _format_total(total)
            if items:
                row['part_no'] = items[0]['part_no']
                row['part_name'] = items[0]['part_name']
                row['qty'] = items[0]['qty']
                row['unit'] = items[0]['unit']
            # 计划/实际日各解析一次，状态纠正、倒计时、排序键共用同一结果
            plan = parse_date(row.get('plan_date'))
            actual = parse_date(row.get('actual_date'))
            stored = (it.get('status') or '').strip()   # 库里原样的状态（未经自动纠正）
            row['status'] = _auto_status(stored, plan, actual, _today)
            row['status_stored'] = stored
            row['days_left'] = _days_left(plan, actual, _today)
            row['status_label'], row['status_color'] = STATUS.get(
                row['status'], ('未知', 'grey'))
            if row['status'] == 'shipped':
                d = actual or plan
                sort_key = (1, -(d.toordinal() if d else 0))
            else:
                sort_key = (0, plan.toordinal() if plan else 99999999)
            decorated.append((sort_key, row))
        decorated.sort(key=lambda x: x[0])      # 稳定排序，同键保持台账原序
        out = [row for _key, row in decorated]
        return {'items': out, 'updated': data.get('updated', ''), 'summary': self.summary(out)}

    def summary(self, items: list[dict] | None = None) -> dict:
        if items is None:
            items = self.list()['items']
        s = {'total': len(items), 'planned': 0, 'ready': 0, 'shipped': 0,
             'delayed': 0, 'pending': 0, 'done': 0, 'parts': 0}
        for it in items:
            # list() 已算好的 part_count 直接用，不再把明细重新归一化一遍；
            # 外部传入的原始记录没有（或与 items 长度对不上）才现算。
            part_count = it.get('part_count')
            raw_items = it.get('items')
            if isinstance(part_count, int) and not isinstance(part_count, bool) \
                    and isinstance(raw_items, list) and part_count == len(raw_items):
                s['parts'] += part_count
            else:
                s['parts'] += len(normalize_items(it))
            st = it.get('status', 'planned')
            if st in s:
                s[st] += 1
            if st in ('planned', 'ready', 'delayed'):
                s['pending'] += 1
            if st == 'shipped':
                s['done'] += 1
                if not str(it.get('recv_date') or '').strip() and \
                        str(it.get('recv_state') or '').strip() not in ('已签收',):
                    s['await_recv'] = s.get('await_recv', 0) + 1
        s.setdefault('await_recv', 0)
        return s

    def get(self, sid: str) -> dict | None:
        return next((o for o in self.list()['items'] if o.get('id') == sid), None)

    def _used_ids(self, data: dict) -> set[str]:
        """已经用过的单号：当前台账 + 历史登记 + 回收站里待恢复的记录。"""
        used = {str(o.get('id', '')) for o in data.get('items', []) if o.get('id')}
        used |= {str(x) for x in (data.get('used_ids') or []) if x}
        used |= _trash_ship_ids(self.path.parent)
        return used


    def upsert(self, item: dict) -> dict:
        """新增或更新一条；带 id 则更新，否则新增。"""
        with self._guard():                  # 读-改-写整体串行，避免并发保存互相覆盖
            return self._upsert_locked(item)

    def _upsert_locked(self, item: dict) -> dict:
        data = self.load()
        items = data['items']
        clean = {k: (item.get(k, '').strip() if isinstance(item.get(k, ''), str) else item.get(k, ''))
                 for k in HEAD_KEYS}
        det = normalize_items(item)
        if not det:
            raise ValueError('至少填写一个零件（零件号或零件名称）')
        clean['items'] = det
        clean['part_no'], clean['part_name'] = det[0]['part_no'], det[0]['part_name']
        clean['qty'], clean['unit'] = det[0]['qty'], det[0]['unit']
        clean['dest_type'] = norm_dest(clean.get('dest_type'))
        clean['docs'] = list(item.get('docs') or [])
        # 未知键原样保留（新字段/外部字段），但 list() 的派生键不能写回台账
        _known = set(HEAD_KEYS) | set(EXTRA_KEYS) | {
            'id', 'items', 'docs', 'created', 'modified',
            'part_no', 'part_name', 'qty', 'unit',
            'part_count', 'qty_total', 'qty_total_text', 'status_label',
            'status_color', 'status_stored', 'days_left'}
        for k, v in item.items():
            if k not in _known and not str(k).startswith('_'):
                clean[k] = v
        for key in EXTRA_KEYS:
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                clean[key] = value.strip()

        sid = (item.get('id') or '').strip()
        title = f"{clean.get('project', '')} · {clean.get('customer', '')}"
        if sid:
            for i, old in enumerate(items):
                if old.get('id') == sid:
                    if 'docs' not in item:
                        clean['docs'] = old.get('docs', [])
                    for key in EXTRA_KEYS:          # 表单里没有的字段：本次没给就沿用原值
                        if key not in clean and old.get(key):
                            clean[key] = old[key]
                    for k, v in old.items():        # 旧记录的未知键同样保留
                        if k not in _known and k not in clean \
                                and not str(k).startswith('_'):
                            clean[k] = v
                    clean['id'] = sid
                    clean['created'] = old.get('created', datetime.now().isoformat(timespec='seconds'))
                    clean['modified'] = datetime.now().isoformat(timespec='seconds')
                    # 状态：编辑不改变原有状态，只有调用方显式给了状态才按新的来；
                    # 填了实际发货日一律「已发出」（auto_status 的规则仍然生效）。
                    clean['status'] = self._decide_status(clean, old)
                    items[i] = clean
                    self.save(data)
                    ch = diff(old, clean, SHIP_FIELDS)
                    self._log('ship', sid, 'update', ch, title=title)
                    return clean
        clean['status'] = self._decide_status(clean, None)
        stamp = today().strftime('%Y%m%d')
        used = self._used_ids(data)
        n = 1
        while f'SHP-{stamp}-{n:02d}' in used:
            n += 1
        clean['id'] = f'SHP-{stamp}-{n:02d}'
        clean['created'] = clean['modified'] = datetime.now().isoformat(timespec='seconds')
        items.append(clean)
        data.setdefault('used_ids', []).append(clean['id'])
        self.save(data)
        self._log('ship', clean['id'], 'create', [], title=title)
        return clean

    @staticmethod
    def _decide_status(clean: dict, old: dict | None) -> str:
        """决定落库的状态。

        - 填了实际发货日：一律「已发出」；
        - 调用方显式给了合法状态：以调用方为准（界面上的「已备货」勾选就是显式修改）；
        - 否则沿用原记录的状态，不因为「编辑过一次」就把「待发出」降成「计划中」；
        - 全新记录且没给状态：按日期自动推断。
        """
        if parse_date(clean.get('actual_date')):
            return 'shipped'
        raw = (clean.get('status') or '').strip()
        if raw not in STATUS:
            raw = ''
        if raw == 'shipped':
            raw = ''                     # 实际发货日被清掉了，不能继续挂「已发出」
        if raw:
            return raw
        if old is not None:
            keep = (old.get('status') or '').strip()
            if keep in STATUS and keep != 'shipped':
                return keep
        return auto_status(clean)

    def delete(self, sid: str) -> bool:
        """删除一条发货记录（先进回收站，再从台账删除并保存）。

        顺序保证：
        - 回收站写入失败 → 抛 OSError（中文原因），台账保持不变；
        - 台账保存失败 → 撤回刚放进回收站的条目并抛异常，台账保持不变；
          不会出现「台账里没了、回收站里也没有」。
        记录不存在时返回 False。
        """
        with self._guard():
            return self._delete_locked(sid)

    def _delete_locked(self, sid: str) -> bool:
        data = self.load()
        gone = next((o for o in data['items'] if o.get('id') == sid), None)
        if gone is None:
            return False
        title = f"{gone.get('project', '')} · {gone.get('customer', '')}"
        # 删除的记录先进回收站，可以从「设置 → 回收站」恢复
        meta = put(self.path.parent, 'ship', title, gone)
        try:
            data['items'] = [o for o in data['items'] if o.get('id') != sid]
            self.save(data)
        except Exception:
            rollback(self.path.parent, meta)
            raise
        self._log('ship', sid, 'delete', [], title=title)
        return True

    # ---------------- Excel 导出 ----------------

    @staticmethod
    def _guard_text(items: list[dict]) -> None:
        """导出前检查控制字符：Excel 单元格不接受，写到一半才报错就太晚了。"""
        for it in items:
            sid = it.get('id') or '（未生成单号）'
            for fk in HEAD_KEYS:
                v = it.get(fk)
                if isinstance(v, str) and _ILLEGAL_TEXT.search(v):
                    raise ExportError(
                        f"单号 {sid} 的「{LABELS.get(fk, fk)}」含有控制字符，Excel 无法保存；"
                        "请修改该内容后重新导出")
            for d in normalize_items(it):
                for fk in ITEM_KEYS:
                    v = d.get(fk)
                    if isinstance(v, str) and _ILLEGAL_TEXT.search(v):
                        raise ExportError(
                            f"单号 {sid} 的明细「{LABELS.get(fk, fk)}」含有控制字符，Excel 无法保存；"
                            "请修改该内容后重新导出")

    def export_xlsx(self, out_path, scope: str = 'all', match=None, scope_label: str = '') -> Path:
        """导出 Excel。scope: all / pending（待发货）/ done（已完成）。

        match: 可选的筛选函数（与界面表格用同一个），传入后只导出当前筛选出的记录。

        失败一律抛 ExportError（中文说明）或 OSError；先写临时文件再替换，
        不会在目标位置留下半截文件。
        """
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        # 台账只读一次：导出一张大表时再读一遍等于把 JSON 解析两遍
        items = self.list()['items']
        total = len(items)
        if match is not None:
            items = [i for i in items if match(i)]
        if scope == 'pending':
            items = [i for i in items if i['status'] in ('planned', 'ready', 'delayed')]
        elif scope == 'done':
            items = [i for i in items if i['status'] == 'shipped']

        self._guard_text(items)          # 写之前先查控制字符，避免写了一半才失败

        wb = Workbook()
        ws = wb.active
        ws.title = '发货台账'
        ncol = len(FIELDS) + 2

        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncol)
        c = ws.cell(row=1, column=1, value='样品发货台账')
        c.font = Font(size=15, bold=True, color='FFFFFF')
        c.fill = PatternFill('solid', fgColor='1F3864')
        c.alignment = Alignment(horizontal='center', vertical='center')
        ws.row_dimensions[1].height = 30

        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=ncol)
        c2 = ws.cell(row=2, column=1,
                     value=f'导出时间 {datetime.now().strftime("%Y-%m-%d %H:%M")}　|　共 {len(items)} 条'
                            + (f'（按当前筛选导出，全部 {total} 条）' if match is not None and len(items) != total else ''))
        c2.font = Font(size=9, color='595959')
        c2.alignment = Alignment(horizontal='center')

        headers = ['序号'] + [f[1] for f in FIELDS] + ['距计划日']
        hrow = 4
        thin = Side(style='thin', color='BFBFBF')
        border = Border(left=thin, right=thin, top=thin, bottom=thin)
        for j, h in enumerate(headers, start=1):
            cell = ws.cell(row=hrow, column=j, value=h)
            cell.font = Font(bold=True, size=10, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='2F5597')
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            cell.border = border
        ws.row_dimensions[hrow].height = 26

        color_map = {
            'planned': ('D9D9D9', '404040'),
            'ready':   ('DDEBF7', '1F4E79'),
            'shipped': ('E2EFDA', '375623'),
            'delayed': ('FFC7CE', '9C0006'),
        }
        col_of = {k: i + 2 for i, (k, *_x) in enumerate(FIELDS)}
        status_col = col_of['status']
        r = hrow + 1

        for i, it in enumerate(items, start=1):
            det = normalize_items(it) or [{'part_no': '', 'part_name': '', 'qty': '', 'unit': ''}]
            nrow, r0 = len(det), r
            for m, d in enumerate(det):
                rr = r0 + m
                for k, (fk, *_rest) in enumerate(FIELDS, start=2):
                    if fk in ITEM_KEYS:
                        v = d.get(fk, '')
                    elif fk == 'status':
                        v = STATUS.get(it.get('status'), ('', ''))[0]
                    elif fk == 'dest_type':
                        v = dict(DEST_TYPES).get(norm_dest(it.get(fk)), '')
                    else:
                        v = it.get(fk, '')
                    cell = ws.cell(row=rr, column=k, value=v)
                    # 公式注入：openpyxl 会把以 = + - @ 开头的字符串推断成公式，
                    # 门户/导入来的项目名、备注一旦带 =cmd，导出表在别人机器上就会执行。
                    # 强制按文本单元格写，Excel 只当普通字符串显示。
                    if isinstance(v, str) and v.lstrip(' \t\r\n')[:1] in ('=', '+', '-', '@', '|', '%'):
                        cell.data_type = 's'
                        cell.quotePrefix = True
                    cell.border = border
                    cell.alignment = Alignment(vertical='center', wrap_text=(fk == 'remark'))
                    if fk in ('qty', 'box_qty') and isinstance(v, (int, float)):
                        cell.number_format = '#,##0.##'
                    if fk in ('plan_date', 'actual_date', 'prod_date') and v:
                        cell.number_format = 'yyyy-mm-dd'

                dl = it.get('days_left')
                if dl is None:
                    dtxt, dcolor = ('已发出' if it.get('status') == 'shipped' else ''), '808080'
                elif dl < 0:
                    dtxt, dcolor = f'逾期 {abs(dl)} 天', 'C00000'
                elif dl == 0:
                    dtxt, dcolor = '今天', 'BF8F00'
                else:
                    dtxt, dcolor = f'{dl} 天', '375623'
                dc = ws.cell(row=rr, column=ncol, value=dtxt)
                dc.font = Font(size=9, bold=(dl is not None and dl < 0), color=dcolor)
                dc.alignment = Alignment(horizontal='center')
                dc.border = border

            # 序号：多零件显示 1 / 1.2 / 1.3
            ws.cell(row=r0, column=1, value=i).alignment = Alignment(horizontal='center', vertical='center')
            if nrow > 1:
                for m in range(1, nrow):
                    ws.cell(row=r0 + m, column=1, value=f'{i}.{m + 1}').alignment = Alignment(horizontal='center', vertical='center')

            bg, fg = color_map.get(it.get('status'), ('FFFFFF', '000000'))
            sc = ws.cell(row=r0, column=status_col)
            sc.fill = PatternFill('solid', fgColor=bg)
            sc.font = Font(size=10, bold=True, color=fg)
            sc.alignment = Alignment(horizontal='center', vertical='center')

            if nrow > 1:  # 单头字段纵向合并（零件列不合并）
                for fk in HEAD_KEYS:
                    if fk == 'status':
                        continue
                    cc = col_of[fk]
                    try:
                        ws.merge_cells(start_row=r0, start_column=cc, end_row=r0 + nrow - 1, end_column=cc)
                        ws.cell(row=r0, column=cc).alignment = Alignment(
                            vertical='center', horizontal='left', wrap_text=(fk == 'remark'))
                    except Exception:
                        pass
                try:
                    ws.merge_cells(start_row=r0, start_column=ncol, end_row=r0 + nrow - 1, end_column=ncol)
                except Exception:
                    pass
            r = r0 + nrow

        widths = {'序号': 6, '项目': 20, '零件号': 13, '零件名称': 18, '英文名称': 16, '数量': 8,
                  '单位': 7, '箱数': 7, '项目名称': 16, '订单类型': 10, '订单号 PO': 14,
                  '样件状态': 10, '生产日期': 12,
                  '发货地': 8, '收货工厂': 18, '目的地': 16, '承运方式': 12, '运单号': 18,
                  '计划发货日': 12, '实际发货日': 12, '状态': 10, '发票/送货单号': 16,
                  '备注': 24, '距计划日': 12}
        for j, h in enumerate(headers, start=1):
            ws.column_dimensions[get_column_letter(j)].width = widths.get(h, 14)
        ws.freeze_panes = ws.cell(row=hrow + 1, column=1)
        # 一票有多个零件时占多行，筛选范围要写到实际最后一行，否则最后几行不在筛选内
        ws.auto_filter.ref = f'A{hrow}:{get_column_letter(len(headers))}{r - 1}'

        ws2 = wb.create_sheet('统计')
        ws2.column_dimensions['A'].width = 18
        ws2.column_dimensions['B'].width = 12
        s = self.summary(items)
        rows = [
            ('统计口径', scope_label or {'all': '全部记录', 'pending': '待发货', 'done': '已完成'}[scope]),
            ('总批次', s['total']), ('零件行数', s['parts']),
            ('待发货合计', s['pending']), ('　计划中', s['planned']),
            ('　待发出', s['ready']), ('　已延误', s['delayed']),
            ('已完成合计', s['done']), ('　已发出', s['shipped']),
        ]
        ws2.merge_cells('A1:B1')
        t = ws2.cell(row=1, column=1, value='发货统计')
        t.font = Font(size=13, bold=True, color='FFFFFF')
        t.fill = PatternFill('solid', fgColor='1F3864')
        t.alignment = Alignment(horizontal='center')
        for i, (k, v) in enumerate(rows, start=3):
            a = ws2.cell(row=i, column=1, value=k)
            a.font = Font(size=10, bold=k in ('总批次', '零件行数', '待发货合计', '已完成合计'))
            b = ws2.cell(row=i, column=2, value=v)
            if isinstance(v, str) and v.lstrip(' \t\r\n')[:1] in ('=', '+', '-', '@', '|', '%'):
                b.data_type = 's'
                b.quotePrefix = True
            b.font = Font(size=10, bold=True,
                          color='C00000' if (k == '　已延误' and isinstance(v, int) and v > 0) else '000000')
            b.alignment = Alignment(horizontal='center')
            for cc in (a, b):
                cc.border = border

        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # 先写临时文件再替换：写到一半失败（磁盘满、权限、文件被占用）时，
        # 目标位置不会留下半截文件，界面上也不会出现「导出成功」。
        tmp = out_path.with_name(f".{out_path.name}.tmp")
        try:
            wb.save(tmp)
            os.replace(tmp, out_path)
        except Exception as exc:                       # noqa: BLE001
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise ExportError(f"导出文件写入失败：{write_reason(exc)}") from exc
        return out_path


_TRASH_IDS_CACHE: dict[str, tuple[float, set[str]]] = {}


def _trash_ship_ids(root) -> set[str]:
    """回收站里待恢复的发货单号；按回收站目录 mtime 缓存。

    每次新增单号都重读全部 meta.json 会随回收站增长越来越慢，而回收站内容
    只在删除/恢复/清空时变化，用目录 mtime 判缓存失效足够准。
    """
    base = Path(root) / TRASH_DIR
    key = str(base.resolve()) if base.exists() else str(base)
    try:
        stamp = base.stat().st_mtime if base.is_dir() else 0.0
    except OSError:
        stamp = 0.0
    hit = _TRASH_IDS_CACHE.get(key)
    if hit is not None and hit[0] == stamp:
        return set(hit[1])
    ids: set[str] = set()
    if base.is_dir():
        try:
            for meta in trash_entries(root):
                if meta.get('kind') != 'ship':
                    continue
                payload = meta.get('data')
                if isinstance(payload, dict) and payload.get('id'):
                    ids.add(str(payload['id']))
        except OSError:
            pass                      # 回收站读不出来不影响新建，只是少一层保护
    _TRASH_IDS_CACHE[key] = (stamp, set(ids))
    return ids
