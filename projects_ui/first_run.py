"""首启引导：选择数据根目录（Win11 风格卡片对话框）。"""

from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QVBoxLayout,
)

from . import msg as Msg
from .theme import C, FS, H, build_qss


def check_dir(path) -> str | None:
    """校验目录「能创建、能写入」。可用返回 None，不可用返回具体原因。

    做法：先建目录（不存在才建），再实际写一个临时文件并删掉。
    不存在的盘符、无权限的目录、路径上被文件挡住，都会在这里被拦住，
    不会等到后面弹一个通用报错再退出。
    """
    try:
        target = Path(str(path).strip())
    except (TypeError, ValueError):
        return "路径格式不正确，请重新选择。"
    if not str(target):
        return "尚未选择资料储存位置。"
    try:
        if target.exists() and not target.is_dir():
            return "所选位置是一个文件，不是文件夹。"
        target.mkdir(parents=True, exist_ok=True)
    except FileNotFoundError:
        return "路径不存在：盘符或上级文件夹不存在，请重新选择。"
    except PermissionError:
        return "没有权限在该位置创建文件夹，请换一个位置。"
    except OSError as exc:
        return f"无法创建该文件夹：{exc.strerror or exc}"
    probe = target / f".pmwb_write_test_{os.getpid()}.tmp"
    try:
        with probe.open("wb") as f:
            f.write(b"0")
    except PermissionError:
        return "该文件夹没有写入权限，请换一个位置。"
    except OSError as exc:
        return f"该文件夹无法写入：{exc.strerror or exc}"
    finally:
        try:
            probe.unlink()
        except OSError:
            pass
    return None


class FirstRunDialog(QDialog):
    """返回：root_path（未选择为 None）、fill_demo: bool"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("PMWorkbench 项目模块 · 初始化")
        self.setModal(True)
        self.setMinimumWidth(520)
        self.setStyleSheet(build_qss())

        self.root_path: Path | None = None
        self.fill_demo = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(32, 28, 32, 24)
        layout.setSpacing(14)

        title = QLabel("欢迎使用 PMWorkbench 项目模块")
        title.setStyleSheet("font-size: 17px; font-weight: 600; border: none;")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)

        desc = QLabel(
            "请先选定资料储存位置：项目信息、CPK / PPK 报告、收货单等\n"
            "全部保存在此目录下，各模块各有独立子目录。\n"
            "每次启动软件时，会把项目库、发货台账、变更历史、待办和门户数据，\n"
            "连同备注图片、生成的报告与收货单、模板一起备份到其中的「_备份」文件夹，"
            "保留最近 14 份；以后更换位置时，可选择把数据一并复制过去。")
        desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        desc.setStyleSheet(f"font-size: 13px; color: {C['text_sub']}; border: none;")
        layout.addWidget(desc)

        path_row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setObjectName("field")
        self.path_edit.setPlaceholderText("选择资料储存位置，如：D:\\PMWorkbench 数据")
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse)
        # 改了输入就撤掉上次的红框/错误提示，否则改对了还是一片红，用户以为仍不可用
        self.path_edit.textChanged.connect(self._clear_path_error)
        path_row.addWidget(self.path_edit, 1)
        path_row.addWidget(browse)
        layout.addLayout(path_row)

        self.err_label = QLabel("")
        self.err_label.setTextFormat(Qt.TextFormat.PlainText)
        self.err_label.setStyleSheet(
            f"color: {C['danger']}; font-size: {FS['caption']}px; border: none;")
        self.err_label.setVisible(False)
        layout.addWidget(self.err_label)

        self.demo_check = QCheckBox("目录为空时填充演示数据（推荐）")
        self.demo_check.setChecked(True)      # 标了「推荐」就默认勾上，否则用户根本注意不到
        layout.addWidget(self.demo_check)

        btns = QHBoxLayout()
        btns.addStretch()
        ok = QPushButton("开始使用")
        ok.setObjectName("accent")
        ok.setFixedHeight(H["md"])
        ok.clicked.connect(self._confirm)
        btns.addWidget(ok)
        layout.addLayout(btns)

    def _browse(self):
        path = QFileDialog.getExistingDirectory(self, "选择资料储存位置")
        if path:
            self.path_edit.setText(path)

    def _clear_path_error(self, *_args):
        self.path_edit.setStyleSheet("")
        self.err_label.setVisible(False)

    def _mark_path_error(self, message: str):
        # 只写 border-color 时边框粗细/样式要靠全局 QSS 兜底，不同平台表现不一；
        # 这里写全 border，红框一定看得见（其余底色/圆角仍走全局样式）
        self.path_edit.setStyleSheet(f"border: 1px solid {C['danger']};")
        self.err_label.setText(message)
        self.err_label.setVisible(True)

    def _confirm(self):
        text = self.path_edit.text().strip()
        if not text:
            self._mark_path_error("请先选择资料储存位置")
            self.path_edit.setFocus()
            return
        # 手输相对路径必须先转绝对路径再保存：相对路径按当前工作目录解析，
        # 下次从别的快捷方式/目录启动就会指向另一个文件夹，数据像丢了一样
        target = Path(text).expanduser()
        if not target.is_absolute():
            target = (Path.cwd() / target).resolve()
        # 选完就校验「能创建、能写入」：不通过只提示原因并让用户重选，不退出软件
        problem = check_dir(target)
        if problem is not None:
            self._mark_path_error(f"该位置不可用：{problem}")
            Msg.warn(self, "无法使用该位置",
                     f"所选位置不可用：\n{target}\n\n原因：{problem}\n\n"
                     "请重新选择一个可以创建文件夹、并且可以写入的位置。")
            return
        self._clear_path_error()
        self.root_path = target
        self.fill_demo = self.demo_check.isChecked()
        self.accept()
