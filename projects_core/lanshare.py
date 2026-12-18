"""局域网文件互传：电脑上开一个本地网页，手机用浏览器打开就能双向传文件。

设计要点：
- 手机端零安装：用手机浏览器访问，不需要装 App、不需要登录
- 二维码直达：地址里带一次性访问码，扫码即通过，同网段其他设备不知道码就打不开
- 双向：手机传上来的进「来自手机」，电脑放进去的在「发到手机」里供手机下载
- 服务只在对话框打开期间运行，关掉即停，不常驻端口
"""
from __future__ import annotations

import json
import mimetypes
import os
import secrets
import shutil
import socket
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

INBOX = "来自手机"
OUTBOX = "发到手机"
CHUNK = 256 * 1024

#: 单个上传的大小上限。手机端页面本身不做限制，服务端必须自己挡住，
#: 否则一个异常请求就能把数据目录所在磁盘写满。
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024
#: 上传前要求磁盘至少还剩这么多空间（留出数据库/备份/系统的余量）
UPLOAD_DISK_RESERVE = 256 * 1024 * 1024
#: 同时处理的请求上限。手机端只会开少量连接，超过这个数通常是异常扫描或
#: 并发上传；限流后剩下的连接排队，避免每请求一线程把内存吃光。
MAX_CONCURRENT_REQUESTS = 8

#: 访问码字符集：去掉 0/O/1/I 这些肉眼容易认错的字符，32 个字符
TOKEN_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
TOKEN_LEN = 16            # 32^16 ≈ 2^80，扫码一次即可，不需要背


def new_token() -> str:
    """生成一个新的访问码。"""
    return "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(TOKEN_LEN))


def lan_addresses() -> list[str]:
    """本机局域网 IPv4 地址，走默认路由的那张网卡排最前。

    电脑上常有 VMware / Hyper-V 之类的虚拟网卡，它们的地址手机连不上，
    所以把能上外网的那张排第一，其余作为备选。
    """
    primary = ""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.3)
        s.connect(("8.8.8.8", 80))
        primary = s.getsockname()[0]
        s.close()
    except OSError:
        pass

    found: list[str] = []
    try:
        _, _, ips = socket.gethostbyname_ex(socket.gethostname())
        found = list(ips)
    except OSError:
        pass

    def usable(ip: str) -> bool:
        return (ip and not ip.startswith("127.") and not ip.startswith("169.254.")
                and ip.count(".") == 3)

    out: list[str] = []
    for ip in ([primary] if usable(primary) else []) + found:
        if usable(ip) and ip not in out:
            out.append(ip)
    return out or ["127.0.0.1"]


def _free_port(binds: list[str], start: int = 8080, tries: int = 24) -> int:
    """找一个在所有绑定地址上都没被占用的端口。"""
    for port in range(start, start + tries):
        socks = []
        ok = True
        try:
            for ip in binds:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    s.bind((ip, port))
                except OSError:
                    ok = False
                    break
                socks.append(s)
        finally:
            for s in socks:
                s.close()
        if ok:
            return port
    raise OSError("8080 之后的端口都被占用了")


class AuthGuard:
    """访问码错误次数限制。

    同一个来源地址连续失败 MAX_FAILS 次后锁定 LOCK_SECONDS 秒，锁定期间
    一律拒绝（429），不再接受尝试；成功一次即清零。避免访问码被暴力枚举。
    """

    MAX_FAILS = 5
    LOCK_SECONDS = 60
    FAIL_DELAY = 0.2          # 每次失败先拖一下，放慢枚举速度

    def __init__(self):
        self._lock = threading.Lock()
        self._fails: dict[str, int] = {}
        self._until: dict[str, float] = {}

    def locked_for(self, ip: str) -> float:
        """返回还要锁定多少秒；未锁定返回 0。"""
        with self._lock:
            until = self._until.get(ip, 0.0)
            if until <= time.time():
                if until:
                    self._until.pop(ip, None)
                    self._fails.pop(ip, None)
                return 0.0
            return until - time.time()

    def fail(self, ip: str) -> None:
        time.sleep(self.FAIL_DELAY)
        with self._lock:
            n = self._fails.get(ip, 0) + 1
            self._fails[ip] = n
            if n >= self.MAX_FAILS:
                self._until[ip] = time.time() + self.LOCK_SECONDS
                self._fails[ip] = 0

    def success(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)
            self._until.pop(ip, None)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, ctx):
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)
        super().__init__(addr, handler)
        self.ctx = ctx

    def process_request(self, request, client_address):
        """限制同时处理的连接数；排队等待期间客户端断开也不影响服务。"""
        self._slots.acquire()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            self._slots.release()


# 基础安全响应头：页面只有内联脚本/样式，禁止其它来源加载与被嵌入框架。
_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; object-src 'none'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def _safe_file(folder: Path, target: Path) -> bool:
    """目标必须是共享目录内的普通文件，且本身不是符号链接（防指向目录外）。"""
    try:
        if target.is_symlink() or not target.is_file():
            return False
        return target.resolve().parent == Path(folder).resolve()
    except OSError:
        return False


class _Handler(BaseHTTPRequestHandler):
    server_version = "PMWorkbench"
    protocol_version = "HTTP/1.1"
    timeout = 60                      # 连接空闲超时，避免慢连接长期占着线程

    # ---------- 工具 ----------
    @property
    def ctx(self):
        return self.server.ctx

    def log_message(self, fmt, *args):
        pass                                  # 不往控制台刷访问日志

    def _token_ok(self) -> bool:
        # 常量时间比较 + Cookie 精确解析（子串判断会被同名后缀/前缀伪造绕过）
        qs = parse_qs(urlparse(self.path).query)
        supplied = qs.get("t", [""])[0]
        if supplied and secrets.compare_digest(supplied.encode(), self.ctx.token.encode()):
            return True
        for part in self.headers.get("Cookie", "").split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name == "pmws_t" and secrets.compare_digest(value.encode(), self.ctx.token.encode()):
                return True
        return False

    def _check(self, denied_page: bool = False) -> bool:
        """校验访问码。通过返回 True；未通过时已经回过响应，返回 False。

        连续失败会被限流：同一个来源地址锁定期间一律 429，不再接受尝试。
        """
        ip = self.client_address[0]
        wait = self.ctx.guard.locked_for(ip)
        if wait > 0:
            if denied_page:
                self._send(429, _PAGE_DENIED.encode("utf-8"), "text/html; charset=utf-8")
            else:
                self._json({"ok": False,
                            "error": f"访问码错误次数过多，请 {int(wait) + 1} 秒后重试"}, 429)
            return False
        if self._token_ok():
            self.ctx.guard.success(ip)
            return True
        self.ctx.guard.fail(ip)
        if denied_page:
            self._send(403, _PAGE_DENIED.encode("utf-8"), "text/html; charset=utf-8")
        else:
            self._json({"ok": False, "error": "访问码无效"}, 403)
        return False

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", _CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass                              # 客户端已经断开，不需要再报错

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _file_list(self, folder: Path) -> list[dict]:
        """手机端看到的发件箱清单（新→旧）。单个文件出错就跳过，不影响整页。"""
        items = []
        try:
            entries = list(folder.iterdir())
        except OSError:
            return items
        for p in entries:
            try:
                # 符号链接一律不列出：它可能指向共享目录外，下载时也会被拒绝
                if p.is_symlink() or not p.is_file() or p.name.endswith(".part"):
                    continue
                st = p.stat()
            except OSError:
                continue                      # 正在被删除 / 被占用：跳过这一个
            items.append({
                "name": p.name,
                "size": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M"),
                "url": "/download/" + quote(p.name),
                "_ts": st.st_mtime,
            })
        items.sort(key=lambda x: x["_ts"], reverse=True)
        for it in items:
            it.pop("_ts", None)
        return items

    # ---------- 路由 ----------
    def do_GET(self):
        path = unquote(urlparse(self.path).path)

        if path == "/":
            if not self._check(denied_page=True):
                return
            self._send(200, _PAGE.encode("utf-8"), "text/html; charset=utf-8",
                       {"Set-Cookie": f"pmws_t={self.ctx.token}; Path=/; HttpOnly; SameSite=Lax"})
            return

        if not self._check():
            return

        if path == "/api/list":
            self._json({"ok": True, "files": self._file_list(self.ctx.outbox)})
            return

        if path.startswith("/download/"):
            name = Path(path[len("/download/"):]).name      # 去掉路径，防目录穿越
            target = self.ctx.outbox / name
            # 符号链接 / 解析后不在发件箱内的文件一律拒绝，防读到目录外文件
            if not _safe_file(self.ctx.outbox, target):
                self._json({"ok": False, "error": "文件不存在"}, 404)
                return
            size = target.stat().st_size
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            try:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", _CSP)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Disposition",
                                 f"attachment; filename*=UTF-8''{quote(name)}")
                self.end_headers()
                with target.open("rb") as f:
                    while chunk := f.read(CHUNK):
                        self.wfile.write(chunk)
            except OSError:
                pass                          # 手机端中断下载，不需要报错
            return

        self._json({"ok": False, "error": "未知路径"}, 404)

    def do_POST(self):
        path = unquote(urlparse(self.path).path)
        if not self._check():
            return
        if path != "/upload":
            self._json({"ok": False, "error": "未知路径"}, 404)
            return

        raw_name = unquote(self.headers.get("X-Filename", ""))
        name = Path(raw_name).name                     # 只取文件名，不允许带目录
        if not name:
            self.ctx.add_failure(raw_name, "缺少文件名")
            self._json({"ok": False, "error": "缺少文件名"}, 400)
            return
        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len)
            if length < 0:
                raise ValueError
        except (TypeError, ValueError):
            self.ctx.add_failure(name, "缺少有效的文件长度")
            self._json({"ok": False, "error": "缺少有效的文件长度"}, 400)
            return
        if length > MAX_UPLOAD_BYTES:
            self.ctx.add_failure(name, "文件超过单个文件大小上限")
            self._json({"ok": False, "error": "文件超过单个文件大小上限（2 GB）"}, 413)
            return
        try:
            free = shutil.disk_usage(self.ctx.inbox).free
        except OSError:
            free = 0
        if free and length > max(0, free - UPLOAD_DISK_RESERVE):
            self.ctx.add_failure(name, "电脑磁盘剩余空间不足")
            self._json({"ok": False, "error": "电脑磁盘剩余空间不足，请清理后重试"}, 507)
            return

        # 先写临时文件，收齐了再改名：中途断开时残缺内容不会变成正式文件，
        # 界面上也就不会提示「新收到」。临时名必须每次都不同：并发上传同名文件时
        # 如果共用 "<目标>.part"，两次写入会交错，最终得到一个内容损坏的文件。
        # 收件箱本身若被换成符号链接，上传会落到共享目录外，直接拒绝
        try:
            inbox_ok = (not self.ctx.inbox.is_symlink()
                        and self.ctx.inbox.resolve().parent == self.ctx.base.resolve())
        except OSError:
            inbox_ok = False
        if not inbox_ok:
            self.ctx.add_failure(name, "收件箱目录异常")
            self._json({"ok": False, "error": "收件箱目录异常"}, 500)
            return
        remain = length
        tmp = self.ctx.inbox / f".upload-{uuid.uuid4().hex}.part"
        try:
            # O_EXCL 创建临时文件：同名预置符号链接时不会跟随写到目录外
            with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY), "wb") as f:
                while remain > 0:
                    chunk = self.rfile.read(min(CHUNK, remain))
                    if not chunk:
                        break                      # 连接断了
                    f.write(chunk)
                    remain -= len(chunk)
        except (OSError, ValueError):
            tmp.unlink(missing_ok=True)
            self.ctx.add_failure(name, "写入失败，请检查电脑磁盘空间")
            self._json({"ok": False, "error": "写入失败，请检查电脑磁盘空间"}, 500)
            return
        if remain > 0:
            tmp.unlink(missing_ok=True)
            self.ctx.add_failure(name, "上传中断，文件未保存")
            self._json({"ok": False, "error": "上传中断，文件未保存"}, 400)
            return

        # 用 O_EXCL 抢占目标文件名：两个同名上传各自占到一个不同的名字，
        # 不再依赖 exists() 的「先看后写」竞态。
        dest = None
        try:
            dest = self._reserve_name(name)
            tmp.replace(dest)
        except OSError:
            tmp.unlink(missing_ok=True)
            if dest is not None:
                try:
                    dest.unlink(missing_ok=True)
                except OSError:
                    pass
            self.ctx.add_failure(name, "写入失败，请检查电脑磁盘空间")
            self._json({"ok": False, "error": "写入失败，请检查电脑磁盘空间"}, 500)
            return

        actual = dest.stat().st_size
        if actual != length:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            self.ctx.add_failure(name, "收到的文件不完整，已丢弃")
            self._json({"ok": False, "error": "收到的文件不完整，已丢弃"}, 500)
            return
        self._json({"ok": True, "name": dest.name, "size": actual})

    def _reserve_name(self, name: str) -> Path:
        """在收件箱里以「不存在才创建」的方式占住一个不重名的文件，返回其路径。

        占位文件是 0 字节，调用方随后用 replace 覆盖它；并发上传同名文件时，
        每个请求都会占到一个不同的名字（报告.pdf、报告 (1).pdf……）。
        """
        stem, suffix = Path(name).stem, Path(name).suffix
        counter = 0
        while counter < 10000:
            candidate = self.ctx.inbox / (name if counter == 0 else f"{stem} ({counter}){suffix}")
            try:
                fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                counter += 1
                continue
            os.close(fd)
            return candidate
        raise OSError("同名文件过多")


class _SendCancelled(Exception):
    """内部用：发送被用户取消（不是错误，不向外抛）。"""


class LanShare:
    """一台电脑上的互传服务，随对话框开关。"""

    def __init__(self, root: Path):
        self.base = Path(root) / "文件互传"
        self.inbox = self.base / INBOX
        self.outbox = self.base / OUTBOX
        self.token = ""
        self.port = 0
        self.ip = ""
        self.binds: list[str] = []          # 实际监听的地址（不含 0.0.0.0）
        self.guard = AuthGuard()
        self._httpd: list[_Server] = []
        self._thread: list[threading.Thread] = []
        self._fail_lock = threading.Lock()
        self._failures: list[dict] = []     # 手机上传失败的记录（界面轮询取走）

    # ---------- 手机上传失败 ----------
    def add_failure(self, name: str, reason: str) -> None:
        """记下手机上失败的上传。

        失败只发生在服务端（手机上可能已切走或页面已关），电脑端必须能提示，
        否则用户以为文件传上来了。由界面线程轮询 take_failures() 取走并展示。
        """
        with self._fail_lock:
            self._failures.append({"name": name or "未命名文件", "reason": reason})
            del self._failures[:-20]        # 只留最近 20 条，避免长期运行越积越多

    def take_failures(self) -> list[dict]:
        """取出并清空失败记录（每次轮询取一次，不重复提示）。"""
        with self._fail_lock:
            out, self._failures = self._failures, []
        return out

    # ---------- 生命周期 ----------
    @property
    def running(self) -> bool:
        return bool(self._httpd)

    def start(self, bind_ips: list[str] | None = None) -> str:
        """启动服务并返回手机可访问的地址（含访问码）。

        bind_ips：监听哪些网卡。默认是「主局域网地址 + 本机回环」，不绑全部网卡
        （0.0.0.0 会把虚拟网卡、VPN 等手机根本连不上的接口也暴露出去）。
        只传 ["127.0.0.1"] 则仅本机可访问。
        """
        if self.running:
            return self.url()
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.outbox.mkdir(parents=True, exist_ok=True)
        self._clean_partials()
        self.token = new_token()
        if bind_ips is None:
            ips = [lan_addresses()[0], "127.0.0.1"]
        else:
            ips = [str(x).strip() for x in bind_ips if str(x).strip()]
        binds = list(dict.fromkeys(ips))
        if not binds:
            raise ValueError("至少指定一个监听地址")
        # 先在局部变量里建齐全部服务器，任一步失败都回滚已建的，
        # 避免 running 状态与实际监听不一致、端口被半启动的服务占着。
        servers: list[_Server] = []
        threads: list[threading.Thread] = []
        started: list[_Server] = []
        try:
            port = _free_port(binds)
            for ip in binds:
                srv = _Server((ip, port), _Handler, self)
                servers.append(srv)
                threads.append(threading.Thread(
                    target=srv.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True))
            for srv, t in zip(servers, threads):
                t.start()
                started.append(srv)
        except BaseException:
            for srv in servers:
                try:
                    if srv in started:
                        srv.shutdown()        # 未启动 serve_forever 的不能 shutdown，会死等
                    srv.server_close()
                except OSError:
                    pass
            self._httpd, self._thread = [], []
            self.binds, self.ip, self.port = [], "", 0
            raise
        self.binds = binds
        self.ip = next((x for x in binds if not x.startswith("127.")), binds[0])
        self.port = port
        self._httpd, self._thread = servers, threads
        return self.url()

    def _clean_partials(self) -> None:
        """清掉上次没传完留下的 .part 临时文件（不完整的内容不应当成文件）。"""
        try:
            for p in self.inbox.iterdir():
                # unlink 只删链接本身、不跟随，符号链接形式的 .part 也一并清掉
                if (p.is_symlink() or p.is_file()) and p.name.endswith(".part"):
                    p.unlink(missing_ok=True)
        except OSError:
            pass

    def stop(self) -> None:
        for srv in self._httpd:
            try:
                srv.shutdown()
                srv.server_close()
            except OSError:
                pass
        self._httpd = []
        self._thread = []

    def url(self) -> str:
        return f"http://{self.ip}:{self.port}/?t={self.token}" if self.running else ""

    # ---------- 文件 ----------
    def incoming(self) -> list[dict]:
        return self._list(self.inbox)

    def outgoing(self) -> list[dict]:
        return self._list(self.outbox)

    @staticmethod
    def _list(folder: Path) -> list[dict]:
        """目录里的文件清单（新→旧）。

        一次遍历就取全 mtime 与大小：原来先 sorted(iterdir, key=stat) 再逐个 stat，
        同一个文件要 stat 两遍，中途被删 / 被占用就抛 OSError，整张列表都刷不出来。
        现在单个文件出错就跳过它，其余照常显示。
        """
        items = []
        try:
            entries = list(folder.iterdir())
        except OSError:
            return items
        for p in entries:
            try:
                if p.is_symlink() or not p.is_file() or p.name.endswith(".part"):
                    continue                  # 符号链接不列出，防指向共享目录外
                st = p.stat()
            except OSError:
                continue
            items.append({"name": p.name, "size": st.st_size,
                          "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M"),
                          "path": p, "_ts": st.st_mtime})
        items.sort(key=lambda x: x["_ts"], reverse=True)
        for it in items:
            it.pop("_ts", None)
        return items

    def send(self, srcs: list[Path], progress=None, cancelled=None) -> list[Path]:
        """把电脑上的文件放进发件箱，手机上就能看到并下载。

        本函数会在后台线程里跑（大文件拷贝要几十秒，放在界面线程窗口就冻住了）：
        progress(已完成字节, 总字节, 当前文件名)；cancelled() 为真时尽快收手。
        拷到一半取消 / 失败的文件用 .part 临时文件写，收齐了才改名，
        所以手机上不会出现半个文件。
        """
        self.outbox.mkdir(parents=True, exist_ok=True)
        if self.outbox.is_symlink():
            raise OSError("发件箱目录异常（符号链接）")
        files = [Path(s) for s in srcs]
        sizes: list[int] = []
        total = 0
        for src in files:
            try:
                # 符号链接源文件不发送，避免把链接指向的目录外内容带进共享区
                n = src.stat().st_size if src.is_file() and not src.is_symlink() else 0
            except OSError:
                n = 0
            sizes.append(n)
            total += n
        done = 0
        out: list[Path] = []
        for src, _size in zip(files, sizes):
            if cancelled is not None and cancelled():
                return out
            try:
                if src.is_symlink() or not src.is_file():
                    continue
            except OSError:
                continue
            dest = self.outbox / src.name
            counter = 1
            # 断链的符号链接 exists() 为 False，也要算占用，否则 replace 会顶掉它
            while dest.exists() or dest.is_symlink():
                dest = self.outbox / f"{src.stem} ({counter}){src.suffix}"
                counter += 1
            tmp = self.outbox / f".send-{uuid.uuid4().hex}.part"
            try:
                # O_EXCL 建临时文件，预置同名符号链接时不跟随写到目录外
                with src.open("rb") as fsrc, \
                        os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY), "wb") as fdst:
                    while True:
                        if cancelled is not None and cancelled():
                            raise _SendCancelled
                        chunk = fsrc.read(CHUNK)
                        if not chunk:
                            break
                        fdst.write(chunk)
                        done += len(chunk)
                        if progress:
                            progress(min(done, total), total, src.name)
                tmp.replace(dest)
                try:
                    shutil.copystat(src, dest)      # 保留原文件的修改时间，与原来 copy2 的行为一致
                except OSError:
                    pass
            except _SendCancelled:
                tmp.unlink(missing_ok=True)
                return out
            except OSError:
                tmp.unlink(missing_ok=True)
                raise
            out.append(dest)
        if progress:
            progress(total, total, "")
        return out


# ---------- 手机端页面 ----------
_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>PMWorkbench 文件互传</title>
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;padding:0 16px 32px;background:#f3f3f3;color:#1b1b1f;
  font:15px/1.5 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
header{padding:20px 0 12px}
h1{margin:0;font-size:18px;font-weight:600}
p.sub{margin:4px 0 0;color:#5c5c66;font-size:13px}
.card{background:#fff;border-radius:10px;padding:16px;margin-bottom:14px;
  box-shadow:0 1px 2px rgba(0,0,0,.04)}
button{font:inherit;border:none;border-radius:8px;padding:12px 16px;
  background:#0067c0;color:#fff;width:100%;font-weight:600}
button:active{background:#005a9e}
button.ghost{background:#e8f1fb;color:#0067c0;font-weight:500}
ul{list-style:none;margin:0;padding:0}
li{display:flex;align-items:center;gap:10px;padding:11px 0;
  border-bottom:1px solid #f0f0f4}
li:last-child{border-bottom:none}
.name{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.meta{color:#8a8a94;font-size:12px}
a.dl{flex:0 0 auto;color:#0067c0;text-decoration:none;font-size:14px;
  padding:6px 12px;background:#e8f1fb;border-radius:6px}
.empty{color:#8a8a94;font-size:13px;padding:8px 0}
.bar{height:6px;background:#e5e5ea;border-radius:3px;overflow:hidden;margin-top:10px;display:none}
.bar>i{display:block;height:100%;width:0;background:#0067c0;transition:width .2s}
.state{font-size:13px;color:#5c5c66;margin-top:8px;display:none;line-height:1.5}
.state.ok{color:#0b7a3b;font-weight:600}
.state.bad{color:#b3261e}
</style>
</head>
<body>
<header>
  <h1>文件互传</h1>
  <p class="sub">与电脑上的 PMWorkbench 之间传输文件</p>
</header>

<div class="card">
  <input type="file" id="pick" multiple hidden>
  <button id="btn">选择文件上传到电脑</button>
  <div class="bar" id="bar"><i></i></div>
  <div class="state" id="state"></div>
</div>

<div class="card">
  <p class="sub" style="margin:0 0 6px">电脑发来的文件</p>
  <ul id="list"><li class="empty">暂无文件</li></ul>
</div>

<script>
const pick=document.getElementById('pick'),btn=document.getElementById('btn');
const bar=document.getElementById('bar'),fill=bar.querySelector('i');
const state=document.getElementById('state'),list=document.getElementById('list');

function human(n){return n>1048576?(n/1048576).toFixed(1)+' MB':n>1024?(n/1024).toFixed(0)+' KB':n+' B'}
function esc(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}

btn.onclick=()=>pick.click();
pick.onchange=()=>{ if(pick.files.length) upload([...pick.files]); pick.value=''; };

function upload(files){
  let i=0, okCount=0; const fails=[]; const total=files.length;
  const finish=()=>{
    bar.style.display='none';
    btn.disabled=false; btn.textContent='选择文件上传到电脑';
    state.style.display='block';
    if(fails.length){
      state.className='state bad';
      state.textContent=`${okCount} 个成功，${fails.length} 个失败：${fails.join('；')}`;
    }else{
      state.className='state ok';
      state.textContent=`已上传 ${okCount} 个文件到电脑`;
    }
    fill.style.width='0';
    load();
  };
  const next=()=>{
    if(i>=total){ finish(); return; }
    const f=files[i++];
    btn.disabled=true; btn.textContent=`上传中 ${i}/${total}`;
    bar.style.display='block'; state.style.display='block';
    state.className='state';
    state.textContent=`正在上传 ${f.name}（${human(f.size)}）`;
    fill.style.width='0';
    const xhr=new XMLHttpRequest();
    xhr.open('POST','/upload');
    xhr.setRequestHeader('X-Filename',encodeURIComponent(f.name));
    xhr.setRequestHeader('Content-Type','application/octet-stream');
    xhr.upload.onprogress=e=>{ if(e.lengthComputable) fill.style.width=(e.loaded/e.total*100)+'%'; };
    xhr.onload=()=>{
      let ok=false, err='';
      try{ const d=JSON.parse(xhr.responseText); ok=!!d.ok; err=d.error||''; }
      catch(_){ err='服务器无响应'; }
      if(ok) okCount++; else fails.push(f.name+(err?`（${err}）`:''));
      next();
    };
    xhr.onerror=()=>{ fails.push(`${f.name}（网络中断）`); next(); };
    xhr.send(f);
  };
  next();
}

function load(){
  fetch('/api/list').then(r=>r.json()).then(d=>{
    if(!d.ok||!d.files.length){ list.innerHTML='<li class="empty">暂无文件</li>'; return; }
    list.innerHTML=d.files.map(f=>`<li><div class="name">${esc(f.name)}</div>
      <div class="meta">${human(f.size)} · ${esc(f.mtime)}</div>
      <a class="dl" href="${esc(f.url)}">下载</a></li>`).join('');
  }).catch(()=>{});
}
load(); setInterval(load,3000);
</script>
</body>
</html>
"""

_PAGE_DENIED = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>无法访问</title></head>
<body style="font:15px -apple-system,'PingFang SC',sans-serif;padding:40px 24px;color:#1b1b1f">
<h2 style="font-size:17px">访问码无效</h2>
<p style="color:#5c5c66;font-size:14px;line-height:1.6">
请重新扫描电脑上 PMWorkbench 显示的二维码。<br>
如果二维码已刷新，旧链接会失效。</p>
</body></html>"""
