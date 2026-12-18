"""启动前检查：运行环境记录的依赖清单与当前 requirements.txt 是否一致。

用法：
  python check_env.py <requirements.txt> <记录文件> [--done]
    不带 --done：一致返回 0，不一致返回 1（启动脚本据此补装依赖）。
    带 --done：把当前依赖清单的指纹写入记录文件，返回 0（写失败返回 1）。
  python check_env.py --probe
    逐个 import 关键依赖包，全部可用返回 0；有包缺失/损坏返回 1 并逐个列出
    包名与原因（启动脚本据此强制重装）。只看指纹发现不了「包文件被杀毒软件
    删掉一半」这类损坏，所以要真 import 一次。
  python check_env.py --probe-cached <requirements.txt> <缓存文件>
    带缓存的探活：上次探活成功后，把「依赖清单指纹 + Python 版本 +
    环境目录关键文件的时间戳/大小」签名写入缓存文件；签名没变且缓存未过期
    （7 天）时直接返回 0，不再逐个 import（每次启动省约 1 秒）。签名变化、
    缓存过期或缓存不存在时做完整探活，成功才写缓存，失败删缓存并返回 1
    （失败不缓存，下次启动还会再查、再尝试修复，不会把损坏状态记成正常）。
  python check_env.py            （无参数 / -h / --help：打印本用法，返回 0）
"""

import hashlib
import importlib
import os
import sys
import sysconfig
import time
from pathlib import Path

USAGE = __doc__.strip()

#: 探活要 import 的关键包（与 requirements.txt 对应；PySide6 探到 QtWidgets，
#: 只 import 顶层包发现不了 Qt 原生库缺失）。
PROBE_MODULES = (
    "PySide6.QtWidgets",
    "openpyxl",
    "numpy",
    "scipy",
    "requests",
    "qrcode",
)

#: 探活缓存有效期（秒）。签名覆盖不到的损坏（文件内容被改但大小/时间戳没变）
#: 最多被掩盖这么久，过期后必做一次完整探活。
PROBE_CACHE_TTL = 7 * 24 * 3600


def fingerprint(req: Path) -> str | None:
    """依赖清单的指纹；文件缺失或读不出来时返回 None。

    启动脚本把「返回 1」当成依赖变了并重装。清单文件缺失（被删、被杀毒软件锁住、
    路径临时不可访问）不是「依赖变了」，这里按「无法判断、保持现状」处理，
    避免每次启动都重装一遍依赖。
    """
    try:
        return hashlib.md5(req.read_bytes()).hexdigest()
    except OSError:
        return None


def probe(modules=PROBE_MODULES) -> list[str]:
    """逐个 import 关键包，返回失败的「包名（原因）」列表；全部可用返回空列表。"""
    failed = []
    for name in modules:
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001 缺包、DLL 损坏、版本冲突都要报出来
            failed.append(f"{name}（{type(exc).__name__}: {exc}）")
    return failed


def _stat_sig(path: Path) -> str:
    """单个文件/目录的签名片段：不存在、大小、修改时间（纳秒）。

    只 stat 不读内容，很便宜；文件被删、被替换、被重装都会改变签名。
    """
    try:
        st = path.stat()
    except OSError:
        return f"{path.name}:missing"
    return f"{path.name}:{st.st_size}:{st.st_mtime_ns}"


def env_signature(req: Path) -> str:
    """当前运行环境的便宜签名：不 import 任何重包，只 stat 关键文件。

    覆盖：依赖清单指纹、Python 版本与解释器文件、pyvenv.cfg、site-packages
    目录，以及每个关键包的目录、__init__ 和顶层条目（扩展模块 .pyd/.so、
    Qt/bin 等子目录都在顶层条目里，删文件会改变所在目录的时间戳）。
    """
    parts = [
        fingerprint(req) or "req-unreadable",
        ".".join(str(v) for v in sys.version_info[:3]),
        _stat_sig(Path(sys.executable)),
        _stat_sig(Path(sys.prefix) / "pyvenv.cfg"),
    ]
    purelib = Path(sysconfig.get_paths()["purelib"])
    parts.append(_stat_sig(purelib))
    for module in PROBE_MODULES:
        top = module.split(".")[0]
        pkg = purelib / top
        parts.append(_stat_sig(pkg))
        parts.append(_stat_sig(pkg / "__init__.py"))
        try:
            entries = sorted(os.scandir(pkg), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if entry.name == "__pycache__":
                continue          # 字节码缓存每次运行都可能变，不能进签名
            try:
                st = entry.stat()
                parts.append(f"{top}/{entry.name}:{st.st_size}:{st.st_mtime_ns}")
            except OSError:
                parts.append(f"{top}/{entry.name}:missing")
    return hashlib.md5("\n".join(parts).encode("utf-8")).hexdigest()


def _read_probe_cache(cache: Path) -> tuple[float, str] | None:
    """读探活缓存（第一行写入时间、第二行签名）；读不出/格式不对返回 None。"""
    try:
        lines = cache.read_text(encoding="utf-8").splitlines()
        return float(lines[0]), lines[1].strip()
    except (OSError, ValueError, IndexError):
        return None


def probe_cached(req: Path, cache: Path, now: float | None = None) -> int:
    """带缓存探活：签名未变且缓存未过期直接通过，否则完整探活并更新缓存。"""
    signature = env_signature(req)
    cached = _read_probe_cache(cache)
    if cached is not None:
        written_at, cached_signature = cached
        age = (time.time() if now is None else now) - written_at
        if cached_signature == signature and -300 <= age <= PROBE_CACHE_TTL:  # 容忍时钟小幅回拨
            return 0
    failed = probe()
    if failed:
        # 失败绝不缓存：删掉旧缓存，修好之前每次启动都会复查并尝试重装。
        try:
            cache.unlink(missing_ok=True)
        except OSError:
            pass
        _report_probe_failure(failed)
        return 1
    _write_stamp(cache, f"{int(time.time() if now is None else now)}\n{signature}\n")
    return 0


def _report_probe_failure(failed: list[str]) -> None:
    print("以下依赖包缺失或损坏，软件暂时无法启动：", file=sys.stderr)
    for item in failed:
        print(f"  - {item}", file=sys.stderr)
    print("启动脚本会自动重新安装依赖；如果反复出现，请删除安装目录下的 "
          "_env 文件夹后重新运行 Start.bat（会自动重建，不影响数据目录），"
          "并确认杀毒软件没有隔离本目录里的文件。", file=sys.stderr)


def _write_stamp(stamp: Path, text: str) -> bool:
    """原子写记录文件：先写临时文件再替换，中途断电/被杀也不会留下半截指纹。"""
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        tmp = stamp.with_name(stamp.name + ".tmp")
        tmp.write_text(text)
        tmp.replace(stamp)
        return True
    except OSError as exc:
        print(f"写入依赖记录失败：{stamp}（{exc}）", file=sys.stderr)
        return False


def main(argv: list[str]) -> int:
    args = argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(USAGE)
        return 0
    if args[0] == "--probe":
        failed = probe()
        if failed:
            _report_probe_failure(failed)
            return 1
        print("依赖包检查通过：" + "、".join(PROBE_MODULES))
        return 0
    if args[0] == "--probe-cached":
        if len(args) != 3:
            print(USAGE, file=sys.stderr)
            return 2
        return probe_cached(Path(args[1]), Path(args[2]))
    if len(args) < 2 or any(a not in ("--done",) for a in args[2:]):
        print(USAGE, file=sys.stderr)
        return 2
    req, stamp = Path(args[0]), Path(args[1])
    current_fp = fingerprint(req)
    if "--done" in args[2:]:
        if current_fp is None:
            return 0                       # 清单读不出来：不写记录，下次仍按「无法判断」处理
        return 0 if _write_stamp(stamp, current_fp) else 1
    try:
        current = stamp.read_text().strip()
    except OSError:
        current = ""
    if current_fp is None:
        return 0
    return 0 if current == current_fp else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
