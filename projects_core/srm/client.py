"""Valeo SRM 供应商门户数据抓取客户端。

只读：仅调用列表/详情页 GET 与分页 POST，不提交任何修改类表单。
"""
from __future__ import annotations

import math
import re
import sys
import time
import threading
import html as H
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import quote, urljoin, urlparse, urlunsplit


def _load_requests():
    """首次真正发请求时才加载 requests（较重），保持解析 / 存储等轻量入口可独立使用。

    加载后注入模块全局，后续 `requests.Session` 等写法不变；
    类型标注因 `from __future__ import annotations` 不在运行时求值。
    """
    global requests
    if "requests" not in globals():
        import requests
    return requests

BASE = "https://suppliers.valeo.com"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0 Safari/537.36"

DASH_URL = f"{BASE}/suppliers/displayInitiatedDashBoardProcesses.administrate?action=open&dashBoard=1"
DETAIL_URL = f"{BASE}/suppliers/displayInitiatedProcess.administrate?processId={{pid}}"
STAGE_URL = f"{BASE}/suppliers/displayInitiatedStage.do?stageId={{sid}}"
# 单个事项（deliverable）页：上传、提交、看附件都在这里
DELIVERABLE_URL = f"{BASE}/suppliers/displayInitiatedDeliverable.administrate?&itemId={{iid}}"

STAGE_KEYS = ["SoCo", "SVRF", "DESV", "PROV", "SISV", "PQAG", "SL"]
TARGET_STAGES = ["DESV", "PROV", "SISV"]  # 需要抓事项明细的子页

# 列表页分页提交的固定字段（门户的 paginate() 会提交这些）
PAGE_FIELDS = {
    "column": "fpdr", "ascending": "true", "columnOld": "fpdr", "processId": "",
    "navigationField": "paginate", "schedule": "false", "scheduleTimeOffset": "0",
    "projectId": "0", "scheduleDescription": "", "scheduleLocalTimeString": "",
    "scheduleUntilDateString": "", "fkAdditionalUser": "", "comment": "",
}

STAGE_TITLES = {
    "SoCo Completed (SoCo)": "SoCo",
    "Signed S VRF Uploaded (SVRF)": "SVRF",
    "Component Design Validated (DESV)": "DESV",
    "Supplier Process Validated (PROV)": "PROV",
    "Supplier IS Validated (SISV)": "SISV",
    "PQA Status granted (PQAG)": "PQAG",
    "Serial Life": "SL",
}

STATUS_IMG = {
    "stage completed late": "completed_late",
    "stage completed": "completed",
    "stage late": "late",
    "stage in progress": "in_progress",
    "stage not applicable": "not_applicable",
    "stage pending": "pending",
}

IMAGE_CODE_STATUS = {
    "stageStatusCompletedLate": "completed_late",
    "stageStatusCompleted": "completed",
    "stageStatusLate": "late",
    "stageStatusWaitingLate": "late",
    "stageStatusInProgress": "in_progress",
    "stageWaitingInProgress": "in_progress",
    "stageStatusNotApplicable": "not_applicable",
    "stageStatusPending": "pending",
    "none": "",
}


#: 增量同步指纹包含的总表字段。part_desc / orgaloc / supplier 同样来自总表，
#: 漏掉它们会让「只有这几列变了」的零件被误判无变化、永远不更新。
SIGNATURE_FIELDS = (
    "project", "type", "part_no", "part_desc", "rev_level", "orgaloc", "supplier",
    "vrf", "tooling_launch", "supplier_fpdr", "is_validation",
    "soco", "svrf", "desv", "prov", "sisv", "pqag", "sl",
)


def _sig_text(value) -> str:
    """指纹字段归一：None 与空串、整数与数字串、首尾空格都视为同一值。

    总表抓来的值是已 strip 的字符串，库里老数据 / 回收站恢复的数据可能带
    None、整数或空格；不归一会让同一零件两边指纹永远对不上、每次全量重抓。
    """
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def process_signature(values, stage_ids) -> tuple:
    """由「字段名→值」与阶段 ID 表算指纹，抓取端与存储端共用，保证算法一致。

    阶段 ID 固定按 STAGE_KEYS 全量输出（缺失填空串）：以前抓取端只输出
    页面上出现的阶段、存储端输出全部七个阶段，只要有一个阶段没链接，
    两边指纹就永远不一致，增量跳过完全失效。
    """
    values = values or {}
    ids = {}
    if isinstance(stage_ids, dict):
        for key, val in stage_ids.items():
            ids[str(key).strip().upper()] = _sig_text(val)
    return tuple(_sig_text(values.get(name)) for name in SIGNATURE_FIELDS) + (
        tuple((key, ids.get(key.upper(), "")) for key in STAGE_KEYS),)


def _txt(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = H.unescape(s).replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


@dataclass
class ProcessRow:
    process_id: str = ""
    project: str = ""
    type: str = ""
    part_no: str = ""
    part_desc: str = ""
    rev_level: str = ""
    orgaloc: str = ""
    supplier: str = ""
    vrf: str = ""
    tooling_launch: str = ""
    supplier_fpdr: str = ""
    is_validation: str = ""
    soco: str = ""
    svrf: str = ""
    desv: str = ""
    prov: str = ""
    sisv: str = ""
    pqag: str = ""
    sl: str = ""
    stage_ids: dict = field(default_factory=dict)


@dataclass
class ProcessDetail:
    pqa_process_no: str = ""
    part_name: str = ""
    has_electronics: str = ""
    segment_code: str = ""
    complexity: str = ""
    stage_dates: dict = field(default_factory=dict)   # {SoCo: "2024/12/10", ...}
    stage_status: dict = field(default_factory=dict)  # {SoCo: "completed_late", ...}


@dataclass
class StageItem:
    item_id: str = ""
    seq: str = ""
    name: str = ""
    performed_at: str = ""
    status: str = ""
    action_date: str = ""
    deadline: str = ""
    url: str = ""          # 该事项的门户页面地址（抓不到时留空，界面按 itemId 兜底）


def _why(e: Exception) -> str:
    """把异常压成一句人能看懂的中文原因，用于界面提示（不出现英文原文与堆栈）。"""
    if type(e).__name__ in ("LoginExpired", "PortalParseError", "SyncCancelled", "PortalSyncError"):
        return str(e) or "门户同步未完成"
    # requests 异常必然意味着 requests 已加载；没加载时不为判型去加载它
    _rq = sys.modules.get("requests")
    if _rq is not None:
        if isinstance(e, _rq.Timeout):
            return "请求超时"
        if isinstance(e, _rq.HTTPError):
            code = getattr(getattr(e, "response", None), "status_code", "")
            if code == 429:
                return "请求过于频繁（429）"
            if code in (500, 502, 503, 504):
                return f"门户服务异常（{code}）"
            return f"门户返回了异常状态（{code}）" if code else "门户返回了异常状态"
        if isinstance(e, _rq.ConnectionError):
            return "网络连接中断"
        if isinstance(e, _rq.RequestException):
            return "门户请求未能完成"
    if isinstance(e, PortalParseError):
        return str(e) or "门户页面解析失败"
    if isinstance(e, OSError):
        return "网络连接失败或超时，请检查网络后重试"
    return f"门户返回了无法识别的内容（{type(e).__name__}）"


#: 界面层统一用它把抓取异常压成中文（与 errtext.explain 配合使用）
reason_text = _why


class LoginExpired(RuntimeError):
    """门户把请求重定向到登录页 —— 会话已失效，需要重新登录。"""


class PortalParseError(RuntimeError):
    """门户返回的页面结构与预期不符（不是「没有数据」，而是没看懂）。

    出现这个异常时必须当作抓取失败处理：不能把解析不出来当成「该阶段没有事项」，
    否则保存时会把已有的明细清空。
    """


class PortalAccessError(PortalParseError):
    """门户明确提示当前账号无权打开该 PQA 流程。"""


class SyncCancelled(RuntimeError):
    """用户点了「取消同步」。本次同步不写库，也不触发任何清理。"""


class PortalSyncError(RuntimeError):
    """同步过程中的网络 / 登录类失败。信息是面向用户的中文说明。"""


class StageItems(list):
    """某个阶段的事项清单。

    confirmed=False 表示「页面结构正常，但这次没能确认这个阶段到底有没有事项」
    （例如门户对空阶段根本不输出事项列表标记）。保存时这种阶段一律不动原有事项：
    既不新增也不清空 —— 宁可留着旧数据，也不能把「没看懂」当成「没有事项」。
    """

    def __init__(self, iterable=(), confirmed: bool = True):
        super().__init__(iterable)
        self.confirmed = bool(confirmed)


@dataclass
class FetchResult:
    """一次全量抓取的结果。界面层只读这几个字段，不再自己猜。"""

    rows: list = field(default_factory=list)              # 总表行
    details: dict = field(default_factory=dict)           # 流程号 → 详情
    items: dict = field(default_factory=dict)             # 流程号 → {阶段: StageItems}
    skipped: int = 0                                      # 无变化被跳过的零件数
    skipped_ids: list = field(default_factory=list)       # 被跳过的流程号（界面据此区分跳过与失败）
    errors: list = field(default_factory=list)            # [(零件号, 中文原因)]
    unconfirmed: list = field(default_factory=list)       # [(零件号, 阶段)] 未确认的阶段
    list_complete: bool = True                            # 总表是否完整（分页有没有被截断）
    cancelled: bool = False



#: 登录页的典型特征（表单字段、标题、跳转地址）
_LOGIN_MARKERS = ('name="j_username"', 'id="loginForm"', "j_security_check")
_LOGIN_TITLES = ("login", "sign in", "signin", "登录", "connexion", "anmelden")


def _looks_like_login(resp) -> bool:
    """判断一个响应是不是「被退回到登录页」（会话失效）。

    门户会话失效时不会返回 401，而是 302 到登录页、HTTP 仍是 200，
    不认出来的话每个零件都会「成功」解析出空数据，比报错更糟。
    """
    url = (getattr(resp, "url", "") or "").lower()
    if url and ("login" in url or "j_security_check" in url or "signin" in url):
        return True
    text = getattr(resp, "text", "") or ""
    head = text[:30000]
    if any(m in head for m in _LOGIN_MARKERS):
        return True
    m = re.search(r"<title[^>]*>(.*?)</title>", head, re.S | re.I)
    if m:
        title = _txt(m.group(1)).lower()
        if any(k in title for k in _LOGIN_TITLES):
            return True
    if 'name="userPassword"' in head and "退出登陆" not in text:
        return True
    return False


#: 阶段页的门户特征。命中两处以上才认为「这确实是门户的阶段页」
_STAGE_MARKERS = (
    'name="selectedItems"', 'name="dueDate"', 'name="approbationDate"', 'name="status"',
    "displayInitiatedStage", "displayInitiatedDeliverable", "stageId=", "itemId=",
    'class="datatable"', "pqaPartListLines", "PQA Process", "displayInitiatedProcess",
)
#: 明确的错误页特征：命中就不算正常页面
_ERROR_MARKERS = (
    "internal server error", "service unavailable", "bad gateway", "gateway timeout",
    "page not found", "404 not found", "an error occurred",
)
_MIN_STAGE_HITS = 2


def _looks_like_stage_page(html: str) -> bool:
    """判断「这页确实是门户的阶段页，只是没有事项」。

    只有页面里能认出两处以上门户特有字段才算正常；登录页、错误页、空白页都认不出来，
    交给调用方按解析失败处理。
    """
    if not html or len(html) < 200:
        return False
    low = html.lower()
    if any(m in low for m in _ERROR_MARKERS):
        return False
    hits = sum(1 for m in _STAGE_MARKERS if m.lower() in low)
    return hits >= _MIN_STAGE_HITS


def _guard_login(resp) -> None:
    """会话失效时抛 LoginExpired（中文原因），调用方据此中止整个同步。"""
    if _looks_like_login(resp):
        raise LoginExpired("门户会话已失效，本次同步已中止，未写入任何数据")


def _guard_permission(html: str) -> None:
    """识别门户的无权限错误页；它返回 HTTP 200，不能误判为空白或结构变化。"""
    if "you are not authorized to open this pqa process" in (html or "").lower():
        raise PortalAccessError("门户提示：当前账号无权打开该 PQA 流程")


def _same_origin_url(value: str, page_url: str, *, require_login_path: bool = False) -> str:
    """把表单 action / 跳转地址解析为绝对地址，并校验与门户同源。

    账号密码只能发往 https://suppliers.valeo.com：页面被篡改、被重定向到
    仿冒站或 action 写成第三方地址时，一律拒绝，绝不把凭据 POST 出去。
    相对地址按当前页面解析；协议相对（//evil.example/...）、http 降级、
    带 userinfo、非 443 端口、反斜杠混淆都判为异源。
    """
    raw = ("" if value is None else str(value)).strip()
    if not raw or "\\" in raw or any(ord(c) <= 32 for c in raw):
        raise RuntimeError("登录表单地址异常，已中止登录以保护账号密码")
    url = urljoin(page_url or f"{BASE}/suppliers/", raw)
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        raise RuntimeError("登录表单地址异常，已中止登录以保护账号密码") from None
    if (parsed.scheme != "https" or parsed.hostname != urlparse(BASE).hostname
            or port not in (None, 443) or parsed.username or parsed.password):
        raise RuntimeError("登录表单指向了非门户地址，已中止登录以保护账号密码")
    if require_login_path and "login.administrate" not in parsed.path:
        raise RuntimeError("登录表单指向了非门户地址，已中止登录以保护账号密码")
    # 片段不会发给服务器，去掉；默认端口 443 一并归一，提交地址保持规范形式
    return urlunsplit((parsed.scheme, parsed.hostname, parsed.path, parsed.query, ""))


def _norm_delay(value, default: float = 0.4) -> float:
    """请求间隔归一：非数字 / NaN / 无穷回退默认，负数与过大值钳制。"""
    try:
        delay = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(delay):
        return default
    return max(0.0, min(5.0, delay))


def _norm_int(value, default: int) -> int:
    """整数参数归一：布尔与无法解析的值回退默认（如 workers="abc"）。"""
    if isinstance(value, bool):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


class ValeoClient:
    def __init__(self, user: str, password: str, delay: float = 0.4):
        self.user = "" if user is None else str(user).strip()
        self.password = "" if password is None else str(password)
        self.delay = _norm_delay(delay)
        self.s = _load_requests().Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
        self.logged_in = False
        self.list_complete = True      # 最近一次总表是否完整（分页没有被截断）

    # ---------- 登录 ----------
    def login(self) -> None:
        r = self.s.get(f"{BASE}/suppliers/", timeout=30)
        r.raise_for_status()
        # 找登录表单的 action（双引号 / 单引号都认，属性名大小写不敏感）；
        # 找到后必须校验同源，异源直接拒绝，凭据绝不发往第三方。
        action = ""
        for m in re.finditer(r"""(?<![-\w])action\s*=\s*(?:"([^"]*)"|'([^']*)')""",
                             r.text or "", re.I):
            value = H.unescape(m.group(1) or m.group(2) or "")
            if "login.administrate" in value:
                action = _same_origin_url(value, getattr(r, "url", ""),
                                          require_login_path=True)
                break
        if not action:
            raise RuntimeError("未找到登录表单，门户结构可能已变化")
        # 跳转也逐跳校验同源：307/308 会原样重发请求体，若被跳到第三方
        # 等于把密码再发一遍；301/302/303 按惯例改 GET、不带凭据。
        url, method = action, "post"
        r2 = None
        for _ in range(6):
            if method == "post":
                r2 = self.s.post(url, data={"userLogin": self.user,
                                            "userPassword": self.password},
                                 timeout=30, allow_redirects=False)
            else:
                r2 = self.s.get(url, timeout=30, allow_redirects=False)
            status = getattr(r2, "status_code", 200) or 200
            headers = getattr(r2, "headers", None) or {}
            location = headers.get("Location") or headers.get("location") or ""
            if status not in (301, 302, 303, 307, 308) or not location:
                break
            url = _same_origin_url(location, url)
            if status in (301, 302, 303):
                method = "get"
        else:
            raise RuntimeError("登录跳转次数过多，已中止登录")
        r2.raise_for_status()
        if "userPassword" in (r2.text or "") and "退出登陆" not in (r2.text or ""):
            raise RuntimeError("登录失败：账号或密码不正确，或账号被锁定")
        self.logged_in = True

    def _check_login(self) -> None:
        if not self.logged_in:
            self.login()

    def fetch_process_list(self, max_pages: int = 100,
                           progress: Callable[[int, int, str], None] | None = None,
                           cancelled: Callable[[], bool] | None = None) -> list[ProcessRow]:
        """抓项目-零件-流程总表（门户首页数据）。

        任一页被退回到登录页时抛 LoginExpired；任一页解析不出零件列表时抛 PortalParseError
        （不允许把解析失败当成「0 个零件」）；用户取消时抛 SyncCancelled。

        本次总表是否完整记在 self.list_complete：分页被 max_pages 截断时为 False，
        调用方据此决定能不能清理「门户里已删除的零件」。
        """
        self._check_login()
        if cancelled and cancelled():
            raise SyncCancelled("已取消同步，本次未写入任何数据")
        r = self.s.get(DASH_URL, timeout=60)
        r.raise_for_status()
        _guard_login(r)
        rows = self._parse_list(r.text)
        total_pages = self._total_pages(r.text)
        max_pages = max(1, _norm_int(max_pages, 100))
        url = f"{BASE}/suppliers/displayInitiatedDashBoardProcesses.administrate"
        last_page = min(total_pages, max_pages)
        self.list_complete = last_page >= total_pages
        if progress:
            progress(0, 0, f"正在读取零件清单（第 1/{last_page} 页）")
        # 分页保持串行：门户的列表分页共用同一个 JSESSIONID，并发 POST 时
        # 曾出现服务端互锁、整次同步卡住；这里用时间换稳定性，明细页再并发。
        for page in range(2, last_page + 1):
            if cancelled and cancelled():
                raise SyncCancelled("已取消同步，本次未写入任何数据")
            time.sleep(self.delay)
            data = dict(PAGE_FIELDS)
            data["page"] = str(page)
            rp = self.s.post(url, data=data, timeout=60, headers={"Referer": DASH_URL})
            rp.raise_for_status()
            _guard_login(rp)
            rows.extend(self._parse_list(rp.text))
            if progress:
                progress(0, 0, f"正在读取零件清单（第 {page}/{last_page} 页，已读到 {len(rows)} 个零件）")
        return rows

    @staticmethod
    def _total_pages(html: str) -> int:
        nums = [int(x) for x in re.findall(r"paginate\((\d+)\)", html)]
        return max(nums) if nums else 1

    def _parse_list(self, html: str) -> list[ProcessRow]:
        """解析门户返回的列表页 HTML，抽出事项行。

        找不到零件列表时抛 PortalParseError —— 不能返回空列表冒充「没有零件」。
        """
        table = ""
        for m in re.finditer(r'<table[^>]*class="datatable"[^>]*>(.*?)</table>', html, re.S | re.I):
            seg = m.group(1)
            if "Project" in seg and "processId=" in seg:
                table = seg
                break
        if not table:
            raise PortalParseError("门户列表页解析失败：没有找到零件列表")
        out = []
        for tr in re.finditer(r"<tr[^>]*>(.*?)</tr>", table, re.S | re.I):
            tds = re.findall(r"<td[^>]*>(.*?)</td>", tr.group(1), re.S | re.I)
            if len(tds) < 19:
                continue
            pid = re.search(r"processId=(\d+)", tr.group(1))
            if not pid:
                continue
            row = ProcessRow(process_id=pid.group(1))
            row.project = _txt(tds[1])
            row.type = _txt(tds[2])
            row.part_no = _txt(tds[3])
            row.part_desc = _txt(tds[4])
            row.rev_level = _txt(tds[5])
            row.orgaloc = _txt(tds[6])
            row.supplier = _txt(tds[7])
            row.vrf = _txt(tds[8])
            row.tooling_launch = _txt(tds[9])
            row.supplier_fpdr = _txt(tds[10])
            row.is_validation = _txt(tds[11])
            for i, key in enumerate(STAGE_KEYS):
                cell = tds[12 + i] if 12 + i < len(tds) else ""
                row.__dict__[key.lower()] = self._stage_status(cell)
                sid = re.search(r"stageId=(\d+)", cell)
                if sid:
                    row.stage_ids[key] = sid.group(1)
            out.append(row)
        return out

    @staticmethod
    def _stage_status(cell: str) -> str:
        m = re.search(r'<img src="([^"]+)"', cell, re.I)
        if not m:
            return ""
        src = m.group(1).replace("images/Dashboard - ", "").replace(".gif", "").strip()
        return STATUS_IMG.get(src, src)

    # ---------- 详情 ----------
    def clone_session(self) -> requests.Session:
        """给并发线程用的独立 Session：共用登录 Cookie，避免多线程抢同一个连接池。"""
        s = _load_requests().Session()
        s.headers.update(self.s.headers)
        s.cookies.update(self.s.cookies)
        return s

    def fetch_detail(self, process_id: str, session: requests.Session | None = None) -> ProcessDetail:
        """抓单个零件的 PQA 流程详情（DESV / PROV / SISV 三个阶段的事项）。"""
        self._check_login()
        sess = session or self.s
        r = sess.get(DETAIL_URL.format(pid=quote(str(process_id), safe="")), timeout=60)
        r.raise_for_status()
        h = r.text
        # 会话失效时门户不会返回 401，而是 302 到登录页、HTTP 仍是 200。
        # 不认出来的话每个零件都"成功"解析出空详情，比报错更糟。
        _guard_login(r)
        _guard_permission(h)
        d = ProcessDetail()
        d.pqa_process_no = self._field(h, "PQA Process")
        m = re.search(r'name="pqaPartListLines\[0\]\.partName" value="([^"]*)"', h)
        if m:
            d.part_name = H.unescape(m.group(1))
        d.segment_code = self._field(h, "Segment Code")
        d.complexity = self._field(h, "Complexity")
        m = re.search(r'Has Electronic Component</td>(.*?)</tr>', h, re.S | re.I)
        if m:
            tds = re.findall(r"<td[^>]*>(.*?)</td>", m.group(1), re.S | re.I)
            if len(tds) >= 4:
                d.has_electronics = _txt(tds[3])

        # 顶部进度条由 JS 渲染，原始 HTML 中是 label/date/imageCode 变量块
        for m in re.finditer(r'label\s*=\s*"([^"]+)";(.{0,800}?)displayStatus\(', h, re.S):
            title = m.group(1).strip()
            key = STAGE_TITLES.get(title)
            if not key:
                continue
            body = m.group(2)
            dt = re.search(r'date\s*=\s*"([^"]*)"', body)
            ic = re.search(r'imageCode\s*=\s*"([^"]*)"', body)
            if dt and dt.group(1):
                d.stage_dates[key] = dt.group(1)
            if ic:
                d.stage_status[key] = IMAGE_CODE_STATUS.get(ic.group(1), ic.group(1))
        return d

    @staticmethod
    def _field(html: str, label: str) -> str:
        m = re.search(label + r"\s*:?\s*</td>\s*<td[^>]*>(.*?)</td>", html, re.S | re.I)
        if m:
            return _txt(m.group(1))
        m = re.search(label + r"[^<]*</td>\s*<td[^>]*>(.*?)</td>", html, re.S | re.I)
        return _txt(m.group(1)) if m else ""

    # ---------- 子页事项 ----------
    def fetch_stage_items(self, stage_id: str,
                          session: requests.Session | None = None) -> StageItems:
        """抓某个阶段的事项清单。

        返回 StageItems：confirmed=True 表示这份清单可信；confirmed=False 表示
        「页面结构正常，但没能确认这个阶段有没有事项」，保存时不得清空原有事项。

        会话失效抛 LoginExpired；页面明显异常（登录页、错误页、认不出门户特征）时抛
        PortalParseError —— 只有这种情况才算抓取失败。
        """
        self._check_login()
        sess = session or self.s
        r = sess.get(STAGE_URL.format(sid=quote(str(stage_id), safe="")), timeout=60)
        r.raise_for_status()
        _guard_login(r)
        h = r.text
        _guard_permission(h)
        i = h.find("<!-- Items -->")
        if i < 0:
            # 门户对「这个阶段确实没有事项」可能本来就不输出事项列表标记：
            # 页面里能认出门户结构时当作空阶段（未确认），认不出来才算解析失败。
            if _looks_like_stage_page(h):
                return StageItems(confirmed=False)
            raise PortalParseError("门户阶段页解析失败：没有找到事项列表")
        seg = h[i:]
        items = []
        for tr in re.split(r'<tr class="(?:row|altrow)"', seg)[1:]:
            tr = tr.split("</tr>")[0]
            tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)
            if len(tds) < 5:
                continue
            seq = _txt(tds[2])
            name = _txt(tds[4])
            if not (seq or name):
                continue
            g = lambda n: (re.search(rf'name="{n}" value="([^"]*)"', tr).group(1)
                           if re.search(rf'name="{n}" value="([^"]*)"', tr) else "")
            item_id = g("selectedItems")
            # 事项页地址：优先用行内真实的 deliverable 链接，其次用 itemId，
            # 最后才退回阶段页（在界面上兜底）
            m_iid = re.search(r"itemId=(\d+)", tr)
            iid = m_iid.group(1) if m_iid else (item_id if item_id.isdigit() else "")
            url = DELIVERABLE_URL.format(iid=iid) if iid else ""
            items.append(StageItem(item_id=item_id, seq=seq, name=name,
                                   performed_at=g("location"), status=g("status"),
                                   action_date=g("approbationDate"), deadline=g("dueDate"),
                                   url=url))
        if items:
            return StageItems(items, confirmed=True)
        # 标记在、一条也没解析出来：页面里还有 <tr> 说明行结构变了，不能当成「没有事项」
        return StageItems(confirmed=False if "<tr" in seg.lower() else True)

    # ---------- 全量 ----------
    @staticmethod
    def signature(row: ProcessRow) -> tuple:
        """判断「这个零件的数据有没有变」用的指纹。

        只取总表上能看到的字段：任一阶段状态、FDPR、版本、供应商、零件描述、
        组织地点或阶段 ID 变了，就认为需要重新抓明细；全都一样就复用上次的
        结果，省掉 4 次请求。与 Store.signatures 共用 process_signature，
        保证同一零件在抓取端与存储端算出的指纹完全一致。
        """
        if isinstance(row, dict):
            return process_signature(row, row.get("stage_ids"))
        values = {name: getattr(row, name, "") for name in SIGNATURE_FIELDS}
        return process_signature(values, getattr(row, "stage_ids", None))

    def fetch_all(self, progress: Callable[[int, int, str], None] | None = None,
                  cancelled: Callable[[], bool] | None = None,
                  reuse: dict[str, tuple] | None = None,
                  workers: int = 3,
                  max_pages: int = 100,
                  only_parts: set[str] | None = None) -> FetchResult:
        """抓全量数据。reuse 是「上次的指纹表」，指纹一致的零件跳过明细抓取。

        progress 的实参顺序是 progress(已完成, 总数, 当前说明)，与
        fetch_process_list、Worker.report 一致（之前这里写成了
        Callable[[str, int, int]]，说明与实际顺序相反，调用方照签名写就会串位）。
        总数传 0 表示「总量未知」，界面应显示滚动条而不是百分比。

        返回 FetchResult。被跳过零件的 items 不出现在返回值里，保存时不会动它们原有的明细；
        skipped_ids 列出被跳过的流程号，界面据此区分「跳过」与「抓取失败」。

        失败处理（保证调用方不会把残缺数据写进库）：
        - 任一零件实际取数 / 解析失败 → 该零件整体不返回
          （不在 details / items 里），保存时整行跳过，保留上次的数据；
        - 门户没有提供某阶段的 stageId → 该阶段记为未确认并跳过，
          有链接的其他阶段继续更新；未抓取阶段在保存时保留原有事项；
        - 会话失效（登录页）→ 其余线程立即停手，整个函数抛 LoginExpired，
          调用方不应再调用 store.save（本次不写库）；
        - 用户取消 → 抛 SyncCancelled，同样不写库、不触发任何清理。
        """
        if cancelled and cancelled():
            raise SyncCancelled("已取消同步，本次未写入任何数据")
        rows = self.fetch_process_list(progress=progress, cancelled=cancelled,
                                       max_pages=max_pages)
        reuse = reuse or {}
        if isinstance(only_parts, (str, bytes)):
            # 传单个零件号字符串时按一个零件处理，不能按子串匹配
            only_parts = {only_parts.decode("utf-8", "ignore")
                          if isinstance(only_parts, bytes) else only_parts}
        if only_parts is not None:
            only_parts = {str(x).strip() for x in only_parts}
        todo = [r for r in rows if reuse.get(r.process_id) != self.signature(r)]
        if only_parts is not None:
            # O6「重试失败项」：只抓上次失败的零件，其余零件完全不动
            todo = [r for r in todo if (r.part_no or "").strip() in only_parts]
        skipped_ids = [r.process_id for r in rows if reuse.get(r.process_id) == self.signature(r)]
        skipped = len(skipped_ids)

        details: dict[str, ProcessDetail] = {}
        items: dict[str, dict[str, list[StageItem]]] = {}
        errors: list[tuple[str, str]] = []      # (零件号, 失败原因)
        unconfirmed: list[tuple[str, str]] = []  # (零件号, 阶段)：页面正常但没能确认有没有事项
        total = len(todo)
        if not total:
            return FetchResult(rows=rows, details=details, items=items, skipped=skipped,
                               skipped_ids=skipped_ids, errors=errors, unconfirmed=unconfirmed,
                               list_complete=getattr(self, "list_complete", True))

        if progress:
            progress(0, total, f"共 {len(rows)} 个零件，{skipped} 个无变化已跳过")

        lock = threading.Lock()
        state = {"done": 0}
        expired = threading.Event()
        tls = threading.local()

        def sess() -> requests.Session:
            """同一线程复用一个会话：复用 TLS 连接，把每请求 1 秒的握手省掉。"""
            s = getattr(tls, "s", None)
            if s is None:
                s = self.clone_session()
                tls.s = s
            return s
        # 每个零件的明细与阶段拼装状态：detail 一页 + 每个有链接的阶段一页
        pending: dict[str, dict] = {}
        for row in todo:
            pend = {"detail": None, "items": {}, "left": 1, "error": None}
            for key in TARGET_STAGES:
                if row.stage_ids.get(key):
                    pend["left"] += 1
                else:
                    with lock:
                        unconfirmed.append((row.part_no, key))
            pending[row.process_id] = pend

        def task(kind: str, row: ProcessRow, key: str = "", sid: str = ""):
            """线程池任务：一次只发一个门户请求。

            以前按零件并行、零件内部的 1 详情 + 7 阶段串行，单零件约 30 秒，
            62 个零件要半个多小时；拆成请求级并行后连接不空转，整表快一个数量级。
            任何一次失败只影响该零件（整体不落库），绝不拿空数据冒充成功。
            """
            if (cancelled and cancelled()) or expired.is_set():
                return kind, row.process_id, key, None, "已取消", False
            for attempt in (1, 2):
                sess_ = sess()
                try:
                    if kind == "detail":
                        return kind, row.process_id, key, self.fetch_detail(
                            row.process_id, session=sess_), None, True
                    got = self.fetch_stage_items(sid, session=sess_)
                    return kind, row.process_id, key, got, None, True
                except LoginExpired as e:
                    expired.set()
                    return kind, row.process_id, key, None, str(e), False
                except Exception as e:               # noqa: BLE001
                    if attempt == 1 and isinstance(
                            e, (_load_requests().RequestException, TimeoutError)):
                        time.sleep(0.5)              # 网络抖动重试一次，解析错误不重试
                        continue
                    return kind, row.process_id, key, None, _why(e), False
            return kind, row.process_id, key, None, "重试后仍失败", False

        task_list = []
        for row in todo:
            task_list.append(("detail", row, "", ""))
            for key in TARGET_STAGES:
                sid = row.stage_ids.get(key) or ""
                if sid:
                    task_list.append(("stage", row, key, sid))

        n_workers = max(1, min(_norm_int(workers, 3) * 2, 8))
        if progress and total > 1:
            progress(0, total, f"按请求并发抓取，并发数 {n_workers}")

        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            futures = [pool.submit(task, *t) for t in task_list]
            for fut in as_completed(futures):
                kind, pid, key, obj, why, ok = fut.result()
                pend = pending[pid]
                if not ok:
                    if pend["error"] is None:
                        pend["error"] = why or "抓取失败"
                elif kind == "detail":
                    pend["detail"] = obj
                else:
                    pend["items"][key] = obj
                pend["left"] -= 1
                if pend["left"] <= 0:
                    if pend["error"] or pend["detail"] is None:
                        errors.append((next((r.part_no for r in todo
                                             if r.process_id == pid), pid),
                                       pend["error"] or "没有取到详情"))
                    else:
                        details[pid] = pend["detail"]
                        items[pid] = pend["items"]
                        for k, got in pend["items"].items():
                            if getattr(got, "confirmed", True) is False:
                                unconfirmed.append((next(
                                    (r.part_no for r in todo
                                     if r.process_id == pid), pid), k))
                        with lock:
                            state["done"] += 1
                            n = state["done"]
                        if progress:
                            row = next(r for r in todo if r.process_id == pid)
                            progress(n, total, f"{row.part_no} {row.project}")
                if expired.is_set():
                    break

        if expired.is_set():
            raise LoginExpired("门户会话已失效，本次同步已中止，未写入任何数据")
        if cancelled and cancelled():
            raise SyncCancelled("已取消同步，本次未写入任何数据")
        return FetchResult(rows=rows, details=details, items=items, skipped=skipped,
                               skipped_ids=skipped_ids, errors=errors, unconfirmed=unconfirmed,
                               list_complete=getattr(self, "list_complete", True))
