"""检查更新与下载（O11 + GitHub 发行版）。

两种更新源：
1. GitHub Releases（推荐）——设置里填 `owner/repo`，从
   https://api.github.com/repos/{repo}/releases/latest 读取 tag、说明和 zip 附件；
2. 自定义清单——数据目录「更新源.txt」第一行写一个返回 JSON 的 https 地址：
   {"version": "1.1.6", "url": "https://.../PMWorkbench_v1.1.6.zip",
    "notes": "本次更新内容", "sha256": "<安装包的 SHA256，可选>"}
   清单 assets 里也可各自带 sha256 / digest（"sha256:<hex>"）；有合法哈希时
   下载会边下边算并比对，不一致直接拒绝。GitHub 附件的 digest 同理自动带上。
   「更新源.txt」第一行如果直接写 `owner/repo` 或 github 仓库地址，也按 GitHub 处理。

软件不主动联网：只有用户点「检查更新」才会请求；下载只在用户点「下载并升级」后发生。
版本从 v1.0.0 起采用语义化版本（主.次.修订）；同时兼容旧包的「日期+字母」写法。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

SOURCE_FILE = "更新源.txt"
GITHUB_API = "https://api.github.com/repos/{repo}/releases/latest"
# 更新固定从开发者仓库拉取；设置界面不提供修改入口，避免用户误填后从别处升级。
DEFAULT_REPO = "NoahWorks/PMWorkbench"
USER_AGENT = "PMWorkbench-update-check"
MAX_DOWNLOAD = 200 * 1024 * 1024          # 200MB 上限，防止被指向大文件拖死


# ---------------------------------------------------------------- 版本

def version_key(text: str) -> tuple[int, ...]:
    """把 v1.2.3 / 1213k 之类转成可比较的整数元组。

    语义化版本按「主.次.修订」拆成三元组；旧版「日期+字母」按 (日期, 字母序号)
    两元组。两者只在各自规则内比较，更新源升级到语义化版本后自然统一。
    """
    raw = str(text or "").strip().lstrip("vV")
    if not raw:
        return (0,)
    if "." in raw:
        parts = re.findall(r"\d+", raw)
        while len(parts) < 3:
            parts.append("0")
        return tuple(int(p) for p in parts[:3])
    m = re.search(r"(\d+)\s*([a-zA-Z]?)", raw)
    if not m:
        return (0,)
    letter = (m.group(2) or "").lower()
    return (int(m.group(1)), ord(letter) if letter else 0)


def is_newer(remote: str, current: str) -> bool:
    return version_key(remote) > version_key(current)


def _require_https(url: str, what: str = "更新地址") -> str:
    """更新链路只允许 https：明文 http 可被中间人替换成任意安装包。"""
    parts = urllib.parse.urlparse(str(url or "").strip())
    if parts.scheme.lower() != "https" or not parts.netloc:
        raise ValueError(f"{what}必须是 https:// 开头")
    return str(url).strip()


def _is_https(url: str) -> bool:
    parts = urllib.parse.urlparse(str(url or "").strip())
    return parts.scheme.lower() == "https" and bool(parts.netloc)


def _normalize_sha256(value) -> str:
    """把 "sha256:<hex>" / 裸 hex 规范成小写 64 位 hex；格式非法返回空串（当无哈希）。

    GitHub API 的 asset digest、清单的 sha256/digest 都走这里：大小写、前缀
    不统一，长度不对或含非 hex 字符的一律丢弃，避免拿坏哈希去误杀正常包。
    """
    text = str(value or "").strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:"):].strip()
    return text if re.fullmatch(r"[0-9a-f]{64}", text) else ""


def _expected_sha256(value) -> str:
    """download/verify_package 的可选哈希参数：没传返回空串，传了但格式非法直接报错。

    与 asset 里的哈希不同——调用方显式要求校验却给了坏哈希时静默跳过校验
    更危险，宁可让界面把错误报出来。
    """
    if value is None or not str(value).strip():
        return ""
    digest = _normalize_sha256(value)
    if not digest:
        raise ValueError("SHA256 校验值格式无效（应为 64 位十六进制，可带 sha256: 前缀）")
    return digest


def _with_digest(asset: dict, digest: str) -> dict:
    """给 asset 统一带上 sha256（裸 hex）与 digest（sha256:<hex>）；无哈希则两键都不留。"""
    if digest:
        asset["sha256"] = digest
        asset["digest"] = f"sha256:{digest}"
    else:
        asset.pop("sha256", None)
        asset.pop("digest", None)
    return asset


# ---------------------------------------------------------------- 更新源

def source_url(root: Path) -> str:
    """读「更新源.txt」里的第一行；没有配置时返回空串。"""
    path = Path(root) / SOURCE_FILE
    try:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return line
    except OSError:
        return ""
    return ""


def parse_repo(text: str) -> str:
    """把 `owner/repo`、github 地址或 git 地址规范成 `owner/repo`；识别不了返回空串。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    m = re.search(r"github\.com[/:]+([\w.-]+)/([\w.-]+?)(?:\.git)?(?:[/#?].*)?$", raw, re.I)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    m = re.fullmatch(r"([\w.-]+)/([\w.-]+)", raw)
    if m and m.group(1).lower() not in ("http", "https"):
        return f"{m.group(1)}/{m.group(2)}"
    return ""


def github_latest(repo: str, timeout: float = 10.0) -> dict:
    """读 GitHub 最新 Release，返回统一结构；没有 Release 或仓库不存在时抛 ValueError。"""
    repo = parse_repo(repo)
    if not repo:
        raise ValueError("GitHub 仓库格式应为 owner/repo")
    req = urllib.request.Request(
        GITHUB_API.format(repo=repo),
        headers={"User-Agent": USER_AGENT,
                 "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:   # noqa: S310 仅 https
            _require_https(resp.geturl(), "GitHub 响应地址")   # 重定向后仍须 https
            data = json.loads(resp.read(512 * 1024).decode("utf-8-sig", "replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise ValueError(f"仓库 {repo} 不存在，或还没有发布 Release") from exc
        if exc.code in (403, 429):
            # 匿名 API 有每小时 60 次的限制（多人共用出口 IP 时容易撞上），
            # 退回网页版：从 releases/latest 的跳转地址拿 tag，再抓附件列表。
            return _github_latest_html(repo, timeout)
        raise ValueError(f"GitHub 返回 HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"连不上 GitHub：{exc.reason}") from exc
    if not isinstance(data, dict):
        raise ValueError("GitHub 返回格式异常")
    version = str(data.get("tag_name") or data.get("name") or "").strip()
    version = version.lstrip("vV")
    if not version:
        raise ValueError("最新 Release 没有版本号（tag_name）")
    assets = []
    for a in data.get("assets") or []:
        if not isinstance(a, dict):
            continue
        url = str(a.get("browser_download_url") or "")
        name = str(a.get("name") or "")
        if _is_https(url) and name.lower().endswith(".zip"):
            # API 的 digest 形如 "sha256:<hex>"，规范化后带上供下载校验；
            # 老 Release 没有或格式异常时不带，下载保持无校验的旧行为。
            digest = _normalize_sha256(a.get("digest")) or _normalize_sha256(a.get("sha256"))
            assets.append(_with_digest(
                {"name": name, "url": url, "size": int(a.get("size") or 0)}, digest))
    return {"version": version, "notes": str(data.get("body") or "").strip(),
            "page": str(data.get("html_url") or ""), "assets": assets,
            "source": "github", "repo": repo}


def _github_latest_html(repo: str, timeout: float = 10.0) -> dict:
    """API 被限流时的兜底：只读网页，不登录、不需要令牌。"""
    req = urllib.request.Request(f"https://github.com/{repo}/releases/latest",
                                 headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:   # noqa: S310 仅 https
            final = _require_https(resp.geturl(), "GitHub 响应地址")
    except urllib.error.URLError as exc:
        raise ValueError(f"连不上 GitHub：{exc.reason}") from exc
    m = re.search(r"/releases/tag/([^/?#]+)", final)
    if not m:
        raise ValueError(f"仓库 {repo} 还没有发布 Release")
    tag = urllib.parse.unquote(m.group(1))
    version = tag.lstrip("vV")
    page = f"https://github.com/{repo}/releases/tag/{tag}"
    assets = []
    try:
        areq = urllib.request.Request(
            f"https://github.com/{repo}/releases/expanded_assets/{tag}",
            headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(areq, timeout=timeout) as resp:  # noqa: S310
            _require_https(resp.geturl(), "GitHub 响应地址")
            html = resp.read(512 * 1024).decode("utf-8", "replace")
    except (urllib.error.URLError, ValueError):
        html = ""
    seen = set()
    for href in re.findall(r'href="([^"]+/releases/download/[^"]+)"', html):
        path = urllib.parse.urlparse(href).path
        if not path.lower().endswith(".zip"):
            continue
        name = urllib.parse.unquote(path.rsplit("/", 1)[-1])
        if name in seen:
            continue
        # 只接受 https 绝对地址或站内相对路径；http / 协议相对地址一律丢弃
        if _is_https(href):
            url = href
        elif href.startswith("/") and not href.startswith("//"):
            url = "https://github.com" + href
        else:
            continue
        seen.add(name)
        assets.append({"name": name, "url": url, "size": 0})
    return {"version": version, "notes": "", "page": page, "assets": assets,
            "source": "github-html", "repo": repo}


def pick_asset(info: dict) -> dict | None:
    """优先挑名字里带当前版本号的 zip，否则取第一个 zip。"""
    assets = info.get("assets") or []
    if not assets:
        return None
    version = str(info.get("version") or "")
    for a in assets:
        if version and version in a["name"] and a["name"].lower().endswith(".zip"):
            return a
    for a in assets:
        if a["name"].lower().endswith(".zip"):
            return a
    return None


def fetch_manifest(url: str, timeout: float = 8.0) -> dict:
    """读取自定义更新清单并做最小校验；URL 必须是 https（重定向后亦然）。"""
    url = _require_https(url, "更新源地址")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:   # noqa: S310 仅 https
            _require_https(resp.geturl(), "更新源响应地址")
            raw = resp.read(256 * 1024).decode("utf-8-sig", errors="replace")
    except urllib.error.URLError as exc:
        raise ValueError(f"连不上更新源：{exc.reason}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"更新源返回的不是有效 JSON：{exc}") from exc
    if not isinstance(data, dict) or not str(data.get("version", "")).strip():
        raise ValueError("更新源 JSON 缺少 version 字段")
    # 清单里声明的下载地址同样只允许 https
    if data.get("url"):
        _require_https(str(data["url"]), "清单下载地址")
    # 顶层 sha256/digest 规范化后保留（非法格式丢弃当无），界面可直接取用
    top_digest = _normalize_sha256(data.get("sha256")) or _normalize_sha256(data.get("digest"))
    _with_digest(data, top_digest)
    assets = [dict(a) for a in data.get("assets") or []
              if isinstance(a, dict) and _is_https(str(a.get("url") or ""))]
    top_url = str(data.get("url") or "")
    for a in assets:
        digest = _normalize_sha256(a.get("sha256")) or _normalize_sha256(a.get("digest"))
        if not digest and top_digest and (
                (top_url and str(a.get("url") or "") == top_url)
                or (not top_url and len(assets) == 1)):
            # 顶层哈希无歧义地对应这个 asset（同址，或清单里只有一个 asset）
            # 时下沉到 asset，界面只看 pick_asset 的结果也能拿到校验值；
            # 多个 asset 又对不上地址时不乱套，避免拿错哈希误杀。
            digest = top_digest
        _with_digest(a, digest)
    data["assets"] = assets
    data.setdefault("source", "manifest")
    return data


# ---------------------------------------------------------------- 下载

def check(root: Path, repo_or_url: str = "", current: str = "") -> dict:
    """统一入口：默认走开发者仓库 Release，其它来源只在开发调试时显式传入。

    不新于当前版本的更新不提供可下载附件（防降级），但仍返回版本信息，
    界面据此提示「已是最新版本」，不改变原有调用语义。
    """
    raw = str(repo_or_url or "").strip()
    if not raw:
        raw = DEFAULT_REPO
    repo = parse_repo(raw)
    if repo:
        info = github_latest(repo)
    elif re.match(r"^https?://", raw, re.I):
        info = fetch_manifest(raw)          # http 会在 fetch_manifest 里被拒绝
    else:
        raise ValueError(f"更新源无效：{raw}")
    if not current:
        from .app_version import __version__ as current
    if not is_newer(str(info.get("version") or ""), current):
        info = {**info, "assets": [], "up_to_date": True}
    return info


def download(url: str, dest: Path, timeout: float = 30.0,
             progress=None, cancelled=None, version: str = "",
             sha256: str | None = None) -> Path:
    """流式下载到 dest（随机名临时文件，完成后再改名）；返回最终路径。

    progress(done, total, text) 用于界面进度；cancelled() 为 True 时尽快退出。
    version 为待下载版本（不传则尝试从 dest 文件名解析）；能确定版本且
    不新于当前版本时拒绝下载，防降级。无法确定版本时不拦截（保持旧语义）。
    sha256 为可选的期望哈希（裸 hex 或 "sha256:<hex>"，一般取
    pick_asset(info).get("sha256")）：边下边算，下完比对，不一致删临时文件
    并抛 ValueError、不覆盖 dest。不传则不校验（保持旧行为）。
    """
    url = _require_https(url, "下载地址")
    expected = _expected_sha256(sha256)   # 格式非法在联网/落盘前就报错
    dest = Path(dest)
    if not version:
        m = re.search(r"[vV]?(\d+\.\d+(?:\.\d+)?)", dest.name)
        version = m.group(1) if m else ""
    if version:
        from .app_version import __version__ as current
        if not is_newer(version, current):
            raise ValueError(f"版本 {version} 不新于当前版本 {current}，已拒绝下载")
    dest.parent.mkdir(parents=True, exist_ok=True)
    # 随机临时名（同目录，保证 replace 原子）：固定 .part 名会被预置符号链接劫持
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=dest.name + ".", suffix=".part")
    tmp = Path(tmp_name)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:   # noqa: S310 仅 https
            _require_https(resp.geturl(), "下载响应地址")
            total = int(resp.headers.get("Content-Length") or 0)
            if total > MAX_DOWNLOAD:
                raise ValueError(f"安装包过大（{total // 1024 // 1024}MB），已拒绝下载")
            done = 0
            hasher = hashlib.sha256() if expected else None
            with os.fdopen(fd, "wb") as f:
                fd = -1
                while True:
                    if cancelled is not None and cancelled():
                        raise InterruptedError("已取消下载")
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    done += len(chunk)
                    if done > MAX_DOWNLOAD:
                        raise ValueError("下载超过 200MB 上限，已中止")
                    if hasher is not None:
                        hasher.update(chunk)
                    f.write(chunk)
                    if progress is not None:
                        progress(done, total, dest.name)
            if hasher is not None and hasher.hexdigest() != expected:
                # 走下面的 except 清理：删临时文件，dest 原文件不受影响
                raise ValueError("安装包校验失败：SHA256 不一致，"
                                 "文件可能已损坏或被篡改，已拒绝下载")
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    tmp.replace(dest)
    return dest


def verify_package(path: Path, sha256: str | None = None) -> None:
    """下载完后检查：是合法 zip，且根目录里能找到 main.py（防止把网页/错误页当安装包）。

    sha256 可选（裸 hex 或 "sha256:<hex>"）：传了就先流式算文件哈希比对，
    不一致抛 ValueError；不传保持原有检查。与 download 的校验互为兜底，
    界面传同一份 asset["sha256"] 即可。
    """
    expected = _expected_sha256(sha256)
    if expected:
        hasher = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(256 * 1024), b""):
                hasher.update(chunk)
        if hasher.hexdigest() != expected:
            raise ValueError("安装包校验失败：SHA256 不一致，"
                             "文件可能已损坏或被篡改，已拒绝安装")
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            bad = zf.testzip()
    except zipfile.BadZipFile as exc:
        raise ValueError("下载的文件不是有效的 zip 安装包") from exc
    if bad:
        raise ValueError(f"安装包损坏：{bad}")
    if not any(n == "main.py" or n.endswith("/main.py") for n in names):
        raise ValueError("安装包里没有 main.py，可能下错了文件")


__all__ = ["SOURCE_FILE", "source_url", "parse_repo", "github_latest", "pick_asset",
           "check", "fetch_manifest", "download", "verify_package",
           "version_key", "is_newer"]
