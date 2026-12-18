"""手机只读看板控制对话框。

snapshot_provider 是零参数 callable，只在本对话框所在的 UI 线程执行；服务线程
只拿生成后的快照，不继承任何 SQLite 连接。关闭窗口即关闭全部监听套接字。
"""
from __future__ import annotations

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel,
    QListWidget, QListWidgetItem, QPushButton, QVBoxLayout,
)

from projects_core.mobile_dashboard import MobileDashboardServer

from .lanshare_dialog import QrView
from .theme import C, FS


class _FixedQrView(QrView):
    """固定白底黑码的二维码（深色主题下也不能反色，否则扫码器识别不了）。"""

    def paintEvent(self, ev):  # noqa: N802  Qt 接口名
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#ffffff"))       # 白底（含静区边距）
        matrix = getattr(self, "_matrix", [])
        if matrix:
            n = len(matrix)
            # 四周至少留 1 个模块宽的白色静区（矩阵本身还带 border）
            cell = min(self.width(), self.height()) / (n + 2)
            off = cell
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#000000"))                # 黑码
            for y, row in enumerate(matrix):
                for x, v in enumerate(row):
                    if v:
                        p.drawRect(QRectF(off + x * cell, off + y * cell,
                                          cell + 0.6, cell + 0.6))
        p.end()


class MobileDashboardDialog(QDialog):
    """启动只读看板、显示二维码，并在 UI 线程定时更新内存快照。"""

    def __init__(self, snapshot_provider, parent=None, projects=None):
        super().__init__(parent)
        if not callable(snapshot_provider):
            raise TypeError("snapshot_provider 必须是可调用对象")
        # snapshot_provider(ids)：ids 为 None 表示全部项目，否则只发布这些项目
        self.snapshot_provider = snapshot_provider
        self._all_projects = list(projects or [])     # [(id, name), ...]
        self._scope_ids: set[int] | None = None
        self.server = MobileDashboardServer()
        self.setWindowTitle("手机只读看板")
        self.setModal(False)
        self.resize(620, 360)
        self.setStyleSheet(f"QDialog {{ background: {C['bg']}; }}")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 18)
        outer.setSpacing(14)
        card = QFrame()
        card.setObjectName("card")
        card.setStyleSheet(
            f"QFrame#card {{ background: {C['card']}; border: 1px solid {C['border']};"
            " border-radius: 10px; }}")
        row = QHBoxLayout(card)
        row.setContentsMargins(18, 18, 18, 18)
        row.setSpacing(20)
        self.qr = _FixedQrView()
        row.addWidget(self.qr, 0, Qt.AlignmentFlag.AlignTop)

        right = QVBoxLayout()
        right.setSpacing(8)
        title = QLabel("手机扫码查看项目实时快照")
        title.setStyleSheet(f"font-size: {FS['title']}px; font-weight: 600; color: {C['text']};")
        right.addWidget(title)
        tip = QLabel("手机与电脑连接同一个 Wi-Fi。看板只能查看，不能修改数据、"
                     "上传或下载文件；关闭此窗口后，手机立即无法继续访问。")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        right.addWidget(tip)
        self.lb_addr = QLabel("")
        self.lb_addr.setWordWrap(True)
        self.lb_addr.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lb_addr.setStyleSheet(f"font-size: 13px; color: {C['accent']}; font-weight: 600;")
        right.addWidget(self.lb_addr)
        self.lb_state = QLabel("")
        self.lb_state.setWordWrap(True)
        self.lb_state.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        right.addWidget(self.lb_state)
        self.lb_updated = QLabel("")
        self.lb_updated.setStyleSheet(f"font-size: 12px; color: {C['text_faint']};")
        right.addWidget(self.lb_updated)

        buttons = QHBoxLayout()
        self.btn_scope = QPushButton("分享范围：全部项目")
        self.btn_scope.setToolTip("只把选中的项目发给手机看板，其余项目不会出现在手机页面上")
        self.btn_scope.clicked.connect(self._choose_scope)
        if not self._all_projects:
            self.btn_scope.setEnabled(False)
        buttons.addWidget(self.btn_scope)
        self.btn_copy = QPushButton("复制地址")
        self.btn_copy.clicked.connect(self._copy_url)
        self.btn_refresh = QPushButton("刷新二维码")
        self.btn_refresh.setToolTip("更新数据并更换访问码，旧二维码立即失效")
        self.btn_refresh.clicked.connect(self._restart)
        buttons.addWidget(self.btn_copy)
        buttons.addWidget(self.btn_refresh)
        buttons.addStretch()
        right.addLayout(buttons)
        right.addStretch()
        row.addLayout(right, 1)
        outer.addWidget(card)

        foot = QHBoxLayout()
        note = QLabel("数据每 60 秒更新一次；不展示本地路径、门户账号或 CPK 趋势。")
        note.setStyleSheet(f"font-size: 12px; color: {C['text_faint']};")
        foot.addWidget(note, 1)
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        foot.addWidget(close)
        outer.addLayout(foot)

        self._timer = QTimer(self)
        self._timer.setInterval(60_000)
        self._timer.timeout.connect(self._update_snapshot)
        self._start()

    def _choose_scope(self) -> None:
        """O19：勾选要分享的项目；全不选就是不发布任何项目，绝不能当成全部。"""
        dlg = QDialog(self)
        dlg.setWindowTitle("选择分享范围")
        dlg.resize(420, 460)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("手机上只显示勾选的项目（待办、里程碑、发货、FDPR 同步收窄）："))
        lst = QListWidget()
        lst.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        for pid, name in self._all_projects:
            it = QListWidgetItem(name)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked
                             if self._scope_ids is None or pid in self._scope_ids
                             else Qt.CheckState.Unchecked)
            it.setData(Qt.ItemDataRole.UserRole, pid)
            lst.addItem(it)
        lay.addWidget(lst, 1)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                               | QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(dlg.accept)
        box.rejected.connect(dlg.reject)
        lay.addWidget(box)
        if not dlg.exec():
            return
        checked = [lst.item(i).data(Qt.ItemDataRole.UserRole)
                   for i in range(lst.count())
                   if lst.item(i).checkState() == Qt.CheckState.Checked]
        if not checked:
            # provider 语义：None=全部、空集=不发布任何项目。全不选必须传空集，
            # 以前这里把空集也归成 None，用户以为关掉了分享、实际把全部项目发了出去。
            self._scope_ids = set()
            self.btn_scope.setText("分享范围：未选项目（不发布）")
        elif len(checked) == len(self._all_projects):
            self._scope_ids = None
            self.btn_scope.setText("分享范围：全部项目")
        else:
            self._scope_ids = set(checked)
            self.btn_scope.setText(f"分享范围：已选 {len(checked)} 个项目")
        self._restart()

    def _new_snapshot(self) -> dict | None:
        # 故意不用 Worker：主程序 SQLite 连接通常绑定 UI 线程，跨线程读取会报错。
        try:
            snapshot = self.snapshot_provider(self._scope_ids)
            if not isinstance(snapshot, dict):
                raise TypeError("snapshot_provider 必须返回 dict")
            return snapshot
        except Exception:                       # noqa: BLE001 桌面只显示通用原因
            self.lb_state.setText("数据暂时无法更新；已保留上一份可用快照。")
            self.lb_state.setStyleSheet(f"font-size: 12px; color: {C['danger']};")
            return None

    def _start(self) -> None:
        snapshot = self._new_snapshot()
        if snapshot is None:
            self.btn_copy.setEnabled(False)
            return
        try:
            self.server.stop()
            self.server.update_snapshot(snapshot)
            url = self.server.start()
        except (OSError, ValueError, TypeError):
            self.server.stop()
            self.lb_addr.setText("")
            self.qr.set_text("")
            self.lb_state.setText("服务启动失败，请检查防火墙或端口占用后重试。")
            self.lb_state.setStyleSheet(f"font-size: 12px; color: {C['danger']};")
            self.btn_copy.setEnabled(False)
            return
        self.qr.set_text(url)
        self.lb_addr.setText(url)
        scope = "仅本机可访问" if all(ip.startswith("127.") for ip in self.server.binds) \
            else "监听 " + "、".join(self.server.binds)
        qr_note = "" if self.qr._matrix else "；二维码组件缺失，请复制地址"
        self.lb_state.setText(f"只读服务运行中 · {scope}{qr_note}")
        self.lb_state.setStyleSheet(f"font-size: 12px; color: {C['success']};")
        self.lb_updated.setText("快照生成时间：" + str(snapshot.get("generated_at", "")).replace("T", " "))
        self.btn_copy.setEnabled(True)
        self._timer.start()

    def _restart(self) -> None:
        self._timer.stop()
        self.server.stop()
        self._start()

    def _update_snapshot(self) -> None:
        if not self.server.running:
            return
        snapshot = self._new_snapshot()
        if snapshot is None:
            return
        try:
            self.server.update_snapshot(snapshot)
        except (TypeError, ValueError):
            self.lb_state.setText("快照格式不正确；已保留上一份可用数据。")
            return
        self.lb_updated.setText("快照生成时间：" + str(snapshot.get("generated_at", "")).replace("T", " "))

    def _copy_url(self) -> None:
        if not self.server.running:
            return
        QGuiApplication.clipboard().setText(self.server.url())
        self.btn_copy.setText("已复制")
        QTimer.singleShot(1500, lambda: self.btn_copy.setText("复制地址"))

    def closeEvent(self, ev):
        self._timer.stop()
        self.server.stop()
        super().closeEvent(ev)

    def reject(self):
        self._timer.stop()
        self.server.stop()
        super().reject()


__all__ = ["MobileDashboardDialog"]
