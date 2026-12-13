"""启用门户页面前的账号验证对话框。

只在用户于设置里主动开启「门户」页面时弹出：用门户账号密码真实登录一次，
成功后由调用方保存开关；失败就把门户的错误原因原样显示，绝不悄悄放行。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QLineEdit,
                               QPushButton, QVBoxLayout)

from projects_core.srm import ValeoClient
from projects_core.srm.settings import SrmConfig
from . import msg as Msg
from .theme import C
from .worker import Worker


class PortalVerifyDialog(QDialog):
    def __init__(self, root, parent=None):
        super().__init__(parent)
        self.setWindowTitle("验证门户账号")
        self.setModal(True)
        self.setMinimumWidth(420)
        self.root = root
        self.cfg = SrmConfig(root)
        self._worker = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 16)
        layout.setSpacing(10)

        tip = QLabel("开启「门户」页面需要先验证门户登录。\n"
                     "密码只保存在本机数据目录（加密），验证通过后立即显示该页面。")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        layout.addWidget(tip)

        row = QHBoxLayout()
        row.addWidget(QLabel("账号"))
        self.ed_user = QLineEdit(self.cfg.data.user or "")
        self.ed_user.setPlaceholderText("门户登录账号")
        row.addWidget(self.ed_user, 1)
        layout.addLayout(row)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("密码"))
        self.ed_pwd = QLineEdit(self.cfg.secret() or "")
        self.ed_pwd.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_pwd.setPlaceholderText("门户登录密码")
        row2.addWidget(self.ed_pwd, 1)
        layout.addLayout(row2)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        layout.addWidget(self.status)

        btns = QHBoxLayout()
        btns.addStretch()
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_ok = QPushButton("验证并开启")
        self.btn_ok.setDefault(True)
        self.btn_ok.clicked.connect(self._verify)
        btns.addWidget(self.btn_cancel)
        btns.addWidget(self.btn_ok)
        layout.addLayout(btns)

    def _verify(self):
        user = self.ed_user.text().strip()
        pwd = self.ed_pwd.text()
        if not user or not pwd:
            self.status.setText("请填写门户账号和密码")
            return
        self.btn_ok.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.status.setText("正在连接门户验证…")
        self._worker = Worker(ValeoClient(user, pwd).login)
        self._worker.done.connect(self._on_done)
        self._worker.start()

    def _on_done(self, _result, error):
        self.btn_ok.setEnabled(True)
        if error:
            self.status.setText(f"验证失败：{error}")
            return
        user = self.ed_user.text().strip()
        pwd = self.ed_pwd.text()
        self.cfg.data.user = user
        self.cfg.data.password = pwd
        note = self.cfg.save()
        if self.cfg.save_note:
            Msg.warn(self, "密码未能加密", self.cfg.save_note)
        self.accept()
