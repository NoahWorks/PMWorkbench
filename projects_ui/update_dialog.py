"""发现新版本 / 下载安装包的对话框（GitHub Release 或自定义清单都走这里）。

流程：检查更新（shell）→ 有新版本 → 本对话框列出更新说明 → 用户点「下载并升级」
→ 后台下载到 数据目录/_更新/ → 校验是包含 main.py 的 zip → 复制到安装目录 →
在独立控制台里启动 Update.ps1 → 本程序退出，由更新脚本完成替换。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QTimer, QUrl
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
        self.btn_later.clicked.connect(self.reject)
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
            if self._timer is not None:
                self._timer.stop()
            self._start_download()
            return
        self.tip.setText(f"{self._countdown} 秒后自动下载并升级（点按钮可取消）")

    def reject(self):        # noqa: D401  覆盖：取消倒计时再关闭
        if self._timer is not None:
            self._timer.stop()
        super().reject()

    # ---------- 下载 ----------

    def _open_page(self):
        page = str(self.info.get("page") or "")
        if page:
            QDesktopServices.openUrl(QUrl(page))

    def _start_download(self):
        if not self.asset:
            return
        if self._timer is not None:
            self._timer.stop()
        self.btn_later.setText("稍后")
        self.btn_install.setEnabled(False)
        self.btn_later.setEnabled(False)
        self.progress.setVisible(True)
        self.tip.setText("正在下载…")
        dest = self.root / "_更新" / self.asset["name"]
        w = Worker(updatecheck.download, self.asset["url"], dest,
                   progress=self._on_progress, cancelled=lambda: False)
        self._worker = w
        w.done.connect(self._on_done)
        w.start()

    def _on_progress(self, done: int, total: int, _text: str):
        if total > 0:
            self.progress.setValue(min(100, int(done * 100 / total)))
            self.tip.setText(f"正在下载… {done / 1024 / 1024:.1f} / "
                             f"{total / 1024 / 1024:.1f} MB")
        else:
            self.tip.setText(f"正在下载… {done / 1024 / 1024:.1f} MB")

    def _on_done(self, result, error):
        if error is not None:
            self.progress.setVisible(False)
            self.btn_install.setEnabled(True)
            self.btn_later.setEnabled(True)
            self.tip.setText("")
            Msg.error(self, "下载失败", str(error))
            return
        path = Path(result)
        try:
            updatecheck.verify_package(path)
        except Exception as exc:      # noqa: BLE001  直接给用户看原因
            path.unlink(missing_ok=True)
            self.progress.setVisible(False)
            self.btn_install.setEnabled(True)
            self.btn_later.setEnabled(True)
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
            if target.exists():
                target.unlink()
            target.write_bytes(zip_path.read_bytes())
        except OSError as exc:
            Msg.error(self, "无法放入安装目录",
                      f"请手动把下载好的安装包放到：\n{app_dir}\n\n{exc}")
            return
        updater = app_dir / "Update.ps1"
        if not updater.exists():
            Msg.error(self, "找不到 Update.ps1",
                      f"安装目录里没有更新脚本：\n{app_dir}\n\n"
                      "请手动解压安装包覆盖，或从完整包里恢复 Update.ps1。")
            return
        if not self.auto:
            if not Msg.ask(self, "开始更新",
                           f"即将关闭软件并运行更新脚本，把 v{self.version} 覆盖到：\n{app_dir}\n\n"
                           "数据目录不会动。现在开始吗？"):
                return
        args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(updater)]
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NEW_CONSOLE
        try:
            subprocess.Popen(args, cwd=str(app_dir), creationflags=flags)  # noqa: S603
        except OSError as exc:
            Msg.error(self, "无法启动更新脚本", str(exc))
            return
        from PySide6.QtWidgets import QApplication
        QApplication.instance().quit()
