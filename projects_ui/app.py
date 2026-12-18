"""应用入口：配置读取 → 首启引导（选根目录）→ 主窗口。

用法：
    python -m projects_ui.app            # 正常启动（读配置，无配置走首启引导）
    python -m projects_ui.app <目录>     # 指定数据根目录（测试/演示）
"""

from __future__ import annotations

import inspect
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QSettings, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from projects_core import notice
from projects_core import backup as Backup
from projects_core.backup import auto_backup
from projects_core.database import DB_FILENAME, ProjectDatabase
from .demo import fill_demo_data
from .first_run import FirstRunDialog
from .shell import ShellWindow, StoreOpenError
from . import msg as Msg
from . import theme as Theme
from .theme import apply_theme

SETTINGS_KEY = "data_root"
APP_ID = "PMWorkbench.ProjectsModule"
LOG_DIRNAME = "_日志"

def resource_path(rel: str) -> Path:
    """资源路径：源码运行时在项目目录，PyInstaller 打包后在 _MEIPASS。"""
    base = getattr(sys, "_MEIPASS", None)
    root = Path(base) if base else Path(__file__).resolve().parent.parent
    return root / rel


def set_app_id():
    """Windows 任务栏分组 / 图标依赖 AppUserModelID。

    **必须在创建 QApplication 和任何窗口之前调用**，晚于窗口创建时，
    Windows 已经按默认 exe 图标建立了任务栏按钮，之后设置的图标不生效——
    表现就是「有时候图标不显示，关掉重开才正常」。
    """
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except Exception:
            pass


def set_app_icon(app: QApplication):
    """设置窗口与任务栏图标；ico 缺失时退回 png。"""
    for name in ("assets/app.ico", "assets/app.png"):
        path = resource_path(name)
        if path.exists():
            icon = QIcon(str(path))
            if not icon.isNull():
                app.setWindowIcon(icon)
                return


# ---------- 提示通道（必须在打开任何数据文件之前装好） ----------

def _notice_log_file(root) -> Path | None:
    """提示日志：有数据目录写 <数据目录>/_日志/notice.log，否则退回临时目录。"""
    try:
        if root:
            base = Path(root) / LOG_DIRNAME
        else:
            base = Path(tempfile.gettempdir()) / "PMWorkbench"
        base.mkdir(parents=True, exist_ok=True)
        return base / "notice.log"
    except OSError:
        return None


def _append_notice_log(root, text: str) -> Path | None:
    """把提示追加进日志文件。用 pythonw 启动时没有控制台，日志是唯一的落点。"""
    log = _notice_log_file(root)
    if log is None:
        return None
    try:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with log.open("a", encoding="utf-8") as f:
            f.write(f"{stamp} {text}\n")
    except OSError:
        return None
    return log


def install_notifier(holder: dict) -> None:
    """把提示通道装到最前面。

    早先提示通道在两个库都打开之后才装上，启动阶段的读取失败提示全部写进了
    还不存在的控制台；用 pythonw.exe 启动时 stderr 为 None，提示等于直接丢失。
    现在：先写日志（一定有落点），再排队，窗口建好后统一显示并弹一次汇总。
    """
    def show_notice(text: str) -> None:
        holder.setdefault("pending", []).append(text)
        _append_notice_log(holder.get("root"), f"[提示] {text}")
        if sys.stderr is not None:
            try:
                print(f"[提示] {text}", file=sys.stderr)
            except (ValueError, OSError):
                pass
        win = holder.get("win")
        if win is not None:
            _drain_notices(holder, win)

    holder["notifier"] = show_notice
    notice.set_notifier(show_notice)


def _drain_notices(holder: dict, win, popup: bool = False) -> None:
    """把排队的提示显示出来。popup=True 时额外弹一次汇总框，保证一定看得到。"""
    pending = holder.get("pending") or []
    if not pending:
        return
    holder["pending"] = []
    for text in pending:
        try:
            win.show_notice(text)
        except Exception:      # noqa: BLE001  窗口已销毁时不再重试
            pass
    if popup:
        body = "\n\n".join(pending[:6])
        if len(pending) > 6:
            body += f"\n\n……另有 {len(pending) - 6} 条，见数据目录的「{LOG_DIRNAME}」文件夹。"
        try:
            Msg.warn(win, "部分数据读取失败", body)
        except Exception:      # noqa: BLE001  弹不出来也不影响继续使用
            pass


# ---------- 开库与留底 ----------

def open_database(root: Path) -> ProjectDatabase:
    """打开项目库。打不开时抛 StoreOpenError（带上出错的文件与原始异常）。"""
    try:
        return ProjectDatabase(root)
    except Exception as exc:      # noqa: BLE001  原因要原样带给界面
        raise StoreOpenError(Path(root) / DB_FILENAME, exc) from exc


def _startup_backup(root, include_dirs: bool = True):
    """开库之前的启动备份。返回 (备份目录, 失败原因)。

    优先用核心层的 `safe_backup_before_open`：库可能已损坏或被独占，只能按字节原样复制，
    并把 -wal / -shm 边车文件一起带上；核心层还没有该函数时退回 auto_backup。

    第二个返回值只给「原因」，不带「启动备份未完成」这类前缀——提示语与弹窗标题
    各自拼一次前缀，两处都带就会出现「启动备份未完成：启动备份未完成（…）」。
    """
    from projects_core.errtext import explain
    # C34：窗口出现前会做一次开库前备份。重复双击启动时，上一份快照往往刚生成、
    # 数据也没变化，再复制一遍只是拖慢启动——小于 90 秒且库文件完全没变就跳过。
    try:
        latest = _latest_backup_dir(root)
        db_now = Path(root) / DB_FILENAME
        if latest is not None and db_now.is_file():
            copied = latest / DB_FILENAME
            if copied.is_file():
                age = (datetime.now() - datetime.fromtimestamp(copied.stat().st_mtime)).total_seconds()
                same = (copied.stat().st_size == db_now.stat().st_size
                        and int(copied.stat().st_mtime) == int(db_now.stat().st_mtime))
                if age < 90 and same:
                    return None, None
    except OSError:
        pass                              # 判断失败时照常备份，宁可多备一次
    fn = getattr(Backup, "safe_backup_before_open", None)
    if callable(fn):
        try:
            return fn(root, include_dirs=include_dirs)
        except Exception as exc:      # noqa: BLE001  备份失败不阻断启动
            return None, explain(exc)
    try:
        return auto_backup(root), None
    except Exception as exc:      # noqa: BLE001  备份失败不阻断启动
        return None, explain(exc)


def _backup_text(reason: str) -> str:
    """备份失败的一句话说明。核心层给的说明里已经带「备份」时不再加前缀。"""
    reason = (reason or "").strip()
    if "备份" in reason:
        return reason
    return f"启动备份未完成：{reason}"


def _show_startup_alerts(holder: dict, win) -> None:
    """启动阶段的严重问题（备份失败）在主窗口出现后单独弹一次。

    只走底部提示条不够：启动早期用户可能正低头看键盘，或提示条被别的提示挤掉；
    备份失败意味着这一次启动没有留底，属于必须看见的信息。
    """
    alerts = holder.pop("startup_alerts", [])
    if not alerts:
        return
    body = "\n\n".join(alerts[:4])
    if len(alerts) > 4:
        body += f"\n\n……另有 {len(alerts) - 4} 条，见数据目录的「{LOG_DIRNAME}」文件夹。"
    body += ("\n\n软件可以继续使用，但本次启动前没有生成备份。"
             "请检查数据目录所在磁盘的剩余空间与写入权限，处理后再重启软件。")
    try:
        Msg.warn(win, "启动备份未完成", body)
    except Exception:      # noqa: BLE001  弹不出来也不影响继续使用
        pass


# ---------- 跟随系统深浅色 ----------

class _SchemeWatcher(QObject):
    """系统深浅色变化的接收者。

    必须是 QObject 的绑定方法：直接接 lambda 时没有接收者，窗口重建后旧连接
    仍在表里，回调会落到已经拆掉的窗口上。
    """

    def __init__(self, holder: dict, on_scheme):
        super().__init__()
        self._holder = holder
        self._on_scheme = on_scheme

    def on_changed(self, *_args):
        _on_system_scheme_changed(self._holder, self._on_scheme)


def _on_system_scheme_changed(holder: dict, on_scheme) -> None:
    """系统切换深浅色时的回调：只有「跟随系统」才需要动作。"""
    if holder.get("win") is None:
        return
    if not Theme.scheme_changed_needed():
        return
    on_scheme("auto")


def install_scheme_watcher(app, holder: dict, on_scheme) -> bool:
    """监听系统的深浅色切换；返回是否装上了（旧版 Qt 没有这个信号时返回 False）。"""
    try:
        hints = app.styleHints()
        sig = getattr(hints, "colorSchemeChanged", None)
    except Exception:      # noqa: BLE001
        return False
    if sig is None:
        return False
    # 用 QObject 持有回调：lambda 没有接收者对象，连接表里留不住，事件也可能在子线程里回调
    watcher = _SchemeWatcher(holder, on_scheme)
    try:
        sig.connect(watcher.on_changed)
    except (TypeError, RuntimeError):
        return False
    app._scheme_watcher = watcher       # 持有引用，否则被回收后监听失效
    return True


def preserve_broken_file(path, root, exc=None) -> Path | None:
    """库打不开时把原文件留底，返回留底路径；留不了返回 None。

    核心层提供了 `keep_broken(root, filename, exc)` 时优先调用（它会返回
    (留底路径, 中文原因)）；否则复制到 <数据目录>/_备份/损坏留底-<时间>/。
    两种做法都不改动原文件。
    """
    path, root = Path(path), Path(root)
    if not path.exists():
        return None
    fn = getattr(Backup, "keep_broken", None)
    if callable(fn):
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        kw = {}
        if "root" in params:
            kw["root"] = root
        if "filename" in params:
            kw["filename"] = path.name
        if "exc" in params and exc is not None:
            kw["exc"] = exc
        try:
            got = fn(**kw)
        except Exception:      # noqa: BLE001  核心层失败时退回本地实现
            got = None
        if isinstance(got, tuple):
            got = got[0] if got else None
        if got:
            return Path(got)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = root / Backup.BACKUP_DIR / f"损坏留底-{stamp}"
    n = 1
    while dest.exists():
        n += 1
        dest = root / Backup.BACKUP_DIR / f"损坏留底-{stamp}-{n}"
    try:
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest / path.name)
        for extra in (path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
            if extra.is_file():
                shutil.copy2(extra, dest / extra.name)
    except OSError:
        return None
    return dest


def _failure_reason(exc) -> str:
    """把「库打不开」的异常压成一句中文原因。"""
    fn = getattr(Backup, "describe_open_failure", None)
    if callable(fn):
        try:
            return str(fn(exc))
        except Exception:      # noqa: BLE001
            pass
    from projects_core.errtext import explain
    return explain(exc)


def _latest_backup_dir(root) -> Path | None:
    """最近一次自动备份的目录（只看时间戳命名的，避开「损坏留底」）。"""
    base = Path(root) / Backup.BACKUP_DIR
    if not base.is_dir():
        return None
    quarantine = getattr(Backup, "QUARANTINE_DIR", "损坏留底")
    names = sorted((p for p in base.iterdir()
                    if p.is_dir() and not p.is_symlink()
                    and p.name != quarantine and p.name[:8].isdigit()),
                   key=lambda p: p.name)
    return names[-1] if names else None


def describe_store_failure(root, path, exc, kept=None) -> str:
    """把「库打不开」写成人能看懂的一段话：出了什么事、原文件在哪、备份在哪、怎么办。"""
    root, path = Path(root), Path(path)
    if kept is None:
        kept = preserve_broken_file(path, root, exc)
    lines = [f"数据文件无法打开：\n{path}"]
    if kept is not None:
        lines.append(f"已把原文件留底到：\n{kept}")
    else:
        lines.append("原文件未能留底（磁盘空间不足或目录无写入权限），"
                     "请先手工把这个文件单独复制一份，软件没有改动它。")
    last = _latest_backup_dir(root)
    if last is not None:
        lines.append(f"最近一次可用备份：\n{last}")
    else:
        lines.append("数据目录中没有可用的自动备份。")
    lines.append(f"原因：{_failure_reason(exc)}")
    lines.append("请先关闭占用该文件的程序（例如杀毒软件、备份工具或其它窗口），"
                 "再重新启动软件；如问题持续，可从备份恢复，或把留底文件交给维护人员。")
    return "\n\n".join(lines)


# ---------- 启动 ----------

def _log_startup(t0: float, stage: str) -> None:
    """C34：把启动各阶段耗时写进日志，下一次卡顿能直接定位，不靠猜。"""
    try:
        import logging
        logging.getLogger("pmworkbench").info(
            "启动耗时：%s 用时 %.0f ms", stage, (time.perf_counter() - t0) * 1000)
    except Exception:      # noqa: BLE001  日志失败不影响启动
        pass

def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv
    t0 = time.perf_counter()
    set_app_id()                      # 必须在 QApplication 之前
    app = QApplication(argv)
    set_app_icon(app)
    settings = QSettings("PMWorkbench", "ProjectsModule")

    # 窗口池：切外观时要重建整个界面（局部 setStyleSheet 里的颜色是构造时求值的），
    # 但 QApplication 只能 exec 一次，所以新建一个窗口再把旧的拆掉。
    holder: dict = {}
    # 提示通道装在最前面：后面任何一步读数据失败，用户都看得到
    install_notifier(holder)

    # 外观：auto（跟随系统）/ light / dark。先定色板，再建任何窗口——
    # 各页在构造时就把颜色求值写进了局部 setStyleSheet，后改不生效。
    pref = str(settings.value("appearance", "auto") or "auto")
    Theme.apply_scheme_pref(app, pref)
    apply_theme(app)
    _log_startup(t0, "应用与主题")

    # 根目录优先级：命令行参数 > 已保存配置 > 首启引导
    if len(argv) > 1:
        root = Path(argv[1])
    else:
        saved = settings.value(SETTINGS_KEY, "")
        root = Path(saved) if saved else None
        if root is None or not root.exists():
            dlg = FirstRunDialog()
            if dlg.exec() != FirstRunDialog.DialogCode.Accepted or not dlg.root_path:
                return 0
            root = dlg.root_path
            if dlg.fill_demo:
                fill_demo_data(root)  # 目录非空时自动跳过，不覆盖用户数据
            settings.setValue(SETTINGS_KEY, str(root))

    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        Msg.error(None, "数据目录不可用",
                  f"无法创建数据目录：\n{root}\n\n原因：{exc}\n\n"
                  "请重新启动软件并选择其它位置。")
        return 1
    holder["root"] = root

    # 用户上次在「设置 → 从备份恢复」里选过快照：在开库之前执行覆盖，
    # 此时数据库还没被打开，文件不会被锁住；执行前会自动给当前状态留底。
    try:
        restored = Backup.apply_pending_restore(root)
        if restored:
            notice.notify(f"已从备份「{restored}」恢复数据；恢复前的状态也自动留了一份备份。")
    except Exception as exc:      # noqa: BLE001  恢复失败不能让软件打不开
        notice.notify(f"从备份恢复失败：{exc}（当前数据未改动，可在设置里重新选择）")

    # 每次启动先做开库之前的核心文件备份（库 + 关键 JSON，保留最近 14 份）。
    # 必须排在开库之前：库打不开时，这一次备份就是唯一能救回数据的副本。
    # 只复制文件、不复制 _备注/ 图片等大目录：GB 级目录同步复制会让窗口几十秒不出来，
    # 用户以为没启动又双击一次。大目录由「设置 → 备份」或后台归档负责。
    _dest, backup_err = _startup_backup(root, include_dirs=False)
    if backup_err:
        # 底部提示条 + 主窗口出现后再单独弹一次：备份失败说明这次启动没有留底，
        # 不能只在启动早期悄悄排进队列（那时窗口还没建出来，用户看不到）
        text = _backup_text(backup_err)
        holder.setdefault("startup_alerts", []).append(text)
        notice.notify(text)
    _log_startup(t0, "开库前备份")

    try:
        db = open_database(root)
    except StoreOpenError as err:
        Msg.error(None, "数据文件无法打开",
                  describe_store_failure(root, err.path, err.original))
        return 1
    _log_startup(t0, "打开数据库")

    def on_scheme(name: str):
        old = holder.get("win")
        if old is not None:
            # 先让旧窗口保存输入到一半的内容、等后台线程结束，新窗口才能读到完整数据；
            # 后台任务没结束且用户选择继续等待时，本次外观切换取消
            if not old.dispose():
                old.sync_scheme_check()
                return
        settings.setValue("appearance", name)
        Theme.apply_scheme_pref(app, name)
        apply_theme(app)                     # 重设调色板与全局样式表
        page = old.current_key() if old is not None else "srm"
        # 用「用户手动选过的状态」，不要用当前实际状态：旧窗口若是被窗口变窄自动收起的，
        # 带过去之后会被当成用户的偏好记下来
        collapsed = bool(getattr(old, "_nav_pref_collapsed", False)) if old is not None else False
        new = ShellWindow(db, root)
        new.scheme_change_requested.connect(on_scheme)
        new.switch_to(page)
        if collapsed:
            new.set_nav_collapsed(True)      # 侧栏收起状态跟着过去
        holder["win"] = new
        new.show()
        if old is not None:
            # 先断开信号再藏：旧窗残留的 singleShot 回调若还连着槽，销毁后仍会触发。
            # 不能立即 deleteLater：旧窗里可能还排着 QTimer.singleShot(0) 的回调，
            # 销毁后再执行就会碰已删控件。藏起来，等一轮事件循环再拆。
            try:
                old.scheme_change_requested.disconnect()
            except (RuntimeError, TypeError):
                pass
            old.blockSignals(True)
            old.hide()
            QTimer.singleShot(500, old.deleteLater)

    try:
        win = ShellWindow(db, root)
    except StoreOpenError as err:
        Msg.error(None, "数据文件无法打开",
                  describe_store_failure(root, err.path, err.original))
        return 1
    win.scheme_change_requested.connect(on_scheme)
    holder["win"] = win
    win.show()
    _log_startup(t0, "主窗口显示")
    # 启动阶段攒下的提示：显示在窗口底部，并弹一次汇总框，保证一定看得到
    QTimer.singleShot(0, lambda: _drain_notices(holder, win, popup=True))
    # 备份失败单独再弹一次（排在汇总框之后，两者不会叠在一起）
    QTimer.singleShot(0, lambda: _show_startup_alerts(holder, win))
    # 共享盘/网络路径提醒：软件没有跨机器文件锁，多人同改有覆盖风险
    QTimer.singleShot(1200, lambda: _check_shared_root(win, root))
    # 到期提醒：后台推送，不拖慢启动；没开或没配置就什么都不做
    try:
        from projects_core.settings import AppSettings
        from projects_core import reminders
        from .worker import Worker
        _settings = AppSettings(root)
        _remind_state = {"worker": None}

        def _remind_tick():
            """每 10 分钟看一次：到点且当天该时段没推过就推，三个时段各一条。"""
            w = _remind_state.get("worker")
            if w is not None and w.isRunning():
                return                      # 上一次还没发完，别叠线程（也别在它读设置时 reload）
            # 设置是另一份 AppSettings 实例：shell 里改完即落盘（set 同步 save），
            # 这里每次 tick 前 reload 才能看到新开关/webhook；只读文件，
            # 不会覆盖 shell 尚未保存的界面输入（那部分还没进 settings 对象）
            _settings.reload()
            if not _settings.get("reminder_enabled", False):
                return
            w = Worker(reminders.push_due, root, _settings)
            _remind_state["worker"] = w
            w.start()

        QTimer.singleShot(15000, _remind_tick)
        # 定时器挂在 app 上：外观切换会重建窗口并销毁旧窗，挂旧窗会跟着一起没，
        # 之后提醒/更新检查就再也不跑了
        _remind_timer = QTimer(app)
        _remind_timer.setInterval(10 * 60 * 1000)
        _remind_timer.timeout.connect(_remind_tick)
        _remind_timer.start()
        holder["remind_timer"] = _remind_timer       # 随窗口存活，避免被 GC
    except Exception as exc:      # noqa: BLE001  提醒失败不影响启动
        import logging
        logging.getLogger("pmworkbench").warning("到期提醒启动失败：%s", exc)

    # 自动更新：启动 8 秒后检查一次；之后每 30 分钟醒一次，由设置的间隔决定是否真去查
    try:
        QTimer.singleShot(8000, win.auto_check_update)
        _upd_timer = QTimer(app)             # 同上：不能挂在会被重建销毁的窗口上

        def _update_tick():
            cur = holder.get("win")          # 每次取当前窗口，外观切换后仍查新窗
            if cur is not None:
                cur.auto_check_update()

        _upd_timer.setInterval(30 * 60 * 1000)
        _upd_timer.timeout.connect(_update_tick)
        _upd_timer.start()
        holder["update_timer"] = _upd_timer
    except Exception as exc:      # noqa: BLE001  更新检查失败不影响使用
        import logging
        logging.getLogger("pmworkbench").warning("自动更新启动失败：%s", exc)
    # 「跟随系统」时，运行中系统切深浅色要立刻生效
    install_scheme_watcher(app, holder, on_scheme)
    code = app.exec()
    # 退出前再给后台线程一次收尾的机会，避免进程结束时还有线程在跑
    try:
        from .worker import shutdown_threads
        shutdown_threads(5000)
    except Exception:      # noqa: BLE001  收尾失败不影响退出
        pass
    return code


def _check_shared_root(win, root):
    """数据目录在共享盘/网络路径时提醒一次：软件不跨机器加锁，多人同时编辑会互相覆盖。

    只提醒一次（settings 里记 shared_warned），避免每次启动都弹。
    """
    try:
        text = str(root)
        unc = text.startswith("\\\\") or text.startswith("//")
        writable = os.access(root, os.W_OK)
        if not unc and writable:
            return
        from projects_core.settings import AppSettings
        settings = AppSettings(root)
        if settings.get("shared_warned", False):
            return
        settings.set("shared_warned", True)
        if unc:
            Msg.warn(win, "数据目录在共享盘上",
                     "当前数据目录是网络共享路径。软件没有跨机器的文件锁，"
                     "两台电脑同时编辑同一批项目时，后保存的会覆盖先保存的内容。\n\n"
                     "建议同一时间只由一个人编辑；其他人只查看。\n"
                     "软件每次启动都会自动备份到「_备份」，误覆盖后可从那恢复。")
        else:
            Msg.warn(win, "数据目录不可写",
                     "当前数据目录没有写入权限，改动可能无法保存。\n\n"
                     "请关闭软件后，用有权限的账户打开，或在设置里更换存储位置。")
    except Exception:          # noqa: BLE001  提醒失败不影响使用
        pass


if __name__ == "__main__":
    raise SystemExit(main())
