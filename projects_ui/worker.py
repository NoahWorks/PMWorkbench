"""后台工作线程：把耗时的服务层调用放到子线程，结果通过信号回到主线程。

约定（项目纪律）：
  - 子线程里只做计算和写临时文件，不碰界面线程的数据库连接、不碰任何控件；
    需要读写索引的后台任务，用独立连接，做完即关；
  - 归档、刷新界面这类需要数据库或控件的事，一律在主线程的 done 回调里做；
  - 完成回调要接到 QObject 的绑定方法（或显式 Qt.ConnectionType.QueuedConnection），
    不要接 lambda：lambda 没有接收者对象，连接类型由发送方决定，跨版本行为不一致。

线程的存活由本模块统一管理：start() 时登记到全局列表，跑完才移除。
线程对象不能只挂在某个窗口或对话框的属性上——窗口先被回收时线程还在跑，
Qt 会在销毁线程对象时直接终止程序（QThread: Destroyed while thread is still running）。
线程结束时必须解除与 QCoreApplication.aboutToQuit 的连接：连接表里留着条目，
对象就长期驻留，窗口反复重建后越积越多。连接在 start() 时才建、结束时解除；
构造了却没启动的线程（对话框取消、用户改主意）不占连接。
"""

from __future__ import annotations

import inspect
import threading
import time

from PySide6.QtCore import QCoreApplication, QThread, Signal

# 正在运行的后台线程。关闭窗口前由 shutdown_threads() 统一取消并等待。
_live: list["Worker"] = []


def running() -> list["Worker"]:
    """仍在运行的后台线程（副本）。"""
    return list(_live)


def request_stop() -> None:
    """给全部后台线程发停止信号（不等待）。"""
    for w in running():
        try:
            w.cancel.set()
        except RuntimeError:
            pass


def wait_threads(wait_ms: int) -> list["Worker"]:
    """等待全部后台线程结束，返回超时后仍在运行的线程。

    已结束的线程顺手从全局列表移除，并解除它与应用的连接。
    等待期间不处理事件：调用方若要保持界面响应，应分段调用并自行处理事件。
    """
    deadline = time.monotonic() + max(0, wait_ms) / 1000.0
    for w in running():
        left = max(0, int((deadline - time.monotonic()) * 1000))
        try:
            w.wait(left)
        except RuntimeError:
            pass
    still: list[Worker] = []
    for w in running():
        try:
            alive = w.isRunning()
        except RuntimeError:
            alive = False
        if alive:
            still.append(w)
        else:
            _forget(w)
    return still


def _forget(w: "Worker") -> None:
    """线程已结束：从全局列表移除，并解除它与应用的连接。"""
    try:
        _live.remove(w)
    except ValueError:
        pass
    try:
        w.release()
    except RuntimeError:
        pass


def shutdown_threads(wait_ms: int = 5000) -> list["Worker"]:
    """取消全部后台线程并等待它们结束，返回超时后仍在运行的线程。

    在窗口被回收之前调用：先发停止信号让任务尽快收尾，再逐个等待。
    等待总时长不超过 wait_ms；仍有线程在跑时**不**把它们从列表里移除，
    线程对象继续由本模块持有，窗口销毁不会连带销毁仍在运行的线程。
    """
    request_stop()
    return wait_threads(wait_ms)


class Worker(QThread):
    """worker = Worker(fn, *args, cancel=事件, progress=回调, **kwargs)"""

    progress = Signal(int, int, str)      # done, total, 当前正在处理的说明
    done = Signal(object, object)         # (结果, 异常)——异常为 None 表示成功

    def __init__(self, fn, *args, cancel: threading.Event | None = None, **kwargs):
        super().__init__()
        self._fn, self._args, self._kwargs = fn, args, kwargs
        self.cancel = cancel or threading.Event()
        self.started_at = 0.0
        self._started = False
        self._app = None
        self._quit_linked = False
        # 连接留到 start() 再建：构造后没启动就丢弃的线程（对话框取消、用户改主意）
        # 如果在 __init__ 里连上 aboutToQuit，就永远没人解除，连接表里越积越多。

    def _stop_on_quit(self) -> None:
        self.cancel.set()
        # 退出时每个线程最多等 1s：N 个线程串行 wait(5000) 会让「关不掉」叠加成 N×5s。
        # 线程对象由本模块全局持有，超时后窗口销毁也不会连带销毁仍在跑的线程。
        self.wait(1000)

    def release(self) -> None:
        """解除与应用的连接。线程结束或对象被丢弃时调用，避免连接表长期持有本对象。"""
        if self._quit_linked and self._app is not None:
            try:
                self._app.aboutToQuit.disconnect(self._stop_on_quit)
            except (RuntimeError, TypeError):
                pass
        self._quit_linked = False
        self._app = None

    def is_cancelled(self) -> bool:
        return self.cancel.is_set()

    def start(self, priority=QThread.Priority.InheritPriority) -> None:  # noqa: N802 Qt 接口名
        if not self._started:
            self._started = True
            _live.append(self)                # 全局持有一份引用，跑完才放手
            self.finished.connect(self._retire)
            # 软件退出时线程还在跑，会在对象被销毁时崩溃：退出前先发停止信号并等它结束。
            # 只在真正启动后连接，线程结束时由 _retire → release() 解除
            app = QCoreApplication.instance()
            if app is not None and not self._quit_linked:
                self._app = app
                app.aboutToQuit.connect(self._stop_on_quit)
                self._quit_linked = True
        super().start(priority)

    def _retire(self) -> None:
        """线程结束时把自己从全局列表移除，并解除与应用的连接。finished 发出时 run() 已经返回。"""
        # finished 已由事件循环在 run() 返回后发出，这里再 wait(3000) 只会让主线程
        # 在每次任务结束时多卡最多 3 秒（排队等待该线程对象回收）。
        _forget(self)

    def bind_progress(self):
        """把 progress / cancelled 关键字参数接到本线程上（须在 start() 之前调用）。

        只绑定目标函数签名里确实存在的参数，避免给不接受的函数多传关键字。
        注意默认值要用 None 判断：之前写成 get("progress", "")，空字符串不等于 None，
        导致没传 progress 时永远不绑定，界面上进度条只会一直滚动、永远没有百分比。
        """
        try:
            params = inspect.signature(self._fn).parameters
        except (TypeError, ValueError):
            params = {}
        if "progress" in params and self._kwargs.get("progress") is None:
            self._kwargs["progress"] = self.report
        if "cancelled" in params and self._kwargs.get("cancelled") is None:
            self._kwargs["cancelled"] = self.is_cancelled
        return self

    def report(self, done: int, total: int, current: str = ""):
        self.progress.emit(done, total, current)

    def run(self):
        self.started_at = time.time()
        try:
            self.done.emit(self._fn(*self._args, **self._kwargs), None)
        except Exception as e:            # 回传给主线程展示，不让线程静默死掉
            self.done.emit(None, e)
