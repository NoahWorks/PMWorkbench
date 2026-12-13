"""Win11 Fluent Design 主题：配色、字体栈、QSS。

设计语言对标 Windows 11：
- 浅色 Mica 近似底色 #f3f3f3，白色卡片，8px 圆角
- 1px 低对比边框，去冗余框线；输入控件边框单独一档，保证 3:1 可辨识
- Accent #0067c0（Win11 默认强调色）
- Segoe UI Variable 字体栈（Windows 原生，沙箱/其他平台自动回退）

深色模式：LIGHT / DARK 两套色板，模块级 C 是「当前生效」的字典，
切换时原地更新（clear + update），所有 `from .theme import C` 的引用自动跟随。
切换后需要重建界面，因为各页在创建时把 C 的值求值写进了局部 setStyleSheet。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QProxyStyle, QPushButton, QRadioButton,
    QTableWidget, QToolButton,
)

# 中英混排要按「一个字体族同时含两种字形」来选，否则西文和中文各自回退到
# 不同字体，同一行里字母会比汉字高出一截（Nimbus Sans 的 cap 比中文面高）。
# Windows 走 Segoe UI Variable + 雅黑（系统调过比例），Linux 走鸿蒙黑体 /
# 思源黑体（西文字形和汉字同高）。
# 正文一律用 Text 光学字号：Display 那套字形是为 24px 以上的大字重画的
# （笔画更细、字距更紧），13px 正文用它会在低分屏上发虚。
# Display 只给 KPI 数字这类大字号用（FONT_DISPLAY）。
FONT_STACK = ('"Segoe UI Variable Text", "Segoe UI Variable", "Segoe UI", '
              '"Microsoft YaHei UI", "HarmonyHeiTi", "Source Han Sans CN VF", '
              '"Noto Sans CJK SC", "PingFang SC", sans-serif')

#: 仅用于 24px 以上的大字（KPI 数字、对话框主标题）
FONT_DISPLAY = ('"Segoe UI Variable Display", "Segoe UI Variable Text", "Segoe UI", '
                '"Microsoft YaHei UI", "HarmonyHeiTi", "Source Han Sans CN VF", '
                '"Noto Sans CJK SC", "PingFang SC", sans-serif')

LIGHT = {
    "bg":          "#f3f3f3",   # 窗口底（Mica 近似）
    "card":        "#ffffff",   # 卡片
    "card_alt":    "#fafafa",
    "border":      "#e5e5ea",   # 1px 细边框（装饰性，不承担识别职责）
    "border_soft": "#ededf1",   # 表格行线、网格
    "border_strong": "#dcdce2", # 卡片描边、分隔条
    "field":       "#ffffff",  # 输入框底色（浅色下与卡片同白，靠边框区分）
    "btn_border":  "#4a4a4a",  # 普通按钮边框（浅色：对白底 8.9:1）
    "control_border": "#8a8a94",  # 输入框/下拉框边框：对白底 3.56:1，满足 WCAG 1.4.11
    "control_hover":  "#6e6e78",  # 输入框悬停：对白底 4.6:1
    "text":        "#1b1b1f",   # 主文字
    "text_sub":    "#5c5c66",   # 次文字
    "text_faint":  "#6a6a72",   # 原 #8a8a94 对 #f3f3f3 只有 3.08:1，低于 WCAG AA 4.5
    "accent":      "#0067c0",
    "accent_hover":   "#0078d4",
    "accent_pressed": "#005a9e",
    "accent_soft": "#e8f1fb",   # 选中底色
    "on_accent":   "#ffffff",   # 强调色按钮上的文字
    "hover":       "#f0f0f4",
    "nav":         "#e9e9ee",   # 侧栏底
    "nav_hover":   "#dedee4",
    # ---- 语义色：成功 / 警示 / 危险，各配一个浅底 ----
    "success":     "#107c10",
    "success_soft": "#eaf6ea",
    "warn":        "#9a6100",   # 原 #a86a00 只有 4.00:1，调到 4.63
    "warn_soft":   "#fff4ce",
    "danger":      "#c42b1c",
    "danger_soft": "#fdecea",
    "on_danger":   "#ffffff",
    "danger_hover": "#d13438",
    "danger_pressed": "#a4262c",
    "accent_disabled": "#c9d6e4",
    # ---- 分隔线 / 网格 / 次要底色 ----
    "bg_alt":      "#f7f7f9",    # 表头底色、时间轴顶栏
    "track":       "#c8c8d0",    # 滚动条滑块
    "track_hover": "#a0a0aa",
}

#: Win11 深色。强调色改用亮蓝，按钮上的文字相应改深色（白字压在亮蓝上只有 1.8:1）。
DARK = {
    "bg":          "#202020",
    "card":        "#2b2b2b",
    "card_alt":    "#323232",
    "border":      "#3d3d3d",
    "border_soft": "#333333",
    "border_strong": "#4a4a4a",
    "field":       "#343434",  # 输入框底色：比卡片亮一档，1px 边框之外还有一层区分
    "btn_border":  "#7a7a84",  # 普通按钮边框：深色下 #4a4a4a 对卡片只有 1.5:1，看着像禁用
    "control_border": "#8a8a94",  # 对 #2b2b2b 为 3.97:1
    "control_hover":  "#a8a8b2",
    "text":        "#f2f2f2",   # 对 #2b2b2b 12.6:1
    "text_sub":    "#c8c8d0",   # 8.4:1
    "text_faint":  "#a0a0aa",   # 5.5:1
    "accent":      "#4cc2ff",
    "accent_hover":   "#6ed0ff",
    "accent_pressed": "#3aa8e0",
    "accent_soft": "#1c3d55",
    "on_accent":   "#10222e",   # 深色字压亮蓝：8.8:1
    "hover":       "#383838",
    "nav":         "#262626",
    "nav_hover":   "#333333",
    "success":     "#6ccb5f",
    "success_soft": "#1e3520",
    "warn":        "#ffd166",
    "warn_soft":   "#3d3218",
    "danger":      "#ff99a4",
    "danger_soft": "#3d2024",
    "on_danger":   "#3d0f14",
    "danger_hover": "#ffb3bc",
    "danger_pressed": "#e07d87",
    "accent_disabled": "#2a3a46",
    "bg_alt":      "#262626",
    "track":       "#4d4d4d",
    "track_hover": "#666666",
}

#: 当前生效的色板。**必须原地更新**，不要重新赋值，否则各模块 import 到的还是旧对象。
C = dict(LIGHT)

_dark = False


def is_dark() -> bool:
    return _dark


def set_scheme(name: str) -> None:
    """切换生效色板（"light" / "dark"）。只改数据，不碰界面。"""
    global _dark
    _dark = (name == "dark")
    C.clear()
    C.update(DARK if _dark else LIGHT)


_scheme_pref = "auto"      # 用户选择：auto / light / dark


def current_scheme() -> str:
    """用户选的是哪个（不是实际生效的那个）。"""
    return _scheme_pref


def resolve_scheme(pref: str) -> str:
    """把偏好解析成实际模式。auto 时读系统（Windows 深色模式 / 高对比度设置）。"""
    if pref in ("light", "dark"):
        return pref
    try:
        from PySide6.QtGui import QGuiApplication
        hints = QGuiApplication.styleHints()
        scheme = getattr(hints, "colorScheme", None)
        if callable(scheme) and scheme() == Qt.ColorScheme.Dark:
            return "dark"
    except Exception:
        pass
    return "light"


def apply_scheme_pref(app, pref: str) -> None:
    """设置偏好并立刻把色板切过去（界面重建由调用方负责）。"""
    global _scheme_pref
    _scheme_pref = pref if pref in ("auto", "light", "dark") else "auto"
    set_scheme(resolve_scheme(_scheme_pref))


def scheme_changed_needed() -> bool:
    """「跟随系统」时，系统当前的深浅色与生效中的色板是否已经不一致。

    外观选「跟随系统」后只在启动时解析一次的话，运行中系统切深浅色不会生效。
    系统发出切换通知时用这个函数判断要不要真的重建界面。
    """
    if _scheme_pref != "auto":
        return False
    return (resolve_scheme("auto") == "dark") != _dark

#: 文字色在白底上的对比度（WCAG 2.1）。改色时同步核对，AA 要求正文 4.5:1。
CONTRAST_ON_WHITE = {
    "text": 17.17, "text_sub": 6.61, "text_faint": 5.36,
    "accent": 5.67, "success": 5.37, "warn": 5.14, "danger": 5.66,
}

#: 交互态参数。Qt 的 QSS 没有 transition，动效要靠 QPropertyAnimation 做，
#: 这里只记录规范值，代码里按这个时长写。
MOTION = {"hover_ms": 150, "state_ms": 200, "enter_ms": 240}

# ---------- 字号阶梯：全软件只用这 7 级，禁止出现别的值（单位 px）----------
# 依据 ui-ux-pro-max「Typography」准则：模块化阶梯、不出现随机字号；
# 桌面端正文 13px（Windows 习惯，比 Web 的 16px 紧凑），最小 12px 不再往下。
FS = {
    "micro":   11,   # 仅用于表格内的角标、极窄处的单位
    "caption": 12,   # 表头、徽章、单位、辅助说明
    "body":    13,   # 正文：列表、表格、输入框、按钮
    "subtitle": 14,  # 区块标题（「零件」「特性规格」「变更历史」）
    "title":   17,   # 页面 / 项目详情主标题
    "display": 20,   # 对话框主标题、空态主文案
    "metric":  26,   # KPI 数字
    "metric_lg": 28,  # KPI 卡片主数字，比 metric 高一档
}

# ---------- 间距：4 的倍数，8 档 ----------
# 依据「Layout & Responsive」准则：统一比例尺，间距只用这几个值；
# 桌面高密度界面用 4/8/12/16 为主，20/24/32 留给区块之间。
SP = {"xxs": 2, "xs": 4, "sm": 8, "md": 12, "lg": 16, "xl": 20, "xxl": 24, "xxxl": 32}

# ---------- 圆角：4 档 ----------
RAD = {"xs": 4, "control": 6, "card": 8, "pill": 999}

# ---------- 表格行高（唯一来源） ----------
# 之前表格行高在 widgets.ROW_H、_TableTune.ROW、timeline_view.ROW_H 各写一套，
# 改一处漏两处。现在统一到这里，widgets 直接引用（对外仍是 widgets.ROW_H）。
TABLE_ROW_H = 32          # 普通表格行高：中文 13px 正文配 32px，能完整放下 24px 勾选框
TABLE_ROW_EDIT_H = 36     # 整格是编辑控件的表（CPK 特性表）要放下 34px 的下拉
TABLE_HEADER_H = 36       # 表头高

# ---------- 控件高度：三档，全软件只用这三个 ----------
# 依据「Touch & Interaction」：桌面端点击目标不低于 24px，主控件统一 32px。
H = {"sm": 26, "md": 32, "lg": 36}

# 状态徽章：文字色 / 底色（项目状态沿用 Web 版五态 + 未登记）
# 浅色底用深字，深色底用亮字；每个组合都按 4.5:1 核过。
_STATUS_LIGHT = {
    "在研":   ("#0067c0", "#e8f1fb"),   # 4.97
    "样件":   ("#6f4aa5", "#f2eefa"),   # 5.75
    "已认可": ("#107c10", "#eaf6ea"),   # 4.82
    "量产":   ("#107c10", "#eaf6ea"),
    "暂停":   ("#6a6a72", "#f0f0f0"),   # 5.43（原 #8a8a94 只有 3.00，漏改的一处）
    "已取消": ("#c42b1c", "#fdecea"),   # 4.95
    "未登记": ("#616161", "#f0f0f0"),   # 5.43
    # 零件成熟度（由门户事项推导，不落库）
    "IS":  ("#107c10", "#eaf6ea"),
    "OTS": ("#6f4aa5", "#f2eefa"),
    # 发货状态
    "计划中": ("#616161", "#f0f0f0"),
    "待发出": ("#0067c0", "#e8f1fb"),
    "已发出": ("#107c10", "#eaf6ea"),
    "已延误": ("#c42b1c", "#fdecea"),
}
_STATUS_DARK = {
    "在研":   ("#4cc2ff", "#1c3d55"),   # 5.2
    "样件":   ("#c4a5ff", "#2e2440"),   # 5.6
    "已认可": ("#6ccb5f", "#1e3520"),   # 6.7
    "量产":   ("#6ccb5f", "#1e3520"),
    "暂停":   ("#a0a0aa", "#333333"),   # 4.96
    "已取消": ("#ff99a4", "#3d2024"),   # 5.4
    "未登记": ("#c8c8d0", "#333333"),   # 7.4
    "IS":  ("#6ccb5f", "#1e3520"),
    "OTS": ("#c4a5ff", "#2e2440"),
    "计划中": ("#c8c8d0", "#333333"),
    "待发出": ("#4cc2ff", "#1c3d55"),
    "已发出": ("#6ccb5f", "#1e3520"),
    "已延误": ("#ff99a4", "#3d2024"),
}
DEFAULT_STATUS = ("#616161", "#f0f0f0")
_DEFAULT_STATUS_DARK = ("#c8c8d0", "#333333")


# 兼容旧名：外部只通过 status_colors() 取色，直接引用的地方已清理
STATUS_COLORS = _STATUS_LIGHT


def status_colors(status: str) -> tuple[str, str]:
    """按当前明暗模式取徽章配色。"""
    if _dark:
        return _STATUS_DARK.get(status, _DEFAULT_STATUS_DARK)
    return _STATUS_LIGHT.get(status, DEFAULT_STATUS)


# 调色板：样式表没有覆盖到的控件（复选框、进度条、滚动容器、弹出列表等）都从这里取色
_PALETTE_ROLES = {
    "Window": "bg",            "WindowText": "text",
    "Base": "card",            "AlternateBase": "card_alt",
    "Text": "text",            "Button": "card",
    "ButtonText": "text",      "Highlight": "accent",
    "HighlightedText": "on_accent", "ToolTipBase": "card",
    "ToolTipText": "text",     "PlaceholderText": "text_faint",
    "Light": "card",           "Midlight": "hover",
    "Mid": "border_strong",    "Dark": "track_hover",
    "Shadow": "text_faint",    "Link": "accent",
}


def palette() -> QPalette:
    """按当前模式生成调色板。

    浅色下固定不变：Windows 开深色模式时 Qt 会把系统调色板换成深色，
    样式表没覆盖到的区域就会变成近黑色（待办清单曾因此整块发黑）。
    现在深色由我们自己控制，两套色板都显式给全。
    """
    pal = QPalette()
    for role, key in _PALETTE_ROLES.items():
        pal.setColor(getattr(QPalette.ColorRole, role), QColor(C[key]))
    return pal


# 兼容旧名
light_palette = palette


class ClickStyle(QProxyStyle):
    """让所有可点控件在鼠标移上去时显示手型光标。

    Qt 默认只给少部分控件设手型，很多按钮、下拉框、勾选框移上去还是箭头，
    用户看不出这里能点。逐个控件 setCursor 容易漏（尤其动态创建的），
    在样式层统一处理：任何控件被 polish（创建/显示）时自动补上。
    已经显式设过其他光标的（如窗口边框拖拽）保持原样。
    """

    _CLICKABLE = (QPushButton, QToolButton, QComboBox, QCheckBox, QRadioButton)

    def polish(self, widget):  # noqa: N802  Qt 接口名
        super().polish(widget)
        if isinstance(widget, self._CLICKABLE):
            try:
                if widget.cursor().shape() == Qt.CursorShape.ArrowCursor:
                    widget.setCursor(Qt.CursorShape.PointingHandCursor)
            except RuntimeError:
                pass


def install_translator(app):
    """加载 Qt 自带的中文翻译。

    装了之后，输入框右键菜单（剪切 / 复制 / 粘贴 / 全选）、文件对话框、
    标准按钮等 Qt 内置文字都会变中文，不用逐个控件去改。
    """
    from PySide6.QtCore import QLibraryInfo, QTranslator
    if getattr(app, "_zh_translator", None) is not None:
        return app._zh_translator
    path = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    tr = QTranslator(app)
    if tr.load("qtbase_zh_CN", path):
        app.installTranslator(tr)
        app._zh_translator = tr       # 必须持有引用，否则被 Python 回收后翻译失效
    return tr


class _SmoothScroll(QObject):
    """表格 / 列表默认按「行」滚动（ScrollPerItem），拖滚动条时一格一格跳，
    手感极差。统一改成按像素滚动。用 Show 事件挂到所有 QAbstractItemView 上，
    不用逐个控件改。"""

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Type.Show and isinstance(obj, QAbstractItemView):
            try:
                if obj.verticalScrollMode() != QAbstractItemView.ScrollMode.ScrollPerPixel:
                    obj.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
                if obj.horizontalScrollMode() != QAbstractItemView.ScrollMode.ScrollPerPixel:
                    obj.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            except RuntimeError:
                pass
        return False


class _TableTune(QObject):
    """统一所有表格的行高与表头高度。

    QSS 的 ::item padding 只能决定下限，行高实际由 QTableWidget 的默认值决定，
    各页面创建时不写就是 30 左右，中文 13px 会被上下裁掉一点。
    这里在控件显示时统一设一次，已单独 setRowHeight 的行不受影响。
    """

    ROW = TABLE_ROW_H
    ROW_EDIT = TABLE_ROW_EDIT_H
    HEADER = TABLE_HEADER_H

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Type.Show and isinstance(obj, QTableWidget):
            try:
                row = self.ROW_EDIT if obj.objectName() == "editTable" else self.ROW
                vh = obj.verticalHeader()
                if vh.defaultSectionSize() != row:
                    vh.setDefaultSectionSize(row)
                hh = obj.horizontalHeader()
                if hh.height() != self.HEADER:
                    hh.setFixedHeight(self.HEADER)
            except RuntimeError:
                pass
        return False


def apply_theme(app, scheme: str | None = None) -> None:
    """给应用套用整套外观。所有入口（软件、截图、巡检、测试）统一调用这里，保证看到的是同一套。

    scheme 给 "light"/"dark" 时切到对应色板；不给则保持当前生效的那套。
    """
    install_translator(app)
    app.setStyle(ClickStyle("Fusion"))
    if scheme is not None:
        set_scheme(scheme)
    app.setPalette(palette())
    app.setStyleSheet(build_qss())
    if getattr(app, "_scroll_tuner", None) is None:
        tuner = _SmoothScroll(app)
        app._scroll_tuner = tuner          # 持有引用，否则被回收后过滤失效
        app.installEventFilter(tuner)
    if getattr(app, "_table_tune", None) is None:
        table_tune = _TableTune(app)
        app._table_tune = table_tune
        app.installEventFilter(table_tune)


#: 测试注入用：非空时强制使用该缩放比例（None = 读屏幕实际值）
_forced_dpr: float | None = None

#: 图标的逻辑尺寸。assets 里的源图是 12px，@2x 版是 24px
ICON_PX = 12


def ui_scale() -> float:
    """当前界面的缩放比例（125% → 1.25）。取不到时按 1.0。"""
    if _forced_dpr:
        return float(_forced_dpr)
    try:
        from PySide6.QtGui import QGuiApplication
        app = QGuiApplication.instance()
        screen = app.primaryScreen() if app is not None else None
        if screen is not None:
            return float(screen.devicePixelRatio() or 1.0)
    except Exception:      # noqa: BLE001  取不到就按 1 倍
        pass
    return 1.0


def icon_asset(name: str) -> str:
    """按缩放挑图标文件：125% 及以上用 @2x 版，否则用 1 倍版。

    项目里两套图都备好了，之前只用 1 倍图并把尺寸写死成 9px，高分屏上
    Qt 把 12px 的图缩小到 9px 再放大，边缘就发虚。
    """
    suffix = "@2x" if ui_scale() >= 1.25 else ""
    path = _res_path(f"assets/icons/{name}{suffix}.png")
    from pathlib import Path as _Path
    if not _Path(path).is_file():        # @2x 缺失时退回 1 倍，不显示空图标
        path = _res_path(f"assets/icons/{name}.png")
    return path


def _res_path(rel: str) -> str:
    """资源绝对路径（QSS 的 url() 必须给绝对路径，PyInstaller 下要跟随 _MEIPASS）。"""
    import sys
    from pathlib import Path as _P
    base = getattr(sys, "_MEIPASS", None)
    root = _P(base) if base else _P(__file__).resolve().parent.parent
    return (root / rel).as_posix()


_QSS_CACHE: dict[tuple, str] = {}


def build_qss() -> str:
    """整站样式表（按 色板 + 缩放 缓存，重复套用不再重新拼大字符串）。

    缓存键必须包含当前生效的色板和缩放：切换外观时 apply_scheme_pref() 会改全局
    色板，同时缩放在不同显示器上也可能不同，任一变化都要重新生成。
    """
    key = (_dark, ui_scale())
    qss = _QSS_CACHE.get(key)
    if qss is None:
        qss = _build_qss()
        _QSS_CACHE[key] = qss
        if len(_QSS_CACHE) > 8:          # 正常只会用到两三套，防御性上限
            _QSS_CACHE.clear()
    return qss


def _build_qss() -> str:
    """整站样式表（实际拼装；外部请调 build_qss 走缓存）。

    依据 ui-ux-pro-max 的准则组织：颜色/字号/间距/圆角全部走 token，
    组件按「按钮 → 输入 → 表格 → 导航 → 反馈」分组，每组前有分隔注释。
    改视觉只动上面的 token，不要在这里写死色值（滚动条等中性灰除外）。
    """
    # 图标按当前缩放取文件（125% 以上用 @2x），显示尺寸仍按逻辑像素给
    chevron = icon_asset("chevron-down-dark" if _dark else "chevron-down")
    check = icon_asset("check-dark" if _dark else "check")
    return f"""
* {{
    font-family: {FONT_STACK};
    color: {C['text']};
    font-size: {FS['body']}px;
}}
QMainWindow, QDialog {{
    background: {C['bg']};
}}

/* ================= 卡片 ================= */
/* 桌面软件不用投影，靠 1px 边框分层，避免高密度页面显得脏 */
QFrame#card, QFrame#cardClick {{
    background: {C['card']};
    border: 1px solid {C['border_strong']};
    border-radius: {RAD['card']}px;
}}
QFrame#cardClick:hover {{
    background: {C['card']};
    border-color: {C['accent']};
}}
/* KPI 卡片左侧强调条：数字染色在 26px 以上不够醒目，
   加一道 3px 竖条让「逾期 / 门户未完成」两块立刻跳出来 */
QFrame#card[tone="accent"] {{
    border-left: 3px solid {C['accent']};
    padding-left: 2px;
}}
QFrame#card[tone="danger"] {{
    border-left: 3px solid {C['danger']};
    padding-left: 2px;
}}
QFrame#cardClick[tone="danger"] {{
    border-left: 3px solid {C['danger']};
    padding-left: 2px;
}}
QFrame#flat {{
    background: transparent;
    border: none;
}}

/* 可点击的零件行 */
QLabel#partCell {{
    padding: 1px 4px;
    border-radius: {RAD['xs']}px;
}}
QLabel#partCell:hover {{
    background: {C['hover']};
}}

/* ================= 按钮 ================= */
/* 三档层级：primary（一个视图只一个）→ secondary（默认）→ quiet（工具条内联） */
QPushButton {{
    background: {C['card']};
    border: 1px solid {C['btn_border']};
    border-radius: {RAD['control']}px;
    padding: 0 {SP['md']}px;
    min-height: {H['md']}px;
    font-size: {FS['body']}px;
}}
QPushButton:hover {{ background: {C['hover']}; border-color: {C['control_hover']}; }}
QPushButton:pressed {{ background: {C['border']}; }}
QPushButton:disabled {{
    color: {C['text_faint']}; background: {C['card_alt']}; border-color: {C['border']};
}}
/* 键盘焦点必须看得见：只改边框颜色在深色下几乎不可辨，改成 2px 实线描边，
   同时把左右 padding 减 1 补偿，避免文字因边框变宽而挤动 */
QPushButton:focus {{
    border: 2px solid {C['accent']};
    padding: 0 {SP['md'] - 1}px;
}}
QPushButton#tiny:focus {{
    border: 2px solid {C['accent']};
    padding: 0 {SP['sm'] - 1}px;
}}
QPushButton#quiet:focus {{
    border: 2px solid {C['accent']}; color: {C['text']};
}}
QPushButton#dangerText:focus {{
    border: 2px solid {C['accent']}; padding: 0 13px;
}}

/* 表格行内的小按钮：默认按钮 min-height 32，塞进 32px 行会被裁掉上下边 */
QPushButton#tiny {{
    min-height: 22px; max-height: 22px; padding: 0 {SP['sm']}px;
    font-size: {FS['caption']}px; border-radius: 5px;
    border-color: {C['control_border']};
}}
QPushButton#tiny:hover {{ border-color: {C['accent']}; color: {C['accent']}; }}

QPushButton#accent {{
    background: {C['accent']};
    border: 1px solid {C['accent']};
    color: {C['on_accent']};
    font-weight: 600;
}}
QPushButton#accent:focus {{ border: 2px solid {C['text']}; }}
QPushButton#accent:hover {{ background: {C['accent_hover']}; border-color: {C['accent_hover']}; }}
QPushButton#accent:pressed {{ background: {C['accent_pressed']}; border-color: {C['accent_pressed']}; }}
QPushButton#accent:disabled {{
    background: {C['accent_disabled']}; border-color: {C['accent_disabled']}; color: {C['text_sub']};
}}

/* 工具条里的次要操作：无边框，悬停才显底 */
QPushButton#quiet {{
    background: transparent; border: 1px solid transparent; color: {C['text_sub']};
}}
QPushButton#quiet:hover {{ background: {C['hover']}; color: {C['text']}; }}
QPushButton#quiet:pressed {{ background: {C['border']}; }}

/* 老代码里用过 #primary / #ghost / #plain 三个没登记的 objectName：不补样式时
   这些按钮会静默退化成普通按钮（同屏出现「有主色/没主色」）。这里给它们
   起别名，统一指向 accent / quiet / 纯文字三档。 */
QPushButton#primary {{
    background: {C['accent']}; border: 1px solid {C['accent']};
    color: {C['on_accent']}; font-weight: 600;
}}
QPushButton#primary:hover {{ background: {C['accent_hover']}; border-color: {C['accent_hover']}; }}
QPushButton#primary:pressed {{ background: {C['accent_pressed']}; border-color: {C['accent_pressed']}; }}
QPushButton#primary:disabled {{
    background: {C['accent_disabled']}; border-color: {C['accent_disabled']}; color: {C['text_sub']};
}}
QPushButton#ghost {{
    background: transparent; border: 1px solid transparent; color: {C['text_sub']};
}}
QPushButton#ghost:hover {{ background: {C['hover']}; color: {C['text']}; }}
QPushButton#plain {{
    background: transparent; border: 1px solid transparent; color: {C['accent']};
    padding: 0 {SP['sm']}px; min-height: 0;
}}
QPushButton#plain:hover {{ color: {C['accent_hover']}; text-decoration: underline; }}

QPushButton#danger {{
    background: {C['danger']}; color: {C['on_danger']}; border: 1px solid {C['danger']};
}}
QPushButton#danger:hover {{ background: {C['danger_hover']}; border-color: {C['danger_hover']}; }}
QPushButton#danger:pressed {{ background: {C['danger_pressed']}; border-color: {C['danger_pressed']}; }}
/* 次要破坏性操作：默认描边按钮 + 红字，悬停才铺淡红底 */
/* 显式写全 border / padding / min-height：只覆盖 color 时按钮靠继承基础规则，
   实测「删除」这类短按钮的上下边框会被 min-height 与 setFixedHeight 的差值裁掉，
   看上去只有左右两条竖线 */
QPushButton#dangerText {{
    color: {C['danger']}; background: transparent;
    border: 1px solid {C['btn_border']}; border-radius: 6px;
    padding: 0 14px; min-height: 32px;
}}
QPushButton#dangerText:hover {{
    background: {C['danger_soft']}; border-color: {C['danger']}; color: {C['danger']};
}}
QPushButton#dangerText:pressed {{ background: {C['danger_soft']}; }}
QPushButton#dangerText:disabled {{ color: {C['text_faint']}; }}

/* ================= 输入 ================= */
/* focus 用 2px 内描边而不是外发光：QSS 改边框宽度会挤动文字，用 padding 补回来 */
QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QComboBox,
QDateEdit, QDateTimeEdit, QTimeEdit {{
    background: {C['field']};
    border: 1px solid {C['control_border']};
    border-radius: {RAD['control']}px;
    padding: 0 {SP['sm']}px;
    min-height: {H['md']}px;
    font-size: {FS['body']}px;
    selection-background-color: {C['accent_soft']};
    selection-color: {C['text']};
}}
QLineEdit:hover, QPlainTextEdit:hover, QSpinBox:hover, QDoubleSpinBox:hover,
QComboBox:hover, QDateEdit:hover, QDateTimeEdit:hover, QTimeEdit:hover {{
    border-color: {C['control_hover']};
}}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus,
QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus,
QDateEdit:focus, QDateTimeEdit:focus, QTimeEdit:focus {{
    border: 2px solid {C['accent']};
    padding: 0 {SP['sm'] - 1}px;
}}
QLineEdit:disabled, QPlainTextEdit:disabled, QSpinBox:disabled, QComboBox:disabled,
QDateEdit:disabled, QDateTimeEdit:disabled, QTimeEdit:disabled {{
    background: {C['card_alt']}; color: {C['text_faint']};
}}
QPlainTextEdit, QTextEdit {{
    padding: {SP['sm']}px {SP['sm']}px;
}}

/* 搜索框：胶囊形，左侧留图标位 */
QLineEdit#search {{
    border-radius: {H['md'] // 2}px;
    padding: 0 {SP['lg']}px 0 36px;
}}
QLineEdit#search:focus {{
    border: 2px solid {C['accent']};
    padding: 0 {SP['lg'] - 1}px 0 35px;
}}

QComboBox::drop-down {{
    subcontrol-origin: padding; subcontrol-position: center right;
    border: none; width: 16px; right: 2px;
}}
/* 不写 image 时 Fusion 会把箭头画在 padding 外侧、被边框裁掉，
   表现为「右边一块空白、看不到可以点」。这里显式给图。 */
QComboBox::down-arrow {{
    image: url({chevron});
    width: {ICON_PX}px; height: {ICON_PX}px;
}}
/* 日期框：原来没有任何规则，是系统原生直角灰框，与其它输入框不是一套外观。
   基础外观并入上面的输入控件分组，这里只补下拉按钮与日历弹窗。
   高度单独锁一档：日期框内部还有下拉按钮，Qt 给的最小高度比输入框多 3px（37 对 34），
   放在同一列里会一眼看出没对齐 */
QDateEdit, QDateTimeEdit, QTimeEdit {{
    min-height: {H['md']}px; max-height: {H['md']}px;
}}
QDateEdit::drop-down, QDateTimeEdit::drop-down, QTimeEdit::drop-down {{
    subcontrol-origin: padding; subcontrol-position: center right;
    border: none; width: 22px; right: 2px;
}}
QDateEdit::down-arrow, QDateTimeEdit::down-arrow, QTimeEdit::down-arrow {{
    image: url({chevron});
    width: {ICON_PX}px; height: {ICON_PX}px;
}}
/* 日历弹窗本身也走统一配色 */
QCalendarWidget QWidget {{ alternate-background-color: {C['card_alt']}; }}
QCalendarWidget QAbstractItemView:enabled {{
    background: {C['card']}; color: {C['text']};
    selection-background-color: {C['accent_soft']}; selection-color: {C['text']};
}}
QCalendarWidget QToolButton {{
    background: transparent; border: none; color: {C['text']};
    padding: 2px 6px; border-radius: {RAD['xs']}px;
}}
QCalendarWidget QToolButton:hover {{ background: {C['hover']}; }}
QComboBox QAbstractItemView {{
    background: {C['card']}; border: 1px solid {C['border_strong']};
    border-radius: {RAD['control']}px;
    selection-background-color: {C['accent_soft']};
    selection-color: {C['text']}; outline: none;
}}
QComboBox QAbstractItemView::item {{ padding: 5px {SP['md']}px; min-height: 24px; }}
QComboBox QAbstractItemView::item:hover {{ background: {C['hover']}; }}

/* ================= 勾选 ================= */
/* 指示器保持 18px，整行给到 24px：鼠标不用精准点那个小方块 */
QCheckBox, QRadioButton {{
    font-size: {FS['body']}px; spacing: {SP['sm']}px; min-height: 28px;
}}
QCheckBox:hover, QRadioButton:hover {{ color: {C['accent']}; }}
QCheckBox:disabled, QRadioButton:disabled {{ color: {C['text_faint']}; }}
/* 勾选类控件聚焦时整行文字加粗变色，指示器本身不可单独聚焦 */
QCheckBox:focus, QRadioButton:focus {{ color: {C['accent']}; font-weight: 600; }}

/* 不写 indicator 时 Fusion 用调色板画方框，深色下几乎看不见（淡到分不清边界）。
   勾选态的勾子用图片，颜色随模式切（深色底勾白、浅色强调底勾深）。 */
QCheckBox::indicator {{
    width: 15px; height: 15px;
    border: 1px solid {C['control_border']};
    border-radius: 3px;
    background: {C['card']};
}}
QCheckBox::indicator:hover {{ border-color: {C['accent']}; }}
QCheckBox::indicator:checked {{
    background: {C['accent']};
    border-color: {C['accent']};
    image: url({check});
}}
QCheckBox::indicator:checked:hover {{ background: {C['accent_hover']}; border-color: {C['accent_hover']}; }}
QCheckBox::indicator:disabled {{ background: {C['card_alt']}; border-color: {C['border']}; }}

QRadioButton::indicator {{
    width: 15px; height: 15px;
    border: 1px solid {C['control_border']};
    border-radius: 8px;
    background: {C['card']};
}}
QRadioButton::indicator:hover {{ border-color: {C['accent']}; }}
QRadioButton::indicator:checked {{
    background: {C['card']};
    border: 4px solid {C['accent']};
    border-radius: 7px;
}}
QRadioButton::indicator:disabled {{ background: {C['card_alt']}; border-color: {C['border']}; }}

/* ================= 滚动容器 ================= */
/* 不写背景时会取系统调色板的颜色（深色模式下为近黑色），这里固定为透明，露出所在卡片的底色 */
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}

/* ================= 滚动条（Win11 细覆盖式） ================= */
/* 6px 时几乎抓不住、拖动一顿一顿，加宽到 11px（视觉仍细） */
QScrollBar:vertical {{ background: transparent; width: 11px; margin: 0; }}
QScrollBar::handle:vertical {{
    background: {C['track']}; border-radius: 5px; min-height: 40px;
}}
QScrollBar::handle:vertical:hover {{ background: {C['track_hover']}; }}
QScrollBar::handle:vertical:pressed {{ background: {C['track_hover']}; }}
QScrollBar:horizontal {{ background: transparent; height: 11px; margin: 0; }}
QScrollBar::handle:horizontal {{
    background: {C['track']}; border-radius: 5px; min-width: 40px;
}}
QScrollBar::handle:horizontal:hover {{ background: {C['track_hover']}; }}
QScrollBar::handle:horizontal:pressed {{ background: {C['track_hover']}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

/* ================= 窗口控制按钮 ================= */
QPushButton#winBtn {{
    background: transparent; border: none; border-radius: 0;
    padding: 0; min-width: 46px; min-height: 32px; font-size: {FS['caption']}px;
}}
QPushButton#winBtn:hover {{ background: {C['hover']}; }}
QPushButton#winBtnClose:hover {{ background: {C['danger']}; }}

/* ================= 导航 ================= */
QWidget#nav {{
    background: {C['nav']};
    border-right: 1px solid {C['border_strong']};
}}
/* 选中项左侧 3px 指示条，padding 左补偿 3px 保持文字对齐 */
QPushButton#navBtn {{
    background: transparent; border: none; border-left: 3px solid transparent;
    border-radius: 0 {RAD['control']}px {RAD['control']}px 0;
    text-align: left; padding: 9px 14px 9px 11px;
    font-size: {FS['subtitle']}px; color: {C['text_sub']};
}}
QPushButton#navBtn:hover {{ background: {C['nav_hover']}; color: {C['text']}; }}
QPushButton#navBtn:checked {{
    background: {C['card']}; color: {C['accent']};
    border-left-color: {C['accent']}; font-weight: 600;
}}
/* 侧栏收起：只留一个字，居中，提示放 tooltip */
QPushButton#navBtn[compact="true"] {{
    text-align: center; padding: 0;
    min-height: 40px; max-height: 40px;
}}

/* ================= 表格 ================= */
QTableWidget, QTreeWidget, QListWidget {{
    background: {C['card']}; border: none; outline: none;
    gridline-color: transparent;
    selection-background-color: {C['accent_soft']};
    selection-color: {C['text']};
    alternate-background-color: {C['card_alt']};
}}
/* 表格/列表获得键盘焦点时给一圈提示；不抢 item 的选中态 */
QTableWidget:focus, QTreeWidget:focus, QListWidget:focus {{
    border: 2px solid {C['accent']};
}}
/* 不用 ::item 规则：那会让 Qt 对每个可见单元格走样式表慢路径，
   大表格拖动滚动条/列宽时明显掉帧。选中色靠上面的
   selection-background-color，悬停仍由视图自身的 hover 高亮负责。 */
QHeaderView::section {{
    background: {C['bg_alt']}; color: {C['text_sub']};
    border: none; border-bottom: 1px solid {C['border_strong']};
    padding: 8px {SP['sm']}px;
    font-size: {FS['caption']}px; font-weight: 600;
}}
QHeaderView::section:hover {{ background: {C['hover']}; color: {C['text']}; }}

/* ================= 树 / 列表 ================= */
QTreeWidget {{ background: transparent; }}
QTreeWidget::item {{ border: none; border-radius: {RAD['xs']}px; padding: 3px 4px; }}
QTreeWidget::item:hover {{ background: {C['hover']}; }}
QTreeWidget::item:selected {{ background: {C['accent_soft']}; color: {C['text']}; }}

QListWidget {{ background: transparent; }}
QListWidget::item {{
    background: {C['card']};
    border: 1px solid {C['border_strong']};
    border-radius: {RAD['card']}px;
    margin: 3px 6px;
}}
QListWidget::item:hover {{ background: {C['card_alt']}; border-color: {C['border_strong']}; }}
QListWidget::item:selected {{ background: {C['accent_soft']}; border-color: {C['accent']}; }}

/* ================= 待办行 ================= */
QWidget#todoRow {{ background: transparent; border-radius: {RAD['control']}px; }}
QWidget#todoRow:hover {{ background: {C['hover']}; }}

/* ================= 其他 ================= */
QSplitter::handle {{ background: transparent; }}
QSplitter::handle:hover {{ background: {C['border']}; }}
QToolTip {{
    background: {C['card']}; color: {C['text']};
    border: 1px solid {C['border_strong']}; border-radius: {RAD['control']}px;
    padding: 6px 10px; font-size: {FS['caption']}px;
}}
QMessageBox {{ background: {C['card']}; }}
QProgressBar {{
    background: {C['border']}; border: none; border-radius: 3px;
    height: 6px; text-align: center;
}}
QProgressBar::chunk {{ background: {C['accent']}; border-radius: 3px; }}

/* ================= 菜单栏 ================= */
/* 菜单是命令的第二入口：按钮看不见的地方（快捷键、批量操作、设置）靠它兜底。
   样式压得比工具栏还轻，不抢标题栏的注意力。 */
QMenuBar {{
    background: {C['bg']};
    border: none;
    padding: 0 {SP['sm']}px;
    font-size: {FS['body']}px;
    color: {C['text']};
}}
QMenuBar::item {{
    background: transparent;
    padding: 3px 9px;
    margin: 2px 1px;
    border-radius: {RAD['xs']}px;
}}
QMenuBar::item:selected {{ background: {C['hover']}; }}
QMenuBar::item:pressed {{ background: {C['accent_soft']}; color: {C['accent']}; }}

QMenu {{
    background: {C['card']};
    border: 1px solid {C['border_strong']};
    border-radius: {RAD['card']}px;
    padding: {SP['xs']}px;
    font-size: {FS['body']}px;
    color: {C['text']};
}}
QMenu::item {{
    padding: 6px 28px 6px 12px;
    border-radius: {RAD['xs']}px;
    min-width: 168px;
}}
QMenu::item:selected {{ background: {C['accent_soft']}; color: {C['text']}; }}
QMenu::item:disabled {{ color: {C['text_faint']}; }}
QMenu::separator {{ height: 1px; background: {C['border']}; margin: 4px 8px; }}
QMenu::icon {{ padding-left: 6px; }}
"""
