"""局域网手机只读看板：调用方生成快照，HTTP 服务只发布这份内存数据。

快照生成必须在拥有数据库连接的线程（通常是 UI 线程）执行；HTTP 工作线程
只读取序列化后的字节，不接触 SQLite、JSON Store、Qt 或文件系统。
"""
from __future__ import annotations

import copy
import json
import secrets
import socket
import threading
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .dashboard import build_dashboard
from .lanshare import AuthGuard, lan_addresses, new_token
from .shipping import parse_date

FDPR_DAYS = 30


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _iso_day(value) -> tuple[str, date | None]:
    parsed = parse_date(value)
    return (parsed.isoformat(), parsed) if parsed else (_text(value), None)


def _todo_row(todo, today: date, *, manual: bool) -> dict | None:
    if manual:
        due, parsed = _iso_day(todo.due)
        # 无到期日（为空或解析不出）也保留：due 置空、days_left 为 None，
        # 由 add_todo 放进 no_due 桶，不再整条丢弃。
        return {
            "source": "manual",
            "kind": "手动待办",
            "text": _text(todo.text),
            "project": _text(todo.project_name),
            "part_no": _text(todo.part_no),
            "due": due if parsed is not None else "",
            "days_left": (parsed - today).days if parsed is not None else None,
        }
    if todo.days_left is None:
        return None
    return {
        "source": "auto",
        "kind": _text(todo.kind),
        "text": _text(todo.content),
        "project": _text(todo.project_name),
        "part_no": "",
        "ref": _text(todo.ref_id),
        "due": _text(todo.due),
        "days_left": todo.days_left,
    }


def build_snapshot(db, srm_store, ship_store, todo_store,
                   today: date | None = None, now: datetime | None = None,
                   only_project_ids: set[int] | None = None) -> dict:
    """在调用方线程汇总只读数据；单个来源失败不影响其他板块。

    返回 dict 仅含可 JSON 序列化的展示字段，不包含路径、门户账号、链接、
    异常原文或堆栈。``today`` / ``now`` 供确定性测试使用。
    """
    today = today or date.today()
    stamp = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    warnings: list[str] = []
    projects, ships = [], []

    if db is not None:
        try:
            projects = list(db.list_projects())
        except Exception:                       # noqa: BLE001 不向外传异常与路径
            warnings.append("项目数据暂不可用")
    if ship_store is not None:
        try:
            ships = list(ship_store.list().get("items", []))
        except Exception:                       # noqa: BLE001
            warnings.append("发货数据暂不可用")

    # O19：只分享部分项目时，先把项目、发货、门户全部收窄到同一批项目名，
    # 待办/里程碑/FDPR 都是从这些数据推导出来的，会随之一起收窄。
    scope_names: set[str] | None = None
    if only_project_ids is not None:
        scope_names = {_text(p.name) for p in projects if p.id in only_project_ids}
        projects = [p for p in projects if p.id in only_project_ids]
        ships = [r for r in ships if _text(r.get("project")) in scope_names]

    dashboard = None
    try:
        dashboard = build_dashboard(projects, ships, today=today, days=7)
    except Exception:                           # noqa: BLE001
        warnings.append("项目节点与自动待办暂不可用")

    # no_due：无到期日的手动待办（days_left 为 None）；>7 天的仍不进快照
    buckets = {"overdue": [], "today": [], "next7": [], "no_due": []}

    def add_todo(row: dict | None) -> None:
        if row is None:
            return
        days = row["days_left"]
        if days is None:
            buckets["no_due"].append(row)
            return
        key = "overdue" if days < 0 else "today" if days == 0 else "next7" if days <= 7 else ""
        if key:
            buckets[key].append(row)

    if dashboard is not None:
        for todo in dashboard.todo:
            add_todo(_todo_row(todo, today, manual=False))
    if todo_store is not None:
        try:
            for todo in todo_store.open_items():
                # 限定分享范围时，手动待办也按 project_id 收窄（无关联项目的不显示）
                if only_project_ids is not None:
                    pid = todo.project_id
                    if isinstance(pid, str) and pid.strip().lstrip("-").isdigit():
                        pid = int(pid)
                    if pid not in only_project_ids:
                        continue
                add_todo(_todo_row(todo, today, manual=True))
        except Exception:                       # noqa: BLE001
            warnings.append("手动待办暂不可用")

    for key, rows in buckets.items():
        if key == "no_due":
            # 无到期日按项目/零件号/事项排序（days_left 为 None，不能参与比较）
            rows.sort(key=lambda r: (r["project"], r["part_no"], r["text"]))
        else:
            rows.sort(key=lambda r: (r["days_left"], r["project"], r["part_no"], r["text"]))

    milestones = []
    if dashboard is not None:
        by_id = {p.id: p for p in projects}
        for row in dashboard.milestones:
            project = by_id.get(row.get("project_id"))
            milestones.append({
                "project": _text(row.get("project")),
                "project_no": _text(project.project_no) if project else "",
                "code": _text(project.code) if project else "",
                "part_nos": list(project.part_nos) if project else [],
                "name": _text(row.get("name")),
                "plan_date": _text(row.get("plan_date")),
                "days_left": row.get("days_left"),
                "done": bool(row.get("done")),
                "note": _text(row.get("note")),
            })

    fdpr = []
    if srm_store is not None:
        try:
            for row in srm_store.processes():
                if scope_names is not None and _text(row["project"]) not in scope_names:
                    continue
                due, parsed = _iso_day(row["supplier_fpdr"])
                if parsed is None:
                    continue
                days = (parsed - today).days
                if days > FDPR_DAYS:
                    continue
                fdpr.append({
                    "project": _text(row["project"]),
                    "part_no": _text(row["part_no"]),
                    "part_name": _text(row["part_name"] or row["part_desc"]),
                    "rev_level": _text(row["rev_level"]),
                    "fdpr": due,
                    "days_left": days,
                })
            fdpr.sort(key=lambda r: (r["days_left"], r["part_no"], r["project"]))
        except Exception:                       # noqa: BLE001
            warnings.append("门户 FDPR 暂不可用")

    shipments = []
    for row in ships:
        details = []
        for item in row.get("items") or []:
            if not isinstance(item, dict):
                continue
            details.append({
                "part_no": _text(item.get("part_no")),
                "part_name": _text(item.get("part_name")),
                "qty": item.get("qty", ""),
                "unit": _text(item.get("unit")),
            })
        plan, _ = _iso_day(row.get("plan_date"))
        actual, _ = _iso_day(row.get("actual_date"))
        shipments.append({
            "id": _text(row.get("id")),
            "project": _text(row.get("project")),
            "customer": _text(row.get("customer")),
            "status": _text(row.get("status")),
            "status_label": _text(row.get("status_label") or row.get("status")),
            "plan_date": plan,
            "actual_date": actual,
            "days_left": row.get("days_left"),
            "parts": details,
            "part_nos": [x["part_no"] for x in details if x["part_no"]],
        })

    return {
        "generated_at": stamp,
        "today": today.isoformat(),
        "todos": buckets,
        "fdpr": fdpr,
        "milestones": milestones,
        "shipments": shipments,
        "warnings": warnings,
    }


def _json_bytes(value) -> bytes:
    # 即使调用方误把文本放进 HTML 上下文，<>& 也不会形成标签；页面仍用 textContent。
    text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return (text.replace("&", "\\u0026").replace("<", "\\u003c")
            .replace(">", "\\u003e").replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029").encode("utf-8"))


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, ctx):
        super().__init__(addr, handler)
        self.ctx = ctx


class _Handler(BaseHTTPRequestHandler):
    server_version = "PMWorkbench"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    @property
    def ctx(self):
        return self.server.ctx

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, content_type: str,
              extra: dict[str, str] | None = None) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", _CSP)
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def _json(self, value, code: int = 200, extra=None) -> None:
        self._send(code, _json_bytes(value), "application/json; charset=utf-8", extra)

    def _token_ok(self) -> bool:
        supplied = parse_qs(urlsplit(self.path).query).get("t", [""])[0]
        if supplied and secrets.compare_digest(supplied, self.ctx.token):
            return True
        cookies = self.headers.get("Cookie", "").split(";")
        for cookie in cookies:
            name, sep, value = cookie.strip().partition("=")
            if sep and name == "pmw_dashboard" and secrets.compare_digest(value, self.ctx.token):
                return True
        return False

    def _authorized(self, html: bool = False) -> bool:
        ip = self.client_address[0]
        wait = self.ctx.guard.locked_for(ip)
        if wait > 0:
            if html:
                self._send(429, _DENIED_PAGE, "text/html; charset=utf-8")
            else:
                self._json({"ok": False, "error": "访问过于频繁，请稍后重试"}, 429)
            return False
        if self._token_ok():
            self.ctx.guard.success(ip)
            return True
        self.ctx.guard.fail(ip)
        if html:
            self._send(403, _DENIED_PAGE, "text/html; charset=utf-8")
        else:
            self._json({"ok": False, "error": "访问码无效"}, 403)
        return False

    def do_GET(self):
        if not self.ctx.running:
            self.close_connection = True
            self._json({"ok": False, "error": "服务已停止"}, 503, {"Connection": "close"})
            return
        path = urlsplit(self.path).path
        if path == "/":
            if not self._authorized(html=True):
                return
            self._send(200, _PAGE, "text/html; charset=utf-8", {
                "Set-Cookie": f"pmw_dashboard={self.ctx.token}; Path=/; HttpOnly; SameSite=Strict",
            })
            return
        if not self._authorized():
            return
        if path == "/api/snapshot":
            self._send(200, self.ctx.snapshot_bytes(), "application/json; charset=utf-8")
        elif path == "/app.js":
            self._send(200, _APP_JS, "text/javascript; charset=utf-8")
        elif path == "/app.css":
            self._send(200, _APP_CSS, "text/css; charset=utf-8")
        else:
            self._json({"ok": False, "error": "未知路径"}, 404)

    def _method_not_allowed(self):
        # 不读取、也不消费请求体；关闭连接，避免把 body 当成下一条请求。
        self.close_connection = True
        self._json({"ok": False, "error": "只读看板仅支持 GET"}, 405,
                   {"Allow": "GET", "Connection": "close"})

    do_POST = _method_not_allowed
    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_OPTIONS = _method_not_allowed
    do_HEAD = _method_not_allowed
    do_TRACE = _method_not_allowed
    do_CONNECT = _method_not_allowed

    def __getattr__(self, name):
        if name.startswith("do_"):
            return self._method_not_allowed
        raise AttributeError(name)


class MobileDashboardServer:
    """只发布内存快照的 HTTP 服务；生命周期由桌面对话框管理。"""

    def __init__(self, snapshot: dict | None = None):
        self._snapshot_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._snapshot: dict = {}
        self._payload = _json_bytes({})
        if snapshot is not None:
            self.update_snapshot(snapshot)
        self.token = ""
        self.port = 0
        self.ip = ""
        self.binds: list[str] = []
        self.guard = AuthGuard()
        self._httpd: list[_Server] = []
        self._threads: list[threading.Thread] = []

    @property
    def running(self) -> bool:
        return bool(self._httpd)

    @property
    def snapshot(self) -> dict:
        with self._snapshot_lock:
            return copy.deepcopy(self._snapshot)

    def snapshot_bytes(self) -> bytes:
        with self._snapshot_lock:
            return self._payload

    def update_snapshot(self, snapshot: dict) -> None:
        """原子替换快照；序列化失败时保留上一份可用数据。"""
        if not isinstance(snapshot, dict):
            raise TypeError("snapshot 必须是 dict")
        payload = _json_bytes(snapshot)
        copied = copy.deepcopy(snapshot)
        with self._snapshot_lock:
            self._snapshot, self._payload = copied, payload

    def start(self, bind_ips: list[str] | None = None, port: int = 0) -> str:
        """启动并返回含随机访问码的地址；默认仅主 LAN IP 与 127.0.0.1。"""
        with self._lifecycle_lock:
            if self.running:
                return self.url()
            ips = ([lan_addresses()[0], "127.0.0.1"] if bind_ips is None
                   else [str(x).strip() for x in bind_ips if str(x).strip()])
            self.binds = list(dict.fromkeys(ips))
            if not self.binds:
                raise ValueError("至少指定一个监听地址")
            if any(ip in {"0.0.0.0", "::", ""} for ip in self.binds):
                raise ValueError("只读看板不允许监听全部网卡")
            self.token = new_token()
            self.guard = AuthGuard()
            servers: list[_Server] = []
            try:
                selected_port = int(port)
                for ip in self.binds:
                    srv = _Server((ip, selected_port), _Handler, self)
                    selected_port = srv.server_address[1]
                    servers.append(srv)
            except Exception:
                for srv in servers:
                    srv.server_close()
                self._httpd = []
                self._threads = []
                self.port = 0
                raise
            self.port = selected_port
            self.ip = next((x for x in self.binds if not x.startswith("127.")), self.binds[0])
            self._httpd = servers
            self._threads = [threading.Thread(
                target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
                for srv in servers]
            for thread in self._threads:
                thread.start()
            return self.url()

    def stop(self) -> None:
        """停止监听并关闭套接字；返回后原地址即不可再访问。"""
        with self._lifecycle_lock:
            servers, threads = self._httpd, self._threads
            self._httpd, self._threads = [], []
            for srv in servers:
                try:
                    srv.shutdown()
                except OSError:
                    pass
            for srv in servers:
                try:
                    srv.server_close()
                except OSError:
                    pass
            for thread in threads:
                thread.join(timeout=2)
            self.port = 0
            self.token = ""

    def url(self) -> str:
        return f"http://{self.ip}:{self.port}/?t={self.token}" if self.running else ""


_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'")

_DENIED_PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>无法访问</title></head>
<body><h1>访问码无效</h1><p>请重新扫描电脑上 PMWorkbench 显示的二维码。</p></body></html>""".encode("utf-8")

_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>PMWorkbench 手机看板</title><link rel="stylesheet" href="/app.css">
<script src="/app.js" defer></script></head>
<body><header><div><h1>项目看板</h1><p id="generated">只读 · 正在读取</p></div>
<button id="refresh" type="button">刷新</button></header>
<main><label class="search"><span>搜索项目或零件号</span>
<input id="search" type="search" placeholder="输入项目、零件号或事项" autocomplete="off"></label>
<p id="message" role="status"></p>
<section class="summary" aria-label="待办概览">
<div><strong id="count-overdue">0</strong><span>逾期</span></div>
<div><strong id="count-today">0</strong><span>今日</span></div>
<div><strong id="count-next7">0</strong><span>未来 7 天</span></div></section>
<section class="card" data-section="overdue"><h2>逾期待办</h2><div id="overdue"></div></section>
<section class="card" data-section="today"><h2>今日待办</h2><div id="today"></div></section>
<section class="card" data-section="next7"><h2>未来 7 天</h2><div id="next7"></div></section>
<section class="card" data-section="no_due"><h2>无到期日待办</h2><div id="no_due"></div></section>
<section class="card" data-section="fdpr"><h2>近期 FDPR</h2><div id="fdpr"></div></section>
<section class="card" data-section="milestones"><h2>项目开发节点</h2><div id="milestones"></div></section>
<section class="card" data-section="shipments"><h2>发货状态</h2><div id="shipments"></div></section>
</main><footer>每 60 秒自动刷新 · 无修改、上传或下载功能</footer></body></html>""".encode("utf-8")

_APP_CSS = b"""*{box-sizing:border-box}body{margin:0;background:#f3f4f6;color:#1b1b1f;
font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif}
header{position:sticky;top:0;z-index:2;display:flex;align-items:center;justify-content:space-between;
padding:calc(14px + env(safe-area-inset-top)) 16px 12px;background:rgba(243,244,246,.96);border-bottom:1px solid #e2e4e8}
h1{font-size:21px;margin:0}header p{margin:2px 0 0;color:#686870;font-size:12px}button{border:1px solid #b9bdc5;
border-radius:8px;background:#fff;color:#174d75;padding:8px 15px;font:inherit}main{padding:14px;max-width:900px;margin:auto}
.search{display:block;margin-bottom:12px}.search span{display:block;font-size:13px;font-weight:600;margin-bottom:6px}
input{width:100%;border:1px solid #8a8a94;border-radius:9px;background:#fff;padding:12px;font:inherit;color:#1b1b1f}
#message{min-height:20px;color:#8b4b00;font-size:13px;margin:4px 2px 8px}.summary{display:grid;grid-template-columns:repeat(3,1fr);
gap:9px;margin-bottom:12px}.summary div{background:#fff;border-radius:10px;padding:12px 8px;text-align:center}
.summary strong{display:block;font-size:24px}.summary span{color:#686870;font-size:12px}.summary div:first-child strong{color:#b3261e}
.card{background:#fff;border-radius:11px;padding:13px 14px;margin-bottom:12px;box-shadow:0 1px 2px rgba(0,0,0,.04)}
h2{font-size:16px;margin:0 0 8px}.item{padding:11px 0;border-top:1px solid #eceef1}.item:first-child{border-top:0}
.item h3{font-size:15px;margin:0 0 3px;overflow-wrap:anywhere}.meta{margin:2px 0;color:#62626b;font-size:13px;overflow-wrap:anywhere}
.badge{display:inline-block;border-radius:5px;padding:1px 7px;margin:0 6px 3px 0;background:#edf3f8;color:#28536f;font-size:12px}
.badge.danger{background:#fdecea;color:#a4262c}.badge.ok{background:#eaf6ea;color:#107c10}.empty{color:#777780;font-size:13px;padding:7px 0}
footer{text-align:center;color:#777780;font-size:12px;padding:4px 16px calc(24px + env(safe-area-inset-bottom))}
@media(min-width:700px){main{padding:20px}.card{padding:17px 20px}.summary{gap:14px}}"""

_APP_JS = r"""'use strict';
let snapshot={todos:{overdue:[],today:[],next7:[],no_due:[]},fdpr:[],milestones:[],shipments:[],warnings:[]};
const $=id=>document.getElementById(id);
function node(tag,cls,text){const n=document.createElement(tag);if(cls)n.className=cls;if(text!==undefined)n.textContent=String(text);return n}
function days(n){if(n===null||n===undefined)return '';if(n<0)return '逾期 '+Math.abs(n)+' 天';if(n===0)return '今天';return '还有 '+n+' 天'}
function item(title,lines,badges=[]){const box=node('article','item');box.append(node('h3','',title));for(const b of badges)box.append(node('span','badge'+(b.danger?' danger':b.ok?' ok':''),b.text));for(const line of lines)if(line)box.append(node('p','meta',line));return box}
function terms(){return $('search').value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean)}
function match(row){const hay=JSON.stringify(row).toLocaleLowerCase();return terms().every(t=>hay.includes(t))}
function section(id,rows,format){const host=$(id);host.replaceChildren();const visible=rows.filter(match);if(!visible.length){host.append(node('p','empty',terms().length?'无匹配内容':'暂无内容'));return}for(const row of visible)host.append(format(row))}
function todo(r){const when=r.due?r.due+' · '+days(r.days_left):'无到期日';return item(r.text,[r.project,r.part_no,when],[{text:r.kind,danger:r.days_left!==null&&r.days_left<0}])}
function render(){
 for(const key of ['overdue','today','next7']){const rows=(snapshot.todos&&snapshot.todos[key])||[];$('count-'+key).textContent=rows.length;section(key,rows,todo)}
 section('no_due',(snapshot.todos&&snapshot.todos.no_due)||[],todo);
 section('fdpr',snapshot.fdpr||[],r=>item((r.part_no||'未填写零件号')+' '+r.part_name,[r.project,'FDPR '+r.fdpr,r.rev_level?'图纸版本 '+r.rev_level:''],[{text:days(r.days_left),danger:r.days_left<0}]));
 section('milestones',snapshot.milestones||[],r=>item(r.project+' · '+r.name,[(r.part_nos||[]).join(' / '),r.plan_date,r.note,r.code],[{text:r.done?'已完成':days(r.days_left),danger:!r.done&&r.days_left<0,ok:r.done}]));
 section('shipments',snapshot.shipments||[],r=>{const parts=(r.parts||[]).map(p=>[p.part_no,p.part_name,p.qty!==''?p.qty+' '+(p.unit||''):''].filter(Boolean).join(' · ')).join('；');return item((r.id||'发货')+' · '+r.project,[r.customer,parts,'计划 '+r.plan_date,r.actual_date?'实际 '+r.actual_date:''],[{text:r.status_label||r.status,danger:r.status==='delayed',ok:r.status==='shipped'}])});
 const warning=(snapshot.warnings||[]).join('；');$('message').textContent=warning;
}
async function refresh(){const button=$('refresh');button.disabled=true;try{const response=await fetch('/api/snapshot',{method:'GET',cache:'no-store',credentials:'same-origin'});if(!response.ok)throw new Error('HTTP '+response.status);snapshot=await response.json();$('generated').textContent='只读 · 更新于 '+String(snapshot.generated_at||'').replace('T',' ');render()}catch(_){$('message').textContent='暂时无法刷新，请确认手机仍与电脑连接同一网络。'}finally{button.disabled=false}}
$('search').addEventListener('input',render);$('refresh').addEventListener('click',refresh);refresh();setInterval(refresh,60000);
""".encode("utf-8")


__all__ = ["FDPR_DAYS", "MobileDashboardServer", "build_snapshot"]
