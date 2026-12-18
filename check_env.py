"""启动前检查：运行环境记录的依赖清单与当前 requirements.txt 是否一致。

用法：
  python check_env.py <requirements.txt> <记录文件> [--done]
    不带 --done：一致返回 0，不一致返回 1（启动脚本据此补装依赖）。
    带 --done：把当前依赖清单的指纹写入记录文件，返回 0（写失败返回 1）。
  python check_env.py --probe
    逐个 import 关键依赖包，全部可用返回 0；有包缺失/损坏返回 1 并列出包名
    （启动脚本据此强制重装）。只看指纹发现不了「包文件被杀毒软件删掉一半」
    这类损坏，所以启动时还要真 import 一次。
  python check_env.py            （无参数 / -h / --help：打印本用法，返回 0）
"""

import hashlib
import importlib
import sys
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
            print("以下依赖包无法使用：" + "；".join(failed), file=sys.stderr)
            return 1
        return 0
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
