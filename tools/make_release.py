"""一条命令打发布包：按 Update.ps1 的清单打包 PMWorkbench_v<版本>.zip。

用法（在仓库根目录或任意目录均可）：
  python tools/make_release.py            打包到仓库根目录，打印 SHA256
  python tools/make_release.py --check    只校验完整性，不打包
  python tools/make_release.py --out D:\\releases   指定输出目录（或 .zip 路径）
  python tools/make_release.py --force    覆盖已存在的同名 zip

清单与 Update.ps1 的 $codeDirs/$codeFiles 保持一致（本脚本会解析 Update.ps1
核对，清单漂移时直接报错）。tests/、tools/、.github/、.git/、_env/、数据目录
等开发与运行文件永远不进发布包。版本号只读 projects_core/app_version.py 的
文本，不 import 任何重依赖。zip 内容与时间戳固定（用 BUILD_DATE），同一份
代码重复打包得到相同的 SHA256，方便核对。
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: 发布包清单：必须与 Update.ps1 的 $codeDirs / $codeFiles 一致（见 check_manifest_sync）。
CODE_DIRS = ("projects_core", "projects_ui", "assets", "docs")
CODE_FILES = ("main.py", "check_env.py", "Start.bat", "Update.bat",
              "Update.ps1", "requirements.txt", "README.md")

#: 打包时跳过的文件名/后缀（字节码、临时文件、系统杂文件、更新残留）。
SKIP_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini", "Update.bat.new",
              "probe.cache", "req.stamp"}
SKIP_SUFFIXES = (".pyc", ".pyo", ".tmp", ".log")

#: 绝不允许出现在发布包里的顶层目录（开发/运行文件）。
FORBIDDEN_TOP = {"tests", "tools", ".github", ".git", "_env", "dist"}


class ReleaseError(Exception):
    """打包校验失败（信息直接给维护者看）。"""


def read_version(root: Path = ROOT) -> tuple[str, str]:
    """从 app_version.py 文本读 (__version__, BUILD_DATE)，不 import 它。"""
    text = (root / "projects_core" / "app_version.py").read_text(encoding="utf-8")
    version = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.M)
    build = re.search(r'^BUILD_DATE\s*=\s*"(\d{4})-(\d{2})-(\d{2})"', text, re.M)
    if not version or not build:
        raise ReleaseError("projects_core/app_version.py 里找不到 __version__ 或 BUILD_DATE")
    return version.group(1), "-".join(build.groups())


def check_manifest_sync(root: Path = ROOT) -> None:
    """核对本脚本清单与 Update.ps1 的 $codeDirs/$codeFiles 是否一致，防漂移。"""
    text = (root / "Update.ps1").read_text(encoding="utf-8-sig")
    for var, expected in (("codeDirs", CODE_DIRS), ("codeFiles", CODE_FILES)):
        m = re.search(rf"\${var}\s*=\s*@\(([^)]*)\)", text)
        if not m:
            raise ReleaseError(f"Update.ps1 里找不到 ${var} 清单")
        actual = tuple(re.findall(r"'([^']+)'", m.group(1)))
        if actual != expected:
            raise ReleaseError(
                f"发布清单漂移：Update.ps1 的 ${var} 是 {actual}，"
                f"tools/make_release.py 里是 {expected}，请同步两处再打包")


def collect_files(root: Path = ROOT) -> list[Path]:
    """收集发布包文件（相对 root 的路径，已排序）；缺必需文件时报错。"""
    files: list[Path] = []
    for name in CODE_FILES:
        if not (root / name).is_file():
            raise ReleaseError(f"缺少必需文件：{name}")
        files.append(Path(name))
    for dirname in CODE_DIRS:
        base = root / dirname
        if not base.is_dir():
            raise ReleaseError(f"缺少必需目录：{dirname}")
        found = []
        for path in sorted(base.rglob("*")):
            rel = path.relative_to(root)
            if "__pycache__" in rel.parts or path.name in SKIP_NAMES:
                continue
            if path.suffix.lower() in SKIP_SUFFIXES:
                continue
            if path.is_symlink():
                raise ReleaseError(f"发布包里不允许符号链接：{rel.as_posix()}")
            if path.is_file():
                found.append(rel)
        if not found:
            raise ReleaseError(f"必需目录是空的：{dirname}")
        files.extend(found)
    return sorted(files, key=lambda p: p.as_posix())


def validate(root: Path, files: list[Path], version: str) -> list[str]:
    """完整性校验，返回警告列表；硬错误抛 ReleaseError。"""
    names = [p.as_posix() for p in files]
    for name in names:
        top = name.split("/")[0]
        if top in FORBIDDEN_TOP or top.startswith("_"):
            raise ReleaseError(f"不该进发布包的文件被收集进来：{name}")
    for required in ("main.py", "projects_ui/shell.py", "projects_core/app_version.py"):
        if required not in names:
            raise ReleaseError(f"发布包缺少关键文件：{required}")
    warnings = []
    notes = root / "docs" / f"更新说明_v{version}.txt"
    if not notes.is_file():
        warnings.append(f"没有 docs/更新说明_v{version}.txt，发版前记得补更新说明")
    return warnings


def build_zip(root: Path, files: list[Path], out: Path, build_date: str) -> str:
    """写 zip 并回读校验，返回 SHA256。时间戳固定为 BUILD_DATE，保证可复现。"""
    year, month, day = (int(v) for v in build_date.split("-"))
    stamp = (year, month, day, 0, 0, 0)
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel in files:
            info = zipfile.ZipInfo(rel.as_posix(), date_time=stamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, (root / rel).read_bytes())
    with zipfile.ZipFile(out) as zf:
        bad = zf.testzip()
        if bad:
            raise ReleaseError(f"zip 自检失败，损坏条目：{bad}")
        if zf.namelist() != [p.as_posix() for p in files]:
            raise ReleaseError("zip 内容清单与预期不一致")
    return hashlib.sha256(out.read_bytes()).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打包 PMWorkbench 发布 zip")
    parser.add_argument("--check", action="store_true", help="只校验完整性，不打包")
    parser.add_argument("--out", help="输出目录或 .zip 路径（默认仓库根目录）")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的同名 zip")
    parser.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        version, build_date = read_version(root)
        check_manifest_sync(root)
        files = collect_files(root)
        warnings = validate(root, files, version)
    except (ReleaseError, OSError) as exc:
        print(f"校验失败：{exc}", file=sys.stderr)
        return 1
    for warning in warnings:
        print(f"提醒：{warning}")
    print(f"PMWorkbench v{version}（{build_date}）：{len(files)} 个文件，清单校验通过")
    if args.check:
        return 0
    out = Path(args.out) if args.out else root
    if out.suffix.lower() != ".zip":
        out = out / f"PMWorkbench_v{version}.zip"
    if out.exists() and not args.force:
        print(f"已存在 {out}，确认要覆盖请加 --force", file=sys.stderr)
        return 1
    try:
        digest = build_zip(root, files, out, build_date)
    except (ReleaseError, OSError) as exc:
        print(f"打包失败：{exc}", file=sys.stderr)
        return 1
    print(f"已打包：{out}（{out.stat().st_size} 字节）")
    print(f"SHA256：{digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
