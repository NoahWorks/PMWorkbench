"""设置对话框：数据位置、LibreOffice 路径与一键下载安装。

CPK/PPK 报告的模板重算、收货单转 PDF 都依赖 LibreOffice。
多数情况能自动找到；找不到时可以在本页指定路径，或直接从国内镜像下载安装到
数据目录下的 _LibreOffice 子文件夹。
"""

from __future__ import annotations

import shutil
from pathlib import Path

import sqlite3

from PySide6.QtCore import QSettings, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QProgressBar, QPushButton, QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from projects_core import office, office_install
from projects_core import reminders
from projects_core import backup as Backup
from projects_core.backup import DATA_DIRS as CORE_DATA_DIRS
from projects_core.backup import FILES as BACKUP_FILES, latest, migrate_data
from projects_core.app_version import version_text
from projects_core.settings import AppSettings
from . import msg as Msg
from .msg import CardMessage
from .theme import C
from .worker import Worker

#: 更换数据位置时必须一起带走的子目录。核心层的 DATA_DIRS 是权威定义，
#: 这里只补它还没覆盖的部分；核心层补上之后本列表自动变成空操作。
EXTRA_DATA_DIRS = ["_回收站", "文件互传"]


def copy_extra_dirs(old_root, new_root) -> list[str]:
    """把核心层 DATA_DIRS 未覆盖、但必须跟着走的子目录复制到新位置。

    回收站里是「待恢复」的记录，文件互传里是手机收发过的文件：不跟着走的话，
    界面提示「已复制」而实际内容留在旧目录。返回复制过去的目录名。
    """
    old_root, new_root = Path(old_root), Path(new_root)
    done: list[str] = []
    for name in EXTRA_DATA_DIRS:
        if name in CORE_DATA_DIRS:
            continue                      # 核心层已覆盖，不重复复制
        src = old_root / name
        if not src.is_dir():
            continue
        try:
            shutil.copytree(src, new_root / name, dirs_exist_ok=True)
        except OSError:
            continue
        done.append(name)
    return done


class _TestSettings:
    """测试发送用的内存快照：只提供 get()，不写 settings.json。

    reminders.send_test 只读 reminder_kind / reminder_webhook，
    用当前输入框的值组一份快照即可，不必先把未确认的设置保存下来。
    """

    def __init__(self, values: dict):
        self._values = dict(values)

    def get(self, key, default=None):
        return self._values.get(key, default)


class SettingsDialog(QDialog):
    def __init__(self, settings: AppSettings, known: str | None = None, parent=None,
                 on_changed=None):
        super().__init__(parent)
        self.settings = settings
        self.on_changed = on_changed          # 回收站里恢复了数据后，通知外界刷新界面
        self._portal_guard = False
        # 门户开关：打开时记下原状。切换只改待生效状态并立即显示/隐藏，
        # 落盘推迟到「保存」；点「取消」恢复原状（见 _restore_portal）。
        self._portal_original = self._portal_enabled()
        self._portal_pending = self._portal_original
        self.worker: Worker | None = None
        self._test_worker: Worker | None = None
        self._detect_worker: Worker | None = None
        # 检测代次：改路径 / 浏览 / 再次检测都让旧的后台结果作废，回来时对不上就丢弃
        self._detect_gen = 0
        self._found: str | None = known
        #: 待生效的存储位置 (路径, 模式)。模式 switch = 直接更换，copy = 复制并更换。
        #: 写盘推迟到「保存」：点「取消」时完全不动。
        self._pending_root: tuple[str, str] | None = None
        self.setWindowTitle("设置")
        self.resize(660, 700)
        self.setMinimumWidth(600)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        outer.addWidget(scroll, 1)

        body = QWidget()
        scroll.setWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(10)

        # ---------- 资料储存位置 ----------
        layout.addWidget(self._h1("资料储存位置"))
        root_row = QHBoxLayout()
        self.root_label = QLabel(str(getattr(self.settings, "root", "") or "—"))
        self.root_label.setWordWrap(True)
        self.root_label.setStyleSheet(f"font-size: 13px; color: {C['text']};")
        root_row.addWidget(self.root_label, 1)
        self.btn_root = QPushButton("更换…")
        self.btn_root.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_root.clicked.connect(self._change_root)
        root_row.addWidget(self.btn_root)
        layout.addLayout(root_row)
        layout.addWidget(self._note("项目信息、CPK / PPK 报告、收货单、备注图片等全部保存在此目录下。"))
        warn = QLabel("更换位置时，如果新目录里没有数据，软件会询问是否把现有数据复制过去；"
                      "原目录中的内容始终保留，不会被删除。")
        warn.setWordWrap(True)
        warn.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        layout.addWidget(warn)

        # ---------- 数据安全 ----------
        layout.addWidget(self._h1("数据安全"))
        last = latest(self.settings.root)
        backup_txt = (f"最近一次自动备份：{last:%Y-%m-%d %H:%M}。" if last
                      else "下次启动软件时生成第一份备份。")
        layout.addWidget(self._note(
            "每次启动软件时，自动把项目库、发货台账、变更历史、待办和门户数据备份到此目录下的"
            f"「_备份」文件夹，保留最近 14 份。{backup_txt}"))
        safe_row = QHBoxLayout()
        self.btn_backup_dir = QPushButton("打开备份文件夹")
        self.btn_backup_dir.clicked.connect(self._open_backup_dir)
        self.btn_trash = QPushButton("回收站…")
        self.btn_trash.clicked.connect(self._open_trash)
        self.btn_restore = QPushButton("从备份恢复…")
        self.btn_restore.clicked.connect(self._open_restore)
        self.btn_verify = QPushButton("校验数据文件")
        self.btn_verify.setToolTip("检查索引库有没有损坏（只读，不会修改任何数据）")
        self.btn_verify.clicked.connect(self._verify_data)
        self.btn_diag = QPushButton("生成诊断包…")
        self.btn_diag.setToolTip("打包版本、环境、健康检查与最近日志，发给维护人员排查问题。")
        self.btn_diag.clicked.connect(self._make_diagnostics)
        for b in (self.btn_backup_dir, self.btn_restore, self.btn_verify, self.btn_diag,
                  self.btn_trash):
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        safe_row.addWidget(self.btn_backup_dir)
        safe_row.addWidget(self.btn_restore)
        safe_row.addWidget(self.btn_verify)
        safe_row.addWidget(self.btn_diag)
        safe_row.addWidget(self.btn_trash)
        safe_row.addStretch()
        layout.addLayout(safe_row)

        layout.addSpacing(8)

        # ---------- 门户页面 ----------
        layout.addWidget(self._h1("门户页面"))
        self.chk_portal = QCheckBox("显示「门户」页面（开启需验证门户登录）")
        self.chk_portal.setChecked(self._portal_original)
        self.chk_portal.toggled.connect(self._on_portal_toggled)
        layout.addWidget(self.chk_portal)
        layout.addWidget(self._note(
            "门户页面默认隐藏。开启时输入门户账号密码并联网验证，验证通过后立即显示；"
            "关闭只隐藏页面，已保存的登录信息保留。", faint=True))
        layout.addSpacing(8)

        # ---------- LibreOffice 路径 ----------
        layout.addWidget(self._h1("LibreOffice 路径"))
        layout.addWidget(self._note(
            "用于将收货单转换为 PDF，以及在开启下方校验选项时重算 CPK / PPK 模板。"
            "通常可自动检测；未检测到时可通过「浏览」选择 soffice.exe，"
            "或使用下方的下载安装功能。"))

        row = QHBoxLayout()
        self.path_edit = QLineEdit(self.settings.get("soffice_path", ""))
        self.path_edit.setObjectName("field")
        self.path_edit.setPlaceholderText("留空则自动检测")
        self.path_edit.textChanged.connect(self._on_path_edited)
        row.addWidget(self.path_edit, 1)
        self.btn_browse = QPushButton("浏览…")
        self.btn_browse.clicked.connect(self._browse)
        row.addWidget(self.btn_browse)
        self.btn_detect = QPushButton("重新检测")
        self.btn_detect.clicked.connect(lambda: self._detect())
        row.addWidget(self.btn_detect)
        layout.addLayout(row)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("font-size: 12px;")
        layout.addWidget(self.status)

        # ---------- 下载安装 ----------
        card = QFrame()
        card.setObjectName("card")
        card.setStyleSheet(f"QFrame#card {{ background: {C['card_alt']}; border: 1px solid {C['border']};"
                           f" border-radius: 8px; }}")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(16, 12, 16, 12)
        cl.setSpacing(8)
        cl.addWidget(self._note(
            "未安装时可在此下载官方安装包并自动安装，无需访问官网。"
            f"安装位置为数据目录下的 <b>{office_install.SUBDIR}</b> 文件夹，"
            "约占用 1 GB 空间。"))

        dl_row = QHBoxLayout()
        dl_row.setSpacing(8)
        dl_row.addWidget(QLabel("镜像"))
        self.cb_mirror = QComboBox()
        for name, _base in office_install.MIRRORS:
            self.cb_mirror.addItem(name, name)
        self.cb_mirror.setFixedWidth(132)
        dl_row.addWidget(self.cb_mirror)
        dl_row.addStretch()
        self.btn_install = QPushButton("下载并安装")
        # 不用主色：同一屏右下角「保存」才是主操作，两个蓝按钮会分不清主次
        self.btn_install.setToolTip("自动下载并安装 LibreOffice（仅 CPK 校验需要）")
        self.btn_install.clicked.connect(self._download_install)
        dl_row.addWidget(self.btn_install)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setToolTip("中止当前的下载或安装")
        self.btn_stop.clicked.connect(self._stop_download)
        self.btn_stop.setVisible(False)
        dl_row.addWidget(self.btn_stop)
        cl.addLayout(dl_row)

        self.bar = QProgressBar()
        self.bar.setFixedHeight(8)
        self.bar.setTextVisible(False)
        self.bar.setVisible(False)
        cl.addWidget(self.bar)
        self.dl_status = QLabel("")
        self.dl_status.setWordWrap(True)
        self.dl_status.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        self.dl_status.setVisible(False)
        cl.addWidget(self.dl_status)
        layout.addWidget(card)

        # ---------- 校验开关 ----------
        layout.addSpacing(4)
        self.chk_verify = QCheckBox("生成 CPK / PPK 报告后调用 LibreOffice 重算校验")
        self.chk_verify.setChecked(bool(self.settings.get("cpk_verify_office", False)))
        layout.addWidget(self.chk_verify)
        layout.addWidget(self._note(
            "关闭（默认）：由内置算法按模板口径计算能力值后直接写入模板，每份约 1 秒；"
            "开启：写完后调用 LibreOffice 重算并读回复核，每份约 1~3 分钟。"
            "两种方式的结果一致，开启仅用于额外复核。", faint=True))

        # ---------- 小数位升位开关 ----------
        layout.addSpacing(10)
        self.chk_upgrade = QCheckBox("小数位不足时自动升位（不勾选则严格按填写的位数生成）")
        self.chk_upgrade.setChecked(bool(self.settings.get("cpk_allow_upgrade", True)))
        layout.addWidget(self.chk_upgrade)
        layout.addWidget(self._note(
            "勾选（默认）：公差过窄时先把当前位数跑满 50 次，仍不合格才提高一位并在结果里标注。"
            "不勾选：严格按填写的位数生成，做不到即报错。", faint=True))

        # ---------- 到期提醒（企业微信 / 钉钉机器人） ----------
        layout.addSpacing(10)
        self.chk_remind = QCheckBox("节点到期推送到企业微信 / 钉钉群机器人")
        self.chk_remind.setChecked(bool(self.settings.get("reminder_enabled", False)))
        layout.addWidget(self.chk_remind)
        self.chk_mute = QCheckBox("暂停自动推送（静音；配置保留，手动测试仍可发送）")
        self.chk_mute.setChecked(bool(self.settings.get("reminder_muted", False)))
        layout.addWidget(self.chk_mute)
        slot_row = QHBoxLayout()
        slot_row.setSpacing(12)
        slot_row.addWidget(QLabel("推送时段"))
        self.chk_morning = QCheckBox("08:30 今日必办")
        self.chk_noon = QCheckBox("13:30 临期与变化")
        self.chk_evening = QCheckBox("17:00 收尾预排")
        for key, chk in (("morning", self.chk_morning), ("noon", self.chk_noon),
                         ("evening", self.chk_evening)):
            chk.setChecked(bool(self.settings.get(f"reminder_{key}", True)))
            slot_row.addWidget(chk)
        slot_row.addStretch()
        layout.addLayout(slot_row)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("渠道"))
        self.kind_combo = QComboBox()
        self.kind_combo.addItem("企业微信", "wecom")
        self.kind_combo.addItem("钉钉", "dingtalk")
        self.kind_combo.addItem("PushPlus（微信）", "pushplus")
        self.kind_combo.addItem("Server酱（微信）", "serverchan")
        cur_kind = str(self.settings.get("reminder_kind", "wecom") or "wecom")
        self.kind_combo.setCurrentIndex(max(0, self.kind_combo.findData(cur_kind)))
        self.kind_combo.currentIndexChanged.connect(self._on_kind_changed)
        row.addWidget(self.kind_combo)
        row.addSpacing(12)
        row.addWidget(QLabel("提前"))
        self.days_spin = QSpinBox()
        self.days_spin.setRange(1, 30)
        self.days_spin.setSuffix(" 天")
        try:
            self.days_spin.setValue(int(self.settings.get("reminder_days", 3)))
        except (TypeError, ValueError):
            self.days_spin.setValue(3)
        row.addWidget(self.days_spin)
        row.addStretch()
        self.btn_test_remind = QPushButton("发送测试")
        self.btn_test_remind.clicked.connect(self._test_reminder)
        row.addWidget(self.btn_test_remind)
        self.btn_help_remind = QPushButton("如何配置？")
        self.btn_help_remind.clicked.connect(self._open_push_help)
        row.addWidget(self.btn_help_remind)
        layout.addLayout(row)
        self.remind_edit = QLineEdit(str(self.settings.get("reminder_webhook", "") or ""))
        self._on_kind_changed()
        layout.addWidget(self.remind_edit)
        self.remind_status = QLabel("")
        self.remind_status.setWordWrap(True)
        self.remind_status.setStyleSheet(f"font-size: 12px; color: {C['text_faint']};")
        layout.addWidget(self.remind_status)
        layout.addWidget(self._note(
            "每天最多三条：08:30 今日必办（逾期+今天到期）、13:30 临期与变化"
            "（1~3 天内）、17:00 收尾预排（4~7 天内）。同一条节点当天只出现一次，"
            "某时段没有内容就不发。软件运行期间每 10 分钟检查一次；地址只存在数据目录的 "
            "settings.json，不会上传到别处。", faint=True))

        # 更新源固定在开发者仓库（updatecheck.DEFAULT_REPO），界面上不给改，避免用户
        # 误填其它地址后从别处拉包；用户只决定“是否自动更新”和“多久检查一次”。
        self.chk_auto_install = QCheckBox("发现新版本后自动下载并安装（关闭则只提示，由你手动下载）")
        self.chk_auto_install.setChecked(bool(self.settings.get("update_auto_install", True)))
        layout.addWidget(self.chk_auto_install)
        row_int = QHBoxLayout()
        row_int.addWidget(QLabel("检查更新间隔"))
        self.cmb_check_hours = QComboBox()
        for hours, label in ((3, "每 3 小时"), (6, "每 6 小时"), (12, "每 12 小时"),
                             (24, "每天一次"), (72, "每 3 天"), (168, "每周一次")):
            self.cmb_check_hours.addItem(label, hours)
        current = int(self.settings.get("update_check_hours", 6) or 6)
        idx = self.cmb_check_hours.findData(current)
        self.cmb_check_hours.setCurrentIndex(idx if idx >= 0 else 1)
        row_int.addWidget(self.cmb_check_hours)
        row_int.addStretch()
        layout.addLayout(row_int)
        layout.addWidget(self._note(
            "更新固定从开发者仓库检查，地址不对外开放；启动时会先检查一次，之后按上面的"
            "间隔在后台静默检查。自动更新关闭时，发现新版本只弹窗提示，不会下载。",
            faint=True))
        note = QLabel("模板位于数据目录的 <b>_模板</b> 文件夹，可直接替换为公司最新版本，软件升级时不会覆盖。")
        note.setWordWrap(True)
        note.setStyleSheet(f"font-size: 12px; color: {C['text_faint']};")
        layout.addSpacing(6)
        layout.addWidget(note)
        layout.addStretch()

        # ---------- 底部按钮 ----------
        btns = QHBoxLayout()
        btns.setContentsMargins(24, 20, 24, 18)
        self.ver_label = QLabel(version_text())
        self.ver_label.setStyleSheet(f"font-size: 12px; color: {C['text_faint']};")
        self.ver_label.setToolTip("软件版本号。反馈问题时请一并提供此号码。")
        self.ver_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        btns.addWidget(self.ver_label)
        btns.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("保存")
        ok.setObjectName("accent")
        ok.clicked.connect(self.accept)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        outer.addLayout(btns)

        self._detect(known)

    # ---------- 小工具 ----------
    @staticmethod
    def _h1(text: str) -> QLabel:
        lab = QLabel(text)
        lab.setStyleSheet("font-size: 17px; font-weight: 600;")
        return lab

    @staticmethod
    def _note(text: str, faint: bool = False) -> QLabel:
        lab = QLabel(text)
        lab.setWordWrap(True)
        lab.setStyleSheet(f"font-size: 12px; color: {C['text_faint'] if faint else C['text_sub']};")
        return lab

    # ---------- 数据位置 ----------
    def _change_root(self):
        """选择新的数据存储位置。只记录待生效的选择，写盘推迟到「保存」。

        新目录没有数据时，询问是否把现有数据复制过去；点「取消」则完全不动。
        """
        cur = str(getattr(self.settings, "root", "") or "")
        path = QFileDialog.getExistingDirectory(self, "选择新的数据存储位置", cur)
        if not path:
            return
        try:
            if Path(path).resolve() == Path(cur).resolve():
                Msg.info(self, "无需更换", "所选目录与当前存储位置相同。")
                return
        except OSError:
            pass
        has_data = any((Path(path) / name).is_file() for name in BACKUP_FILES)
        if has_data:
            if not Msg.ask(
                    self, "确认更换存储位置",
                    f"新的存储位置：\n{path}\n\n"
                    "该目录中已有数据，更换后软件将直接使用这个目录里的项目、报告和发货记录。\n\n"
                    "当前目录中的数据保持不变。\n\n确认更换？",
                    yes="更换", no="取消", danger=True):
                return
            mode = "switch"
        else:
            # 三选一：关闭窗口或按 Esc 都算取消，不能当成其中任何一种操作。
            # 默认按钮与键盘焦点落在「取消」上：回车不会直接执行。
            box = CardMessage(
                self, "更换存储位置",
                f"新的存储位置：\n{path}\n\n"
                "该目录中还没有数据。是否把当前的项目库、发货台账、变更历史、待办、门户数据、"
                "备注图片、回收站和文件互传的内容复制到新位置？\n\n"
                "「复制并更换」：新位置包含现有全部数据，当前目录的内容原样保留。\n"
                "「直接更换」：新位置作为空库使用。\n\n"
                "内置于数据目录的 LibreOffice 不会被复制，更换后请在下方重新检测或安装。",
                "ask", [("取消", 0), ("直接更换", 2), ("复制并更换", 1)], default=0)
            box.exec()
            if box.choice == 0:
                return
            mode = "copy" if box.choice == 1 else "switch"
        self._pending_root = (path, mode)
        self.root_label.setText(f"{path}\n（保存后生效）")
        self.root_label.setToolTip("点击「保存」后才会生效；点「取消」则不更换。")

    def _apply_pending_root(self):
        """执行待生效的存储位置更换。返回是否已生效。"""
        pending, self._pending_root = self._pending_root, None
        if pending is None:
            return False
        path, mode = pending
        cur = str(getattr(self.settings, "root", "") or "")
        copied: list[str] = []
        skipped: list[str] = []
        failed: list[str] = []
        if mode == "copy":
            report = getattr(Backup, "migrate_data_report", None)
            try:
                if callable(report):
                    copied, skipped, failed = report(cur, path)
                else:
                    copied = migrate_data(cur, path)
                copied += copy_extra_dirs(cur, path)
            except (OSError, sqlite3.Error) as exc:
                Msg.error(self, "复制未完成",
                          f"数据复制到新位置时出错：\n{exc}\n\n"
                          "存储位置没有更改，当前数据不受影响。")
                self.root_label.setText(cur)
                return False
            if failed:
                Msg.error(self, "复制未完成",
                          "以下内容没能复制到新位置：\n"
                          + "\n".join(failed[:8])
                          + ("\n……" if len(failed) > 8 else "")
                          + "\n\n存储位置没有更改，当前数据不受影响。")
                self.root_label.setText(cur)
                return False
        QSettings("PMWorkbench", "ProjectsModule").setValue("data_root", path)
        self.root_label.setText(path)
        if copied:
            extra = f"；另有 {len(skipped)} 项因新位置已有同名文件而跳过" if skipped else ""
            Msg.success(self, "存储位置已更新",
                        f"已把 {len(copied)} 项数据复制到新位置{extra}，原目录内容保留。\n\n"
                        "请关闭软件后重新打开，新的位置才会生效。")
        else:
            Msg.info(self, "存储位置已更新",
                     "已保存新的存储位置。请关闭软件后重新打开，新的位置才会生效。")
        return True

    def _portal_enabled(self) -> bool:
        value = self.settings.get("portal_visible", None)
        if value is None:
            try:
                from projects_core.srm.settings import SrmConfig
                value = SrmConfig(self.settings.root).configured
            except Exception:      # noqa: BLE001  配置读不出来按未启用
                value = False
        return bool(value)

    def _on_portal_toggled(self, checked: bool) -> None:
        if self._portal_guard:
            return
        if not checked:
            # 只记待生效状态并立即隐藏页面，不落盘；取消时恢复，保存时才写。
            self._portal_pending = False
            self._notify_portal(False)
            return
        # 勾选只是一次请求：先回退，验证通过后再真正打开
        self._portal_guard = True
        self.chk_portal.setChecked(False)
        self._portal_guard = False
        from .portal_verify_dialog import PortalVerifyDialog
        dlg = PortalVerifyDialog(self.settings.root, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        # 验证通过立即显示（保持原有预期），但落盘推迟到「保存」；
        # 点「取消」会把显示状态恢复成打开对话框时的原状。
        self._portal_pending = True
        self._portal_guard = True
        self.chk_portal.setChecked(True)
        self._portal_guard = False
        self._notify_portal(True)

    def _restore_portal(self) -> None:
        """取消/关窗：门户显示状态恢复成打开对话框时的原状，设置文件未曾改动。"""
        if self._portal_pending == self._portal_original:
            return
        self._portal_pending = self._portal_original
        self._portal_guard = True
        self.chk_portal.setChecked(self._portal_original)
        self._portal_guard = False
        self._notify_portal(self._portal_original)

    def _notify_portal(self, enabled: bool) -> None:
        shell = self.parent()
        setter = getattr(shell, "set_portal_enabled", None)
        if callable(setter):
            setter(enabled)
        page = getattr(shell, "pages", {}).get("srm") if shell else None
        refresh = getattr(page, "refresh", None)
        if callable(refresh):
            try:
                refresh()
            except Exception:      # noqa: BLE001  刷新失败不影响开关
                pass

    def _open_backup_dir(self):
        folder = Path(self.settings.root) / "_备份"
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _open_trash(self):
        from .trash_dialog import TrashDialog
        TrashDialog(self.settings.root, self, on_changed=self.on_changed).exec()

    def _verify_data(self):
        """U23：只读 quick_check，发现损坏时提示用备份恢复。"""
        import sqlite3
        from projects_core.database import DB_FILENAME
        path = Path(self.settings.root) / DB_FILENAME
        if not path.is_file():
            Msg.info(self, "尚无数据文件", "当前数据目录里还没有索引库，无需校验。")
            return
        try:
            conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
            try:
                rows = conn.execute("PRAGMA quick_check").fetchall()
            finally:
                conn.close()
            text = "; ".join(str(r[0]) for r in rows).strip()
            if text.lower() == "ok":
                Msg.info(self, "数据文件正常", "索引库自检通过，未发现损坏。")
            else:
                Msg.warn(self, "数据文件异常",
                         f"自检发现问题：\n{text or '未返回结果'}\n\n"
                         "建议先在「设置 → 数据安全」用「从备份恢复…」恢复最近一份正常备份，"
                         "再重新打开软件；原始文件保留在原地，未做修改。")
        except Exception as exc:      # noqa: BLE001  打不开文件/被占用都要给出中文原因
            from projects_core.errtext import explain
            Msg.error(self, "无法校验", explain(exc))

    def _open_restore(self):
        from .restore_dialog import RestoreDialog
        RestoreDialog(self.settings.root, self).exec()

    def _make_diagnostics(self):
        from projects_core import diagnostics
        self.btn_diag.setEnabled(False)
        self.btn_diag.setText("正在生成…")
        # 完成回调接绑定方法并排队到主线程：接闭包没有接收者对象，
        # 跨线程连接类型由发送方决定，可能在子线程里直接改控件/弹窗。
        self._diag_worker = Worker(diagnostics.build_bundle,
                                   self.settings.root, self.settings)
        self._diag_worker.done.connect(self._on_diag_done,
                                       Qt.ConnectionType.QueuedConnection)
        self._diag_worker.start()

    def _on_diag_done(self, path, err=None):
        self.btn_diag.setEnabled(True)
        self.btn_diag.setText("生成诊断包…")
        if err:
            Msg.error(self, "诊断包生成失败", f"打包时出错：\n{err}")
            return
        if path is None:
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))
        Msg.success(self, "诊断包已生成",
                    f"已保存到：\n{path}\n\n"
                    "把这个文件发给维护人员即可；设置里的 webhook 等敏感值不会被写入。")

    # ---------- 检测 ----------
    def _detect(self, known: str | None = None):
        """known：外面已经找到的路径，避免一打开对话框就重复全盘扫描。

        全盘扫描和读版本号（起子进程）都慢，放到后台线程，打开对话框不再卡住；
        手填路径的存在性检查可同步快速出结果，但版本号同样后台查。
        """
        self._detect_gen += 1
        gen = self._detect_gen
        typed = self.path_edit.text().strip().strip('"')
        if typed and not Path(typed).exists():      # 手填但不存在：同步就能定论
            self._found = None
            self.btn_detect.setEnabled(True)
            self._show(False, "路径不存在，请通过「浏览」重新选择 soffice.exe")
            return
        # typed/known 非空时后台只查版本号；都为空才全盘扫描找路径
        self.btn_detect.setEnabled(False)
        self._show(None, "正在检测…")
        w = Worker(self._detect_bg, typed or known or "")
        w._detect_gen = gen      # 回调靠它认领：对不上当前代次就是过期结果
        w.done.connect(self._on_detect_done, Qt.ConnectionType.QueuedConnection)
        self._detect_worker = w
        w.start()

    @staticmethod
    def _detect_bg(preset: str):
        """子线程：找路径（preset 为空时全盘扫）+ 读版本号，一起做完再回主线程。"""
        found = preset or office.find_soffice("")
        return found, office.version(found) if found else ""

    def _on_detect_done(self, result, err):
        w = self.sender()
        if getattr(w, "_detect_gen", None) != self._detect_gen:
            return      # 用户已改路径/浏览/再次检测：旧结果丢弃，也不碰按钮状态
        self.btn_detect.setEnabled(True)
        found, ver = result if err is None and result else (None, "")
        self._found = found or None
        if found:
            self._show(True, f"已检测到 LibreOffice {ver}　{found}")
        else:
            self._show(False, "未检测到 LibreOffice。CPK / PPK 报告不受影响（由内置算法按模板口径计算）；"
                              "收货单 PDF 无法生成，如需该功能请安装或手动指定路径。")

    def _on_path_edited(self, *_args):
        """路径被改（手填或浏览回填）：正在跑的检测作废，旧状态不再冒充当前路径的结论。

        浏览回填后会紧接着 _detect()，状态会被「正在检测…」覆盖，不受影响。
        """
        self._detect_gen += 1
        btn = getattr(self, "btn_detect", None)
        if btn is not None:
            btn.setEnabled(True)
        if getattr(self, "status", None) is not None:
            self._show(None, "路径已修改，点击「重新检测」确认")

    def _show(self, ok: bool | None, text: str):
        self.status.setText(text)
        color = C['text_sub'] if ok is None else C['success'] if ok else C['danger']
        self.status.setStyleSheet(f"font-size: 12px; color: {color};")

    def _browse(self):
        start = ""
        cur = self.path_edit.text().strip().strip('"')
        if cur:
            start = str(Path(cur) if Path(cur).is_dir() else Path(cur).parent)
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 LibreOffice 可执行文件", start, "可执行文件 (soffice.exe soffice);;所有文件 (*)")
        if path:
            self.path_edit.setText(path)
            self._detect()

    # ---------- 下载安装 ----------
    def _download_install(self):
        if self.worker is not None and self.worker.isRunning():
            return
        if not Msg.ask(
                self, "下载并安装 LibreOffice",
                "将从所选镜像下载官方安装包（约 360 MB），并自动安装到数据目录下的 "
                f"{office_install.SUBDIR} 文件夹。\n\n"
                "下载时间取决于网速，安装过程可能弹出系统权限提示。是否继续？",
                yes="开始下载", no="取消"):
            return

        self.btn_install.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_stop.setVisible(True)
        self.bar.setVisible(True)
        self.bar.setRange(0, 0)                     # 未知总量时滚动
        self.dl_status.setVisible(True)
        self.dl_status.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        self.dl_status.setText("正在连接镜像…")

        mirror = self.cb_mirror.currentData()
        # bind_progress：把 progress / cancelled 接到线程上。ensure 已支持这两个参数，
        # 早先没传，界面上既没有进度也停不下来
        self.worker = Worker(office_install.ensure, Path(self.settings.root), mirror)
        self.worker.bind_progress()
        self.worker.progress.connect(self._on_dl_progress,
                                     Qt.ConnectionType.QueuedConnection)
        self.worker.done.connect(self._on_dl_done,
                                 Qt.ConnectionType.QueuedConnection)
        self.worker.start()

    def _stop_download(self):
        """中止下载或安装：只发停止信号，真正的收尾在 _on_dl_done 里。"""
        w = self.worker
        if w is None:
            return
        try:
            if not w.isRunning():
                return
        except RuntimeError:
            return
        w.cancel.set()
        self.btn_stop.setEnabled(False)
        self.dl_status.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
        self.dl_status.setText("正在停止…")

    def _cancel_worker(self, wait_ms: int = 8000) -> bool:
        """取消下载或安装并等它真正结束。返回 True 表示已经停稳，可以关窗口。"""
        w = self.worker
        if w is None:
            return True
        try:
            if not w.isRunning():
                return True
        except RuntimeError:
            return True
        w.cancel.set()
        try:
            w.wait(wait_ms)
            return not w.isRunning()
        except RuntimeError:
            return True

    def _on_dl_progress(self, done: int, total: int, text: str):
        if total > 0:
            if self.bar.maximum() != total:
                self.bar.setRange(0, total)
            self.bar.setValue(done)
        size = f"{done / 1048576:.1f} MB" if done else "0 MB"
        if total > 0:
            size += f" / {total / 1048576:.1f} MB"
        self.dl_status.setText(f"{text}　已下载 {size} {self._pct(done, total)}".strip())

    @staticmethod
    def _pct(done: int, total: int) -> str:
        if total <= 0:
            return ""
        return f"（{done * 100 // total}%）"

    def _on_dl_done(self, result, error):
        self.btn_install.setEnabled(True)
        self.btn_stop.setVisible(False)
        self.bar.setVisible(False)
        if error is not None:
            self.dl_status.setStyleSheet(f"font-size: 12px; color: {C['danger']};")
            text = str(error)
            if isinstance(error, office_install.Cancelled):
                text = "已取消"
                self.dl_status.setStyleSheet(f"font-size: 12px; color: {C['text_sub']};")
            self.dl_status.setText(f"安装未完成：{text}")
            return
        exe = str(result)
        self.path_edit.setText(exe)
        self._found = exe
        self.dl_status.setStyleSheet(f"font-size: 12px; color: {C['success']};")
        self.dl_status.setText(f"安装完成：{exe}")
        self._show(True, f"已检测到 LibreOffice {office.version(exe)}　{exe}")
        Msg.success(self, "安装完成",
                    "LibreOffice 已安装并自动填入路径，点击「保存」后生效。")

    def _reminder_values(self) -> None:
        """把提醒区的当前输入写回 settings.json（只在点「保存」时调用）。

        AppSettings.set() 每次都会落盘，所以测试发送绝不能走这里；
        update_auto_check 界面上没有开关，也不能在这里写死 True 覆盖用户原有选择。
        """
        url = self.remind_edit.text().strip()
        self.settings.set("reminder_enabled", bool(self.chk_remind.isChecked()))
        self.settings.set("reminder_muted", bool(self.chk_mute.isChecked()))
        self.settings.set("reminder_kind", str(self.kind_combo.currentData() or "wecom"))
        self.settings.set("reminder_webhook", url)
        self.settings.set("reminder_days", int(self.days_spin.value()))
        self.settings.set("reminder_morning", bool(self.chk_morning.isChecked()))
        self.settings.set("reminder_noon", bool(self.chk_noon.isChecked()))
        self.settings.set("reminder_evening", bool(self.chk_evening.isChecked()))
        self.settings.set("update_auto_install", bool(self.chk_auto_install.isChecked()))
        self.settings.set("update_check_hours", int(self.cmb_check_hours.currentData() or 6))

    def _test_reminder(self):
        # 测试发送只用当前输入组内存快照，不保存未确认的设置；
        # 点「取消」后提醒/更新设置应与打开对话框时完全一致。
        kind = str(self.kind_combo.currentData() or "wecom")
        text = self.remind_edit.text().strip()
        if kind in ("wecom", "dingtalk") and not text.lower().startswith("http"):
            self.remind_status.setText("请先填写以 http(s):// 开头的机器人 webhook 地址。")
            self.remind_edit.setFocus()
            return
        if kind in ("pushplus", "serverchan") and not text:
            self.remind_status.setText("请先填写 PushPlus token 或 Server酱 SendKey。")
            self.remind_edit.setFocus()
            return
        if self._test_worker is not None and self._test_worker.isRunning():
            return
        self.btn_test_remind.setEnabled(False)
        self.remind_status.setText("正在发送测试消息……")
        snapshot = _TestSettings({
            "reminder_kind": kind,
            "reminder_webhook": text,
        })
        self._test_worker = Worker(reminders.send_test, snapshot)
        self._test_worker.done.connect(self._on_test_done,
                                       Qt.ConnectionType.QueuedConnection)
        self._test_worker.start()

    def _on_kind_changed(self, *_a):
        """渠道变了，输入框的占位说明跟着变，避免让人猜该填 URL 还是 token。"""
        kind = str(self.kind_combo.currentData() or "wecom")
        edit = getattr(self, "remind_edit", None)
        if edit is None:
            return
        if kind == "pushplus":
            edit.setPlaceholderText("粘贴 PushPlus 的 token（32 位字符，注册后个人中心可复制）")
        elif kind == "serverchan":
            edit.setPlaceholderText("粘贴 Server酱 的 SendKey（SCT 开头）")
        elif kind == "dingtalk":
            edit.setPlaceholderText("https://oapi.dingtalk.com/robot/send?access_token=…")
        else:
            edit.setPlaceholderText("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…")

    def _open_push_help(self):
        """打开随包的图文配置说明；文件不在时退回打开 docs 目录。"""
        base = Path(__file__).resolve().parent.parent
        doc = base / "docs" / "推送配置说明.md"
        target = doc if doc.is_file() else base / "docs"
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _on_test_done(self, result, err):
        self.btn_test_remind.setEnabled(True)
        if err is not None:
            self.remind_status.setText(f"测试失败：{err}")
            return
        ok, problem = result if result else (False, "没有返回结果")
        if not ok:
            self.remind_status.setText(f"测试失败：{problem}")
            return
        self.remind_status.setText("已发送一条测试消息，请到群里确认收到。")

    # ---------- 保存 ----------
    def accept(self):
        if self.worker is not None and self.worker.isRunning():
            if not Msg.ask(self, "LibreOffice 仍在处理",
                           "LibreOffice 的下载或安装还没有结束。\n\n"
                           "选择「停止并保存」会中止当前下载或安装，已下载的部分下次可以续传。\n\n是否停止并保存？",
                           yes="停止并保存", no="继续等待"):
                return
            if not self._cancel_worker():
                Msg.warn(self, "仍在停止",
                         "LibreOffice 的下载或安装仍在停止中，暂时不能保存。\n\n"
                         "请稍候再试；如长时间没有响应，可先停止下载再关闭本窗口。")
                return
        self._apply_pending_root()
        # 门户开关到保存时才落盘（切换时只改了显示状态）
        self.settings.set("portal_visible", bool(self._portal_pending))
        self._portal_original = self._portal_pending
        self.settings.set("soffice_path", self.path_edit.text().strip().strip('"'))
        self.settings.set("cpk_verify_office", bool(self.chk_verify.isChecked()))
        self.settings.set("cpk_allow_upgrade", bool(self.chk_upgrade.isChecked()))
        self._reminder_values()
        super().accept()

    def reject(self):
        # 关窗后不得继续下载并安装：先取消并等它真正结束
        if not self._cancel_worker():
            Msg.warn(self, "仍在停止",
                     "LibreOffice 的下载或安装仍在停止中，暂时不能关闭窗口。\n\n"
                     "请稍候再试。")
            return
        self._pending_root = None          # 取消：待生效的存储位置一并作废
        self._restore_portal()             # 取消：门户显示恢复原状（未曾落盘）
        super().reject()

    def closeEvent(self, event):  # noqa: N802  Qt 接口名
        if not self._cancel_worker():
            event.ignore()
            Msg.warn(self, "仍在停止",
                     "LibreOffice 的下载或安装仍在停止中，暂时不能关闭窗口。\n\n"
                     "请稍候再试。")
            return
        self._pending_root = None
        self._restore_portal()
        super().closeEvent(event)
