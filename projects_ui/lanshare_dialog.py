"""文件互传对话框：显示二维码与访问地址，双向收发手机文件。"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QBrush, QColor, QGuiApplication, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QDialog, QFrame, QHBoxLayout, QHeaderView,
    QLabel, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from projects_core.errtext import explain
from projects_core.lanshare import LanShare, lan_addresses
from projects_core.notice import notify

from . import msg as Msg
from .theme import C
from .worker import Worker


def _human(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / 1048576:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


class QrView(QWidget):
    """把二维码矩阵画出来（不依赖图片库，缩放不失真）。"""

    def __init__(self):
        super().__init__()
        self._matrix: list[list[int]] = []
        self.setFixedSize(168, 168)

    def set_text(self, text: str) -> None:
        try:
            import qrcode
            q = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
            q.add_data(text)
            q.make(fit=True)
            self._matrix = q.get_matrix()
        except Exception:
            self._matrix = []
        self.update()

    def paintEvent(self, ev):
        p = QPainter(self)
        # 固定白底黑码：深色主题下按主题色画会反色，扫码器识别不了
        p.fillRect(self.rect(), QColor("#ffffff"))
        if not self._matrix:
            p.end()
            return
        n = len(self._matrix)
        cell = min(self.width(), self.height()) / n
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#000000"))
        for y, row in enumerate(self._matrix):
            for x, v in enumerate(row):
                if v:
                    p.drawRect(QRectF(x * cell, y * cell, cell + 0.6, cell + 0.6))
        p.end()


class _FileTable(QTableWidget):
    """文件清单：文件名 / 大小 / 时间。"""

    def __init__(self, empty_text: str):
        super().__init__(0, 3)
        self.setHorizontalHeaderLabels(["文件名", "大小", "时间"])
        self.verticalHeader().setVisible(False)
        self.setShowGrid(False)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setAlternatingRowColors(True)
        hdr = self.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.setColumnWidth(1, 84)
        self.setColumnWidth(2, 96)
        self.setMinimumHeight(120)
        self.setStyleSheet(f"""
            QTableWidget {{ background: {C['card']}; border: 1px solid {C['border']};
                            border-radius: 6px; gridline-color: transparent; }}
            QTableWidget::item {{ padding: 4px 8px; }}
            QTableWidget::item:selected {{ background: {C['accent_soft']}; color: {C['text']}; }}
            QHeaderView::section {{ background: {C['card_alt']}; border: none;
                                    border-bottom: 1px solid {C['border']};
                                    padding: 5px 8px; color: {C['text_sub']}; font-size: 12px; }}
        """)
        self._empty_text = empty_text
        self._empty = QLabel(empty_text, self.viewport())
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty.setStyleSheet(f"color: {C['text_faint']}; font-size: 13px; background: transparent;")
        self._empty.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._empty.setGeometry(self.viewport().rect())

    def fill(self, files: list[dict]) -> None:
        self.setRowCount(len(files))
        for r, f in enumerate(files):
            name = QTableWidgetItem(f["name"])
            name.setData(Qt.ItemDataRole.UserRole, f["path"])
            name.setToolTip(f["name"])
            size = QTableWidgetItem(_human(f["size"]))
            size.setForeground(QColor(C["text_sub"]))
            when = QTableWidgetItem(f["mtime"])
            when.setForeground(QColor(C["text_sub"]))
            self.setItem(r, 0, name)
            self.setItem(r, 1, size)
            self.setItem(r, 2, when)
        self._empty.setVisible(not files)
        self._empty.setGeometry(self.viewport().rect())

    def paths(self) -> list[Path]:
        out = []
        for item in self.selectedItems():
            if item.column() == 0:
                p = item.data(Qt.ItemDataRole.UserRole)
                if p:
                    out.append(Path(p))
        return out


class LanShareDialog(QDialog):
    """文件互传：手机扫码即用，不需要装 App。"""

    def __init__(self, root: Path, db=None, archiver=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("文件互传")
        self.setModal(False)
        self.resize(760, 720)
        self.setStyleSheet(f"QDialog {{ background: {C['bg']}; }}")
        self.db, self.archiver = db, archiver
        self.share = LanShare(root)
        self._sig = None
        self._seen: set[str] | None = None       # 已见过的收件箱文件，用来识别新到的
        self._send_worker: Worker | None = None  # 发送文件到手机的后台线程
        self._send_ev: threading.Event | None = None
        self._send_result: list | None = None
        self._send_error: BaseException | None = None
        self._failed: list[dict] = []            # 手机上传失败（电脑端提示用）

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 18)
        outer.setSpacing(14)

        # ---------- 连接卡片 ----------
        card = QFrame()
        card.setObjectName("card")
        card.setStyleSheet(f"""
            QFrame#card {{ background: {C['card']}; border: 1px solid {C['border']};
                           border-radius: 10px; }}
        """)
        top = QHBoxLayout(card)
        top.setContentsMargins(16, 12, 16, 12)
        top.setSpacing(18)

        self.qr = QrView()
        top.addWidget(self.qr, 0, Qt.AlignmentFlag.AlignTop)

        right = QVBoxLayout()
        right.setSpacing(6)
        title = QLabel("手机与电脑连同一个 Wi-Fi，扫码即可互传")
        title.setStyleSheet(f"font-size: 14px; font-weight: 600; color: {C['text']};")
        right.addWidget(title)

        tip = QLabel("手机用相机或微信扫左侧二维码，无需安装任何 App。"
                     "首次使用若弹出防火墙提示，请选「允许访问」（专用网络）。"
                     "公司网络若做了设备隔离可能连不上，可改用手机热点。")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        right.addWidget(tip)

        self.lb_addr = QLabel("")
        self.lb_addr.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lb_addr.setStyleSheet(f"font-size: 13px; color: {C['accent']}; font-weight: 600;")
        right.addWidget(self.lb_addr)

        self.lb_state = QLabel("")
        self.lb_state.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        right.addWidget(self.lb_state)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_copy = QPushButton("复制地址")
        self.btn_copy.clicked.connect(self._copy_url)
        self.btn_refresh = QPushButton("刷新二维码")
        self.btn_refresh.setToolTip("换一个访问码，旧链接立即失效")
        self.btn_refresh.clicked.connect(self._restart)
        row.addWidget(self.btn_copy)
        row.addWidget(self.btn_refresh)
        row.addStretch()
        right.addLayout(row)

        # 监听网卡：默认只监听主局域网地址 + 本机回环，不绑全部网卡
        nic_row = QHBoxLayout()
        nic_row.setSpacing(8)
        nic_lab = QLabel("监听网卡")
        nic_lab.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        self.cmb_nic = QComboBox()
        self.cmb_nic.setToolTip("只监听选中的网卡；手机与电脑不在同一网段时可改选其它网卡")
        for ip in lan_addresses():
            self.cmb_nic.addItem(f"局域网 {ip}", [ip, "127.0.0.1"])
        self.cmb_nic.addItem("仅本机（127.0.0.1）", ["127.0.0.1"])
        self.cmb_nic.currentIndexChanged.connect(lambda _: self._restart())
        nic_row.addWidget(nic_lab)
        nic_row.addWidget(self.cmb_nic, 1)
        right.addLayout(nic_row)
        right.addStretch()
        top.addLayout(right, 1)
        outer.addWidget(card)

        # ---------- 来自手机 ----------
        head1 = QHBoxLayout()
        head1.setSpacing(8)
        t1 = QLabel("来自手机")
        t1.setStyleSheet(f"font-size: 13px; font-weight: 600; color: {C['text']};")
        self.lb_in = QLabel("")
        self.lb_in.setStyleSheet(f"font-size: 12px; color: {C['text_faint']};")
        head1.addWidget(t1)
        head1.addWidget(self.lb_in)
        head1.addStretch()
        self.btn_open_in = QPushButton("接收目录")
        self.btn_open_in.setToolTip("在资源管理器中打开手机传过来的文件所在目录")
        self.btn_open_in.clicked.connect(lambda: self._open(self.share.inbox))
        head1.addWidget(self.btn_open_in)
        outer.addLayout(head1)

        # 手机上传失败的提示：失败只发生在服务端，手机上可能已经切走，
        # 电脑端不提示的话用户会以为文件传上来了。
        self.lb_fail = QLabel("")
        self.lb_fail.setWordWrap(True)
        self.lb_fail.setStyleSheet(
            f"font-size: 12px; color: {C['danger']}; background: {C['danger_soft']};"
            f" border-radius: 6px; padding: 6px 10px;")
        self.lb_fail.setVisible(False)
        self.btn_fail_clear = QPushButton("清除")
        self.btn_fail_clear.setObjectName("linkBtn")
        self.btn_fail_clear.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_fail_clear.setStyleSheet(
            f"QPushButton#linkBtn {{ border: none; padding: 0 2px; font-size: 12px;"
            f" color: {C['accent']}; background: transparent; }}")
        self.btn_fail_clear.clicked.connect(self._clear_failures)
        self.btn_fail_clear.setVisible(False)
        fail_row = QHBoxLayout()
        fail_row.setSpacing(8)
        fail_row.addWidget(self.lb_fail, 1)
        fail_row.addWidget(self.btn_fail_clear, 0, Qt.AlignmentFlag.AlignTop)
        outer.addLayout(fail_row)

        self.tb_in = _FileTable("手机还没有传来文件")
        outer.addWidget(self.tb_in, 3)

        # ---------- 发到手机 ----------
        head2 = QHBoxLayout()
        head2.setSpacing(8)
        t2 = QLabel("发到手机")
        t2.setStyleSheet(f"font-size: 13px; font-weight: 600; color: {C['text']};")
        self.lb_out = QLabel("")
        self.lb_out.setStyleSheet(f"font-size: 12px; color: {C['text_faint']};")
        head2.addWidget(t2)
        head2.addWidget(self.lb_out)
        head2.addStretch()
        self.btn_send = QPushButton("发送文件到手机")
        self.btn_send.setObjectName("accent")
        self.btn_send.clicked.connect(self._send_files)
        self.btn_send_cancel = QPushButton("取消发送")
        self.btn_send_cancel.setObjectName("dangerText")
        self.btn_send_cancel.setVisible(False)
        self.btn_send_cancel.clicked.connect(self._cancel_send)
        self.btn_open_out = QPushButton("待发目录")
        self.btn_open_out.setToolTip("在资源管理器中打开待发往手机的文件所在目录")
        self.btn_open_out.clicked.connect(lambda: self._open(self.share.outbox))
        head2.addWidget(self.btn_send)
        head2.addWidget(self.btn_send_cancel)
        head2.addWidget(self.btn_open_out)
        outer.addLayout(head2)

        # 发送进度：大文件拷进发件箱要几十秒，没有进度与取消就像卡死了
        self.pb_send = QProgressBar()
        self.pb_send.setTextVisible(False)
        self.pb_send.setFixedHeight(6)
        self.pb_send.setVisible(False)
        self.pb_send.setStyleSheet(
            f"QProgressBar {{ border: none; border-radius: 4px; background: {C['border']}; }}"
            f"QProgressBar::chunk {{ border-radius: 4px; background: {C['accent']}; }}")
        outer.addWidget(self.pb_send)
        self.lb_send = QLabel("")
        self.lb_send.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        self.lb_send.setWordWrap(True)
        self.lb_send.setVisible(False)
        outer.addWidget(self.lb_send)

        self.tb_out = _FileTable("还没有发往手机的文件")
        outer.addWidget(self.tb_out, 2)

        # ---------- 底部 ----------
        foot = QHBoxLayout()
        foot.addStretch()
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.close)
        foot.addWidget(self.btn_close)
        outer.addLayout(foot)

        self._start()
        self._poll()                              # 立刻建立一次基线，之后新增才算「新收到」

        self._timer = QTimer(self)
        self._timer.setInterval(1500)
        self._timer.timeout.connect(self._poll)
        self._timer.start()

    # ---------- 服务 ----------
    def _start(self):
        try:
            url = self.share.start(bind_ips=self.cmb_nic.currentData())
        except OSError as exc:
            self.lb_state.setText(f"服务启动失败：{explain(exc)}")
            self.lb_state.setStyleSheet(f"font-size: 12px; color: {C['danger']};")
            return
        self.qr.set_text(url)
        self.lb_addr.setText(url)
        only_local = not any(not ip.startswith("127.") for ip in self.share.binds)
        scope = "仅本机可访问（手机无法连接）" if only_local else \
            f"监听 {'、'.join(self.share.binds)}"
        if self.qr._matrix:
            self.lb_state.setText(f"服务运行中　访问码 {self.share.token}　端口 {self.share.port}　{scope}")
        else:
            self.lb_state.setText(
                f"服务运行中（二维码组件缺失，请复制地址）　访问码 {self.share.token}　{scope}")
        self.btn_refresh.setEnabled(True)

    def _restart(self):
        self.share.stop()
        self._sig = None
        self._start()
        self._poll()

    def _copy_url(self):
        if not self.share.running:
            return
        QGuiApplication.clipboard().setText(self.share.url())
        self.btn_copy.setText("已复制")
        QTimer.singleShot(1500, lambda: self.btn_copy.setText("复制地址"))

    # ---------- 列表 ----------
    def _poll(self):
        if not self.share.running:
            return
        self._take_failures()
        inc = self.share.incoming()
        out = self.share.outgoing()
        names = {f["name"] for f in inc}
        fresh = [] if self._seen is None else [f["name"] for f in inc if f["name"] not in self._seen]
        self._seen = names

        sig = (tuple((f["name"], f["size"]) for f in inc),
               tuple((f["name"], f["size"]) for f in out))
        if sig == self._sig:
            return
        self._sig = sig
        self.tb_in.fill(inc)
        self.tb_out.fill(out)
        self.lb_in.setText(f"{len(inc)} 个文件" if inc else "")
        self.lb_out.setText(f"{len(out)} 个文件" if out else "")
        if fresh:
            self._flash_incoming(fresh)

    def _flash_incoming(self, names: list[str]):
        """手机刚传来的文件：整行标绿、标题栏提示、任务栏闪一下。"""
        for r in range(self.tb_in.rowCount()):
            item = self.tb_in.item(r, 0)
            if item is None or item.text() not in names:
                continue
            for c in range(self.tb_in.columnCount()):
                cell = self.tb_in.item(r, c)
                if cell is not None:
                    cell.setBackground(QBrush(QColor(C["success_soft"])))
        n = self.tb_in.rowCount()
        self.lb_in.setText(f"{n} 个文件　新收到 {len(names)} 个")
        self.lb_in.setStyleSheet(f"font-size: 12px; color: {C['success']}; font-weight: 600;")
        self.setWindowTitle(f"文件互传　·　收到 {len(names)} 个新文件")
        QApplication.alert(self, 3000)             # Windows 任务栏闪烁
        QTimer.singleShot(5000, self._clear_flash)

    def _clear_flash(self):
        for r in range(self.tb_in.rowCount()):
            for c in range(self.tb_in.columnCount()):
                cell = self.tb_in.item(r, c)
                if cell is not None:
                    cell.setBackground(QBrush())
        n = self.tb_in.rowCount()
        self.lb_in.setText(f"{n} 个文件" if n else "")
        self.lb_in.setStyleSheet(f"font-size: 12px; color: {C['text_faint']};")
        self.setWindowTitle("文件互传")

    # ---------- 手机上传失败 ----------
    def _take_failures(self) -> None:
        """把服务端记下的上传失败取过来显示（不重复提示）。"""
        fails = self.share.take_failures()
        if not fails:
            return
        for f in fails:
            if f not in self._failed:
                self._failed.append(f)
        del self._failed[:-8]                     # 只留最近 8 条，多了看不完
        text = "、".join(f"{f['name']}（{f['reason']}）" for f in self._failed)
        self.lb_fail.setText(f"手机上传失败 {len(self._failed)} 个：{text}")
        self.lb_fail.setToolTip("\n".join(f"{f['name']}：{f['reason']}" for f in self._failed))
        self.lb_fail.setVisible(True)
        self.btn_fail_clear.setVisible(True)
        last = fails[-1]
        notify(f"手机上传失败：{last['name']}（{last['reason']}），文件未保存到电脑")

    def _clear_failures(self) -> None:
        self._failed = []
        self.lb_fail.setText("")
        self.lb_fail.setVisible(False)
        self.btn_fail_clear.setVisible(False)

    # ---------- 操作 ----------
    def _send_files(self):
        """发送文件到手机：拷进发件箱在后台线程做，可取消。"""
        if self._send_worker is not None:
            return                     # 发送中主按钮已禁用，取消走独立的「取消发送」
        from PySide6.QtWidgets import QFileDialog
        paths, _ = QFileDialog.getOpenFileNames(self, "选择要发到手机的文件")
        if not paths:
            return
        self._start_send([Path(p) for p in paths])

    def _start_send(self, paths: list[Path]):
        """启动后台拷贝。进度与取消显式传进服务函数，不只挂在闃程对象上。"""
        ev = threading.Event()
        self._send_ev = ev
        self._send_result = None
        self._send_error = None
        self.btn_send.setEnabled(False)
        self.btn_send_cancel.setVisible(True)
        self.btn_send_cancel.setEnabled(True)
        self.pb_send.setRange(0, 0)               # 总量未知时先滚动，首个回调后变百分比
        self.pb_send.setVisible(True)
        self.lb_send.setVisible(True)
        self.lb_send.setText(f"正在准备发送 {len(paths)} 个文件…")
        w = Worker(self.share.send, paths, cancel=ev)
        w.bind_progress()
        w.progress.connect(self._on_send_progress)
        w.done.connect(self._on_sent)
        # finished 必须接绑定方法：接 lambda 会在子线程里改界面
        w.finished.connect(self._on_send_finished)
        self._send_worker = w
        w.start()

    def _cancel_send(self):
        """发送中取消：只置事件，不改变主按钮语义。"""
        if self._send_ev is None:
            return
        self._send_ev.set()
        self.btn_send_cancel.setEnabled(False)
        self.lb_send.setText("正在取消发送…已完成的部分会保留。")

    def _on_send_progress(self, done: int, total: int, current: str):
        if total > 0:
            self.pb_send.setRange(0, total)
            self.pb_send.setValue(done)
            self.lb_send.setText(f"正在发送：{current}（{_human(done)}/{_human(total)}）")
        else:
            self.pb_send.setRange(0, 0)
            self.lb_send.setText(f"正在发送：{current}")

    def _on_sent(self, result, err):
        """后台线程结束：先把结果存下，统一在 finished（主线程）里收尾。"""
        self._send_result = result
        self._send_error = err

    def _on_send_finished(self):
        """后台线程真正结束后收尾：恢复按钮、刷新列表、提示结果。"""
        cancelled = bool(self._send_ev is not None and self._send_ev.is_set())
        done = list(self._send_result or [])
        err = self._send_error
        self._send_worker = None
        self._send_ev = None
        self._send_result = None
        self._send_error = None
        self.pb_send.setVisible(False)
        self.btn_send.setEnabled(True)
        self.btn_send_cancel.setVisible(False)
        self._sig = None
        self._poll()
        if err is not None:
            text = explain(err)
            self.lb_send.setText(f"发送失败：{text}")
            if self.isVisible():
                Msg.error(self, "发送失败", text)
            else:
                notify(f"发送文件到手机失败：{text}")
            return
        if cancelled:
            self.lb_send.setText(f"已取消发送，已发送 {len(done)} 个文件。")
            return
        self.lb_send.setText(f"已发送 {len(done)} 个文件，手机上可以下载了。")
        if self.isVisible():
            Msg.success(self, "已就绪", f"已在手机上可下载（{len(done)} 个文件）。")
        else:
            notify(f"已发送 {len(done)} 个文件到手机，可以下载了")

    def _open(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(folder))          # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except Exception as exc:
            Msg.warn(self, "无法打开", explain(exc))

    # ---------- 生命周期 ----------
    def closeEvent(self, ev):
        self._timer.stop()
        # 发送线程还在跑时先取消并等它收手：线程对象跟窗口一起销毁会让程序直接退出
        if self._send_worker is not None:
            if self._send_ev is not None:
                self._send_ev.set()
            try:
                self._send_worker.wait(3000)
            except RuntimeError:
                pass
        self.share.stop()
        super().closeEvent(ev)
