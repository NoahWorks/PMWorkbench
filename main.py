"""PMWorkbench 项目模块 —— 启动入口。

双击 Start.bat，或在命令行运行：python main.py
"""

from __future__ import annotations

import sys
import tempfile
import traceback
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

# Windows 控制台默认不是 UTF-8，中文报错会变成乱码甚至抛异常
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


LOG_DIRNAME = "_日志"
LOG_MAX_BYTES = 2 * 1024 * 1024      # 超过 2 MB 就轮转：只追加的话日志会无限变大
LOG_KEEP = 2                        # 当前一份 + 上一份

#: 由 app 层在确定数据目录后调用；没调用时退回 QSettings 里的记录，再没有就退回临时目录
_log_root: Path | None = None


def set_log_dir(root) -> None:
    """指定日志目录的归属数据目录（写 <数据目录>/_日志/）。传 None 恢复自动判断。"""
    global _log_root
    _log_root = Path(root) if root else None


def _saved_data_root() -> Path | None:
    """从已保存的配置里读数据目录（读不到就返回 None）。"""
    try:
        from PySide6.QtCore import QSettings
        saved = QSettings("PMWorkbench", "ProjectsModule").value("data_root", "")
    except Exception:      # noqa: BLE001  Qt 不可用时没有配置可读
        return None
    if not saved:
        return None
    path = Path(str(saved))
    return path if path.is_dir() else None


def _log_dir() -> Path:
    """日志目录：优先数据目录下的 _日志/，其次已保存的数据目录，最后退回临时目录。

    写在系统临时目录时用户按提示不好找，还可能被磁盘清理删掉。
    """
    for root in (_log_root, _saved_data_root()):
        if root is None:
            continue
        try:
            d = Path(root) / LOG_DIRNAME
            d.mkdir(parents=True, exist_ok=True)
            return d
        except OSError:
            continue
    d = Path(tempfile.gettempdir()) / "PMWorkbench"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_log(text: str):
    """日志追加到 <数据目录>/_日志/error.log；过大时先轮转；写不了时返回 None。"""
    try:
        log = _log_dir() / "error.log"
        if log.exists() and log.stat().st_size > LOG_MAX_BYTES:
            # 旧日志依次改名为 error.1.log、error.2.log…；超出保留份数的直接丢弃。
            # 轮转失败不影响继续写当前日志
            older = lambda i: log.parent / f"{log.stem}.{i}{log.suffix}"
            for i in range(LOG_KEEP - 1, 0, -1):
                src = log if i == 1 else older(i - 1)
                if src.exists():
                    try:
                        src.replace(older(i))
                    except OSError:
                        pass
        with log.open("a", encoding="utf-8") as f:
            f.write(text + "\n")
        return log
    except OSError:
        return None


def _native_message_box(text: str, title: str = "PMWorkbench") -> bool:
    """用系统原生提示框显示一句话（不依赖 PySide6）。

    运行环境缺失时 Qt 自己就不可用，只能走这条路；非 Windows 平台没有原生框，返回 False。
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, title, 0x10)   # MB_ICONERROR
        return True
    except Exception:      # noqa: BLE001  弹不出来也不该再抛
        return False


def _notify(text: str) -> None:
    """用 pythonw 启动时没有控制台，出错不弹窗就什么也看不到。

    每条错误前面带上版本号和时间戳：用户发日志过来时，不用再问「你用的哪个版本」。
    """
    try:
        from projects_core.app_version import version_tag
        tag = version_tag()
    except Exception:
        tag = "v? (版本号读取失败)"
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log = _write_log(f"\n===== PMWorkbench {tag} · {stamp} =====\n{text}")
    shown = False
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox

        # 没有实例时建一个，否则 QMessageBox 无处依附（实例本身不用持有）
        if QApplication.instance() is None:
            QApplication([])
        # 弹窗只说「出了什么事、该怎么办」：英文堆栈对使用者没有帮助，完整内容在日志里
        QMessageBox.critical(
            None, "PMWorkbench 出错",
            "软件运行中发生错误，已记录日志。\n\n"
            "刚才的操作可能没有完成，已保存的数据不受影响，可以重新操作一次。\n"
            "如果同一个问题反复出现，请把日志文件发给维护人员"
            + (f"。\n\n日志文件：{log}" if log else "。"),
        )
        shown = True
    except Exception:
        shown = False
    if not shown:
        _native_message_box(
            "软件运行中发生错误，已记录日志。\n\n"
            "如果同一个问题反复出现，请把日志文件发给维护人员"
            + (f"。\n\n日志文件：{log}" if log else "。"))


def _excepthook(exc_type, exc, tb) -> None:
    _notify("".join(traceback.format_exception(exc_type, exc, tb)))


def main() -> int:
    """启动软件。运行环境缺失（PySide6 损坏或未安装）时写日志、原生弹窗并以非零码退出。"""
    try:
        from projects_ui.app import main as run
    except Exception as exc:      # noqa: BLE001  导入阶段的问题一律按运行环境缺失处理
        detail = traceback.format_exc()
        log = _write_log(f"\n===== PMWorkbench 启动失败 · "
                         f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} =====\n{detail}")
        _native_message_box(
            "运行环境缺失，软件无法启动。\n\n"
            f"原因：{exc}\n\n"
            "请重新运行 Start.bat 补齐运行环境后再启动。"
            + (f"\n\n日志文件：{log}" if log else ""))
        return 2
    return run()


if __name__ == "__main__":
    sys.excepthook = _excepthook
    code = 1
    try:
        code = main()
    except Exception:
        _notify(traceback.format_exc())
    raise SystemExit(code)
