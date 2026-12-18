"""发现新版本 / 下载安装包的对话框（GitHub Release 或自定义清单都走这里）。

流程：检查更新（shell）→ 有新版本 → 本对话框列出更新说明 → 用户点「下载并升级」
→ 后台下载到 数据目录/_更新/ → 校验是包含 main.py 的 zip → 复制到安装目录 →
在独立控制台里启动 Update.ps1 → 本程序退出，由更新脚本完成替换。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QProgressBar,
                               QPushButton, QTextEdit, QVBoxLayout)

from projects_core import updatecheck
from . import msg as Msg
from projects_ui.worker import Worker


def _human(n: int) -> str:
    if n <= 0:
        return "未知大小"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / 1024 / 1024:.1f} MB"


class UpdateDialog(QDialog):
    """info 见 updatecheck.github_latest/fetch_manifest 的返回值。"""

    def __init__(self, parent, root: Path, info: dict, auto: bool = False):
        super().__init__(parent)
        from projects_core.app_version import __version__ as current
        self.root = Path(root)
        self.info = info
        self.auto = bool(auto)
        self.current = current
        self.version = str(info.get("version") or "")
        self.asset = updatecheck.pick_asset(info)
        self._worker: Worker | None = None
        self._downloaded: Path | None = None
        self._countdown = 0
        self._timer: QTimer | None = None
        self._busy = False               # 下载/启动更新中：拦截关闭、禁止重复启动
        self._launched = False           # 更新脚本已启动、程序即将退出：不再拦截
        self._closing = False            # 用户已确认关闭并取消下载：完成回调不再弹窗
        self._copied_zip: Path | None = None   # 本次复制到安装目录的 zip（失败/取消时只清它）

        self.setWindowTitle(f"发现新版本 v{self.version}")
        self.setMinimumWidth(560)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(10)

        title = QLabel(f"发现新版本 v{self.version}")
        title.setStyleSheet("font-size: 16px; font-weight: 600;")
        lay.addWidget(title)
        lay.addWidget(QLabel(f"当前版本 v{current}　→　最新版本 v{self.version}"))

        notes = str(info.get("notes") or "").strip() or "（作者没有填写更新说明）"
        box = QTextEdit()
        box.setReadOnly(True)
        box.setPlainText(notes)
        box.setMinimumHeight(180)
        lay.addWidget(box)

        if self.asset:
            lay.addWidget(QLabel(
                f"安装包：{self.asset['name']}（{_human(int(self.asset.get('size') or 0))}）"))
        else:
            lay.addWidget(QLabel("该版本没有上传 zip 安装包，只能打开下载页手动下载。"))

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setVisible(False)
        lay.addWidget(self.progress)
        self.tip = QLabel("")
        self.tip.setWordWrap(True)
        lay.addWidget(self.tip)

        warn = QLabel("下载后会自动解压覆盖代码目录（数据目录不动）。"
                      "更新过程中软件会关闭，请先保存正在编辑的内容。")
        warn.setWordWrap(True)
        warn.setStyleSheet("color: #b26b00;")
        lay.addWidget(warn)

        row = QHBoxLayout()
        row.addStretch()
        self.btn_page = QPushButton("打开下载页")
        self.btn_page.clicked.connect(self._open_page)
        self.btn_page.setVisible(bool(info.get("page")))
        self.btn_later = QPushButton("稍后")
        self.btn_later.clicked.connect(self._on_later)
        self.btn_install = QPushButton("下载并升级")
        self.btn_install.setObjectName("primary")
        self.btn_install.setEnabled(bool(self.asset))
        self.btn_install.clicked.connect(self._start_download)
        row.addWidget(self.btn_page)
        row.addWidget(self.btn_later)
        row.addWidget(self.btn_install)
        lay.addLayout(row)

        if self.auto and self.asset:
            self._begin_countdown()

    def _begin_countdown(self):
        """自动更新模式：倒计时结束就下载+安装，用户不点任何按钮。"""
        self._countdown = 10
        self.btn_later.setText("取消自动更新")
        self.tip.setText(f"{self._countdown} 秒后自动下载并升级（点按钮可取消）")
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _tick(self):
        self._countdown -= 1
        if self._countdown <= 0:
            self._stop_countdown()
            self._start_download()
            return
        self.tip.setText(f"{self._countdown} 秒后自动下载并升级（点按钮可取消）")

    def _stop_countdown(self):
        """停倒计时并清状态，避免失败恢复后旧倒计时又把下载拉起来。"""
        if self._timer is not None:
            self._timer.stop()
        self._countdown = 0

    def _on_later(self):
        """「稍后/取消自动更新」关闭对话框；下载中该按钮是「取消下载」，只停下载不关窗。"""
        if self._busy:
            w = self._worker
            if w is not None:
                try:
                    if w.isRunning():
                        w.cancel.set()
                        self.btn_later.setEnabled(False)
                        self.tip.setText("正在取消下载…")
                except RuntimeError:
                    pass
            return
        self.reject()

    def _confirm_close(self) -> bool:
        """下载/启动更新中关闭对话框：先确认，确认后取消下载并标记不再弹窗。"""
        if self._closing:
            return True
        if not Msg.ask(self, "正在更新",
                       "下载或启动更新正在进行，关闭将取消本次更新。确定关闭吗？",
                       yes="取消更新并关闭", no="继续更新"):
            return False
        self._closing = True
        w = self._worker
        if w is not None:
            try:
                w.cancel.set()
            except RuntimeError:
                pass
        self._cleanup_copied()
        return True

    def reject(self):        # noqa: D401  覆盖：更新中先拦截确认，再取消倒计时关闭
        if self._busy and not self._launched and not self._confirm_close():
            return
        self._stop_countdown()
        super().reject()

    def closeEvent(self, event):  # noqa: N802  Qt 接口名
        if self._busy and not self._launched and not self._confirm_close():
            event.ignore()
            return
        self._stop_countdown()
        super().closeEvent(event)

    def _restore_idle(self, tip: str = ""):
        """失败/取消后恢复可重试状态：按钮、进度条、倒计时一并清理。"""
        self._busy = False
        self._stop_countdown()
        self.progress.setVisible(False)
        self.btn_install.setEnabled(bool(self.asset))
        self.btn_later.setEnabled(True)
        self.btn_later.setText("稍后")
        self.tip.setText(tip)

    def _cleanup_copied(self):
        """只删本次自己复制到安装目录的那份 zip，不动用户原有的文件。"""
        copied, self._copied_zip = self._copied_zip, None
        if copied is not None:
            try:
                copied.unlink(missing_ok=True)
            except OSError:
                pass

    # ---------- 下载 ----------

    def _open_page(self):
        page = str(self.info.get("page") or "")
        if page:
            QDesktopServices.openUrl(QUrl(page))

    def _start_download(self):
        if not self.asset or self._busy:
            return
        self._stop_countdown()
        self._closing = False
        self._busy = True
        self.btn_install.setEnabled(False)
        self.btn_later.setEnabled(True)
        self.btn_later.setText("取消下载")
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.tip.setText("正在下载…")
        dest = self.root / "_更新" / self.asset["name"]
        # download(url, dest, progress=, cancelled=) 签名含这两个参数，
        # bind_progress 会把 progress 接到 Worker.progress 信号、cancelled 接到
        # Worker.cancel。以前把 _on_progress 直接传进子线程，回调在子线程里改控件，
        # 且 cancelled 写死 False 永远取消不了。
        # 带上发布方公布的 SHA256（GitHub asset digest）边下边校验，
        # 不符直接拒绝，不让被篡改/损坏的包进入升级流程；无 digest 时保持兼容。
        sha256 = (self.asset.get("sha256") or self.info.get("sha256") or None)
        w = Worker(updatecheck.download, self.asset["url"], dest, sha256=sha256)
        w.bind_progress()
        self._worker = w
        w.progress.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        w.done.connect(self._on_done, Qt.ConnectionType.QueuedConnection)
        w.start()

    def _on_progress(self, done: int, total: int, _text: str):
        if total > 0:
            self.progress.setValue(min(100, int(done * 100 / total)))
            self.tip.setText(f"正在下载… {done / 1024 / 1024:.1f} / "
                             f"{total / 1024 / 1024:.1f} MB")
        else:
            self.tip.setText(f"正在下载… {done / 1024 / 1024:.1f} MB")

    def _on_done(self, result, error):
        self._worker = None
        if self._closing:            # 用户已确认关闭：静默收尾，不再弹窗/改已关的窗
            self._cleanup_copied()
            self._restore_idle()
            return
        if error is not None:
            self._cleanup_copied()
            if isinstance(error, InterruptedError):
                self._restore_idle("已取消下载，可重新点击「下载并升级」。")
                return
            self._restore_idle()
            Msg.error(self, "下载失败", str(error))
            return
        path = Path(result)
        try:
            sha256 = ((self.asset or {}).get("sha256")
                      or self.info.get("sha256") or None)
            updatecheck.verify_package(path, sha256=sha256)
        except Exception as exc:      # noqa: BLE001  直接给用户看原因
            path.unlink(missing_ok=True)
            self._cleanup_copied()
            self._restore_idle()
            Msg.error(self, "安装包校验失败", str(exc))
            return
        self._downloaded = path
        self.progress.setValue(100)
        self.tip.setText("下载完成，准备启动更新…")
        self._launch_update(path)

    # ---------- 升级 ----------

    def _launch_update(self, zip_path: Path):
        app_dir = Path(__file__).resolve().parents[1]
        target = app_dir / zip_path.name
        try:
            if zip_path.resolve() != target.resolve():
                if target.exists():
                    target.unlink()
                self._copied_zip = target   # 此后这份是我们复制的，失败/取消只清它
                target.write_bytes(zip_path.read_bytes())
        except OSError as exc:
            self._cleanup_copied()
            self._restore_idle()
            Msg.error(self, "无法放入安装目录",
                      f"请手动把下载好的安装包放到：\n{app_dir}\n\n{exc}")
            return
        updater = app_dir / "Update.ps1"
        if not updater.exists():
            self._cleanup_copied()
            self._restore_idle()
            Msg.error(self, "找不到 Update.ps1",
                      f"安装目录里没有更新脚本：\n{app_dir}\n\n"
                      "请手动解压安装包覆盖，或从完整包里恢复 Update.ps1。")
            return
        if not self.auto:
            if not Msg.ask(self, "开始更新",
                           f"即将关闭软件并运行更新脚本，把 v{self.version} 覆盖到：\n{app_dir}\n\n"
                           "数据目录不会动。现在开始吗？"):
                # 用户取消：清掉刚复制的 zip，按钮恢复可重试
                self._cleanup_copied()
                self._restore_idle("已取消更新，可重新点击「下载并升级」。")
                return
        # -Source 传复制件的绝对路径，脚本据此用这一份包，不再靠目录里最新 zip 猜；
        # 用参数列表传参，路径含空格时由 subprocess 正确加引号。
        args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(updater), "-Source", str(target.resolve())]
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NEW_CONSOLE
        try:
            subprocess.Popen(args, cwd=str(app_dir), creationflags=flags)  # noqa: S603
        except OSError as exc:
            self._cleanup_copied()
            self._restore_idle()
            Msg.error(self, "无法启动更新脚本", str(exc))
            return
        # 脚本已启动：zip 要留给脚本用，不再清理；放行关闭拦截后退出程序
        self._launched = True
        self._busy = False
        self._copied_zip = None
        self._stop_countdown()
        from PySide6.QtWidgets import QApplication
        QApplication.instance().quit()
