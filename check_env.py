"""启动前检查：运行环境记录的依赖清单与当前 requirements.txt 是否一致。

用法：python check_env.py <requirements.txt> <记录文件> [--done]
  不带 --done：一致返回 0，不一致返回 1（启动脚本据此补装依赖）。
  带 --done：把当前依赖清单的指纹写入记录文件，返回 0。
"""

import hashlib
import sys
from pathlib import Path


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


def main(argv: list[str]) -> int:
    req, stamp = Path(argv[1]), Path(argv[2])
    current_fp = fingerprint(req)
    if "--done" in argv[3:]:
        if current_fp is None:
            return 0                       # 清单读不出来：不写记录，下次仍按「无法判断」处理
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(current_fp)
        return 0
    try:
        current = stamp.read_text().strip()
    except OSError:
        current = ""
    if current_fp is None:
        return 0
    return 0 if current == current_fp else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
