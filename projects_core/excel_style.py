"""Excel 视觉规范（v1.2.0）。

所有导出的工作簿共用一套设计语言：深蓝标题带、KPI 卡片、浅色表头、斑马纹、
细边框、状态色、冻结表头、自动筛选、横向打印且按页宽缩放。
只依赖 openpyxl；不引入模板文件，避免打包遗漏。

openpyxl（会间接加载 NumPy）延迟到真正套样式时才加载：只 import 本模块
取配色常量 / guard_formula 不拖慢启动。函数签名与用法不变。
"""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

if TYPE_CHECKING:   # 仅供类型标注，运行时不加载 openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.worksheet import Worksheet


def _load_openpyxl() -> None:
    """首次真正套样式时才加载 openpyxl，并注入模块全局（含 THIN / BORDER）。"""
    global Alignment, Border, Font, PatternFill, Side, get_column_letter
    global THIN, BORDER
    if "Font" in globals():
        return
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    THIN = Side(style="thin", color=GRID)
    BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


# 依赖 openpyxl 的公开名：外部访问（如 S.BORDER）时经模块 __getattr__ 懒加载
_LAZY_NAMES = ("Alignment", "Border", "Font", "PatternFill", "Side",
               "get_column_letter", "THIN", "BORDER")


def __getattr__(name: str):
    if name in _LAZY_NAMES:
        _load_openpyxl()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_NAMES))

# 调色板（与界面主题同一色系，但为打印对比度略深）
INK = "1F2937"          # 正文
MUTED = "6B7280"        # 次要文字
PRIMARY = "1F4E79"      # 深蓝：标题带、表头
ACCENT = "2E75B6"       # 亮蓝：强调
LIGHT = "DDEBF7"        # 浅蓝：分区底色
CARD = "F2F6FC"         # 卡片底色
GRID = "C9D6E8"         # 边框
ZEBRA = "F5F8FD"        # 斑马纹
OK = "2E7D32"
OK_BG = "E2EFDA"
WARN = "BF6A00"
WARN_BG = "FFF2CC"
BAD = "C00000"
BAD_BG = "FCE4EC"
WHITE = "FFFFFF"

FONT = "微软雅黑"


# 样式对象缓存复用：整表每格新建 Font/PatternFill/Alignment 时，openpyxl
# 每次赋值都要对新对象做哈希+相等比较去重，是大表导出的主要开销；同一
# 参数返回同一对象后只剩哈希。调用方只把返回对象赋给单元格、从不原地
# 修改它（已 grep 确认；BORDER 本来就是共享全局对象），缓存安全。
@lru_cache(maxsize=128)
def font(size: float = 10, bold: bool = False, color: str = INK) -> Font:
    _load_openpyxl()
    return Font(name=FONT, size=size, bold=bold, color=color)


@lru_cache(maxsize=128)
def fill(color: str) -> PatternFill:
    _load_openpyxl()
    return PatternFill("solid", start_color=color, end_color=color)


@lru_cache(maxsize=None)
def center(wrap: bool = False) -> Alignment:
    _load_openpyxl()
    return Alignment(horizontal="center", vertical="center", wrap_text=wrap)


@lru_cache(maxsize=None)
def left(wrap: bool = False) -> Alignment:
    _load_openpyxl()
    return Alignment(horizontal="left", vertical="center", wrap_text=wrap)


def guard_formula(cell) -> None:
    """防公式注入：用户文本以 =、+、-、@（或前导空白后接这些符号）开头时，
    强制按文本单元格保存，Excel 只显示原文、不当公式/DDE 执行。
    数值类型不受影响；合法负数若以数值写入仍是数值。"""
    v = cell.value
    if isinstance(v, str) and v.lstrip(" \t\r\n")[:1] in ("=", "+", "-", "@", "|", "%"):
        cell.data_type = "s"
        cell.quotePrefix = True


def title_band(ws: Worksheet, text: str, subtitle: str = "", last_col: int = 10) -> int:
    """第一行深蓝标题带，第二行浅色副标题；返回下一可用行号。"""
    _load_openpyxl()
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
    c = ws.cell(row=1, column=1, value=text)
    guard_formula(c)
    c.font = font(20, True, WHITE)
    c.fill = fill(PRIMARY)
    c.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 46
    if subtitle:
        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=last_col)
        c = ws.cell(row=2, column=1, value=subtitle)
        guard_formula(c)
        c.font = font(9.5, False, MUTED)
        c.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[2].height = 20
        return 4
    return 3


def section(ws: Worksheet, row: int, text: str, last_col: int = 10,
            note: str = "") -> int:
    """浅蓝分区标题条；右侧可带灰色备注。返回下一行。"""
    _load_openpyxl()
    merge_to = last_col - 3 if note else last_col
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=merge_to)
    c = ws.cell(row=row, column=1, value=text)
    guard_formula(c)
    c.font = font(12, True, PRIMARY)
    c.fill = fill(LIGHT)
    c.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[row].height = 26
    if note:
        for c in range(last_col - 2, last_col + 1):
            ws.cell(row=row, column=c).fill = fill(LIGHT)
        nc = ws.cell(row=row, column=last_col - 2, value=note)
        guard_formula(nc)
        ws.merge_cells(start_row=row, start_column=last_col - 2,
                       end_row=row, end_column=last_col)
        nc.font = font(8.5, False, MUTED)
        nc.alignment = Alignment(horizontal="right", vertical="center", indent=1)
    return row + 1


def kpi_cards(ws: Worksheet, row: int, items: list[tuple[str, str, str, str]],
              cols_per_card: int = 3, cards_per_row: int = 4) -> int:
    """KPI 卡片：items = [(标题, 数值, 说明, 颜色), ...]。

    每张卡占 cols_per_card 列、2 行；返回卡片区下方一行。
    """
    _load_openpyxl()
    for idx, (label, value, note, color) in enumerate(items):
        r = row + (idx // cards_per_row) * 2
        c0 = 1 + (idx % cards_per_row) * cols_per_card
        ws.merge_cells(start_row=r, start_column=c0, end_row=r, end_column=c0 + cols_per_card - 1)
        # 有说明时数值只合并前两列，说明占其余列；否则说明格是 MergedCell 写不进去
        value_end = c0 + 1 if (note and cols_per_card >= 3) else c0 + cols_per_card - 1
        ws.merge_cells(start_row=r + 1, start_column=c0,
                       end_row=r + 1, end_column=value_end)
        if note and cols_per_card > 3:
            ws.merge_cells(start_row=r + 1, start_column=c0 + 2,
                           end_row=r + 1, end_column=c0 + cols_per_card - 1)
        lc = ws.cell(row=r, column=c0, value=label)
        guard_formula(lc)
        lc.font = font(9, False, MUTED)
        lc.fill = fill(CARD)
        lc.alignment = Alignment(horizontal="left", vertical="bottom", indent=1)
        vc = ws.cell(row=r + 1, column=c0, value=value)
        guard_formula(vc)
        vc.font = font(22, True, color)
        vc.fill = fill(CARD)
        vc.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[r].height = 18
        ws.row_dimensions[r + 1].height = 34
        if note and cols_per_card >= 3:
            # 说明放在数值右侧同一行；2 列宽的卡片没有位置，直接省略
            nc = ws.cell(row=r + 1, column=c0 + 2, value=note)
            guard_formula(nc)
            nc.font = font(8.5, False, MUTED)
            nc.fill = fill(CARD)
            nc.alignment = Alignment(horizontal="right", vertical="center")
    rows_used = ((len(items) - 1) // cards_per_row + 1) * 2
    return row + rows_used + 1


# 状态色三档：(关键词, 字体色, 底色)，顺序即判定优先级
_STATUS_STYLES = (
    (("逾期", "风险", "失败", "阻塞", "异常"), BAD, BAD_BG),
    (("关注", "预警", "今天", "待", "进行", "未完成"), WARN, WARN_BG),
    (("完成", "正常", "准时", "健康", "通过", "已发"), OK, OK_BG),
)


def _status_kind(text: str) -> int | None:
    """文字命中的状态档位（0/1/2），不命中返回 None。"""
    for kind, (keywords, _fg, _bg) in enumerate(_STATUS_STYLES):
        if any(k in text for k in keywords):
            return kind
    return None


def _status_font_fill(kind: int):
    _keywords, fg, bg = _STATUS_STYLES[kind]
    return font(9.5, True, fg), fill(bg)


def _register_templates(ws, specs):
    """把一组样式预注册进工作簿的样式表，返回 (StyleArray 类, 模板列表)。

    specs = [(font, fill, alignment, number_format 或 None), ...]，边框统一
    用 BORDER。之后每格只需复制一份模板数组赋给 cell._style，绕开
    openpyxl 样式描述符每格的哈希/去重（大表时这是秒级开销）。
    这是 openpyxl 内部结构：先自检 StyleArray 的字段布局与预期一致，
    任何不符/异常都返回 None，调用方走普通赋值路径，行为不变。
    """
    try:
        from openpyxl.styles.cell_style import StyleArray
        from openpyxl.styles.numbers import BUILTIN_FORMATS_REVERSE

        layout = {name: StyleArray.__dict__[name].key for name in
                  ("fontId", "fillId", "borderId", "numFmtId", "alignmentId")}
        if layout != {"fontId": 0, "fillId": 1, "borderId": 2,
                      "numFmtId": 3, "alignmentId": 5} \
                or len(StyleArray()) != 9:
            return None
        wb = ws.parent
        border_id = wb._borders.add(BORDER)
        templates = []
        for fnt, fl, al, num_fmt in specs:
            if num_fmt is None:
                num_fmt_id = 0
            else:
                num_fmt_id = BUILTIN_FORMATS_REVERSE.get(num_fmt)
                if num_fmt_id is None:
                    return None
            tpl = [0] * 9
            tpl[0] = wb._fonts.add(fnt)
            tpl[1] = wb._fills.add(fl)
            tpl[2] = border_id
            tpl[3] = num_fmt_id
            tpl[5] = wb._alignments.add(al)
            templates.append(StyleArray(tpl))
        return StyleArray, templates
    except Exception:                   # noqa: BLE001  内部结构变化时静默回退
        return None


def _apply_template(cell, array_cls, template) -> bool:
    """把样式模板套到单元格上；成功返回 True，不适用返回 False 走普通赋值。

    每格复制一份数组：后续 paint_status / guard_formula 会改 fontId /
    quotePrefix，共享同一数组会串扰整表。单元格已有样式时只覆盖模板的
    字体/填充/边框/对齐（数字格式仅模板指定时覆盖），其余（保护、命名
    样式、quotePrefix）与普通赋值一样保留。
    """
    existing = getattr(cell, "_style", None)
    if existing is None:
        cell._style = array_cls(template)
        return True
    if not isinstance(existing, array_cls) or len(existing) != 9:
        return False
    styled = array_cls(existing)
    styled[0], styled[1], styled[2], styled[5] = \
        template[0], template[1], template[2], template[5]
    if template[3]:
        styled[3] = template[3]
    cell._style = styled
    return True


def table(ws: Worksheet, row: int, headers: list[str], rows: list[list],
          widths: list[int] | None = None, status_col: int | None = None,
          number_cols: set[int] | None = None, wrap_cols: set[int] | None = None) -> int:
    """标准表格：深蓝表头白字、斑马纹、细边框、状态列自动着色。

    status_col / number_cols / wrap_cols 均为 1 基列号。返回值：表格下一行。
    """
    _load_openpyxl()
    ncol = len(headers)
    wrap = set(wrap_cols or ())
    number = set(number_cols or ())
    # 样式对象全部提到循环外（且经缓存复用）；每列的对齐方式只算一次
    header_style = (font(9.5, True, WHITE), fill(PRIMARY), center(True), None)
    body_font = font(9.5)
    band_fills = (fill(WHITE), fill(ZEBRA))
    aligns = [center() if j in number else left(j in wrap)
              for j in range(1, ncol + 1)]
    status_in_table = bool(status_col) and 1 <= status_col <= ncol
    # 预注册样式模板：[表头] + [斑马档 × 列] + [状态三档]（状态列一次套色，
    # 不再先套正文样式再被 paint_status 覆盖一遍）
    specs = [header_style]
    for band in (0, 1):
        for j in range(1, ncol + 1):
            specs.append((body_font, band_fills[band], aligns[j - 1],
                          "0" if j in number else None))
    if status_in_table:
        for kind in range(len(_STATUS_STYLES)):
            fnt, fl = _status_font_fill(kind)
            specs.append((fnt, fl, aligns[status_col - 1],
                          "0" if status_col in number else None))
    registered = _register_templates(ws, specs)
    array_cls, templates = registered if registered else (None, None)

    def style_cell(cell, spec_idx, spec):
        if templates is not None and _apply_template(cell, array_cls, templates[spec_idx]):
            return
        cell.font, cell.fill, cell.alignment = spec[0], spec[1], spec[2]
        cell.border = BORDER
        if spec[3] is not None:
            cell.number_format = spec[3]

    for j, h in enumerate(headers, start=1):
        c = ws.cell(row=row, column=j, value=h)
        guard_formula(c)
        style_cell(c, 0, header_style)
    ws.row_dimensions[row].height = 30
    for i, rowvals in enumerate(rows):
        r = row + 1 + i
        band = i % 2
        base = 1 + band * ncol
        for j in range(1, ncol + 1):
            v = rowvals[j - 1] if j - 1 < len(rowvals) else ""
            c = ws.cell(row=r, column=j, value=v)
            guard_formula(c)
            kind = _status_kind(str(v or "")) if j == status_col else None
            if kind is not None:
                idx = 1 + 2 * ncol + kind
                style_cell(c, idx, specs[idx])
            else:
                style_cell(c, base + j - 1, specs[base + j - 1])
        if status_col and not status_in_table:
            paint_status(ws.cell(row=r, column=status_col))
        for j in number:
            if j > ncol:                # 表外数字列与旧版一样单独设格式
                ws.cell(row=r, column=j).number_format = "0"
    if widths:
        for j, w in enumerate(widths, start=1):
            if w:
                ws.column_dimensions[get_column_letter(j)].width = w
    return row + 1 + len(rows)


# 每本工作簿里状态色在样式表中的 id（弱引用键，工作簿回收后自动失效）：
# paint_status 在报表里逐行调用，缓存 id 后只需改样式数组的两个下标，
# 不再每格走 openpyxl 描述符的哈希去重。
_STATUS_IDS: WeakKeyDictionary = WeakKeyDictionary()


def paint_status(cell, value: str | None = None) -> None:
    """按文字内容给单元格上状态色（逾期/风险/进行中等）。"""
    text = str(value if value is not None else cell.value or "")
    kind = _status_kind(text)
    if kind is None:
        return
    fnt, fl = _status_font_fill(kind)
    try:
        from openpyxl.styles.cell_style import StyleArray

        wb = cell.parent.parent
        ids = _STATUS_IDS.get(wb)
        if ids is None:
            ids = _STATUS_IDS[wb] = {}
        pair = ids.get(kind)
        if pair is None:
            pair = ids[kind] = (wb._fonts.add(fnt), wb._fills.add(fl))
        existing = cell._style
        if existing is None:
            styled = StyleArray()
            styled[0], styled[1] = pair
            cell._style = styled
            return
        if isinstance(existing, StyleArray) and len(existing) == 9:
            existing[0], existing[1] = pair
            return
    except Exception:                   # noqa: BLE001  内部结构不符时走普通赋值
        pass
    cell.font = fnt
    cell.fill = fl


def finish(ws: Worksheet, freeze: str = "A4", landscape: bool = True,
           last_row: int | None = None, tab_color: str = ACCENT) -> None:
    """统一收尾：冻结、筛选、横向、按页宽缩放、重复表头。"""
    if freeze:
        ws.freeze_panes = freeze
    if landscape:
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.print_options.horizontalCentered = True
        ws.page_margins.left = ws.page_margins.right = 0.3
        ws.page_margins.top = ws.page_margins.bottom = 0.5
    if last_row:
        ws.print_title_rows = "1:3"
    ws.sheet_properties.tabColor = tab_color


def auto_width(ws: Worksheet, headers: list[str], rows: list[list],
               min_w: int = 8, max_w: int = 46) -> None:
    """按内容估算列宽（中文按 1.8 倍字符计），并留 2 个字符余量。"""
    _load_openpyxl()
    for j, h in enumerate(headers, start=1):
        longest = _text_width(str(h))
        for rowvals in rows:
            if j - 1 < len(rowvals):
                longest = max(longest, _text_width(str(rowvals[j - 1] or "")))
        width = min(max_w, max(min_w, longest * 1.05 + 2))
        ws.column_dimensions[get_column_letter(j)].width = round(width, 1)


def _text_width(text: str) -> float:
    return sum(1.8 if ord(ch) > 127 else 1.0 for ch in text)


def polish_workbook(wb, sheet_titles: dict[str, str] | None = None,
                    header_row: int = 1) -> None:
    """给已有工作簿（SRM/发货等旧导出）套统一外观：表头、斑马、边框、冻结、筛选。"""
    _load_openpyxl()
    sheet_titles = sheet_titles or {}
    # 样式提到循环外并预注册模板（与 table 同理）；已有单元格的数字格式等
    # 未覆盖字段由 _apply_template 保留，和普通赋值一致。
    header_style = (font(9.5, True, WHITE), fill(PRIMARY), center(True), None)
    body_specs = [(font(9.5), fill(ZEBRA), left(True), None),
                  (font(9.5), fill(WHITE), left(True), None)]
    specs = [header_style, *body_specs]
    for ws in wb.worksheets:
        max_col = ws.max_column or 1
        max_row = ws.max_row or 1
        hr = max(1, min(header_row, max_row))   # 每张表独立算，不能改掉入参影响下一张表
        registered = _register_templates(ws, specs)
        array_cls, templates = registered if registered else (None, None)

        def style_cell(cell, idx):
            if templates is not None and _apply_template(cell, array_cls, templates[idx]):
                return
            spec = specs[idx]
            cell.font, cell.fill, cell.alignment = spec[0], spec[1], spec[2]
            cell.border = BORDER

        for c in range(1, max_col + 1):
            cell = ws.cell(row=hr, column=c)
            if cell.value is None:
                continue
            guard_formula(cell)   # 旧导出里混入的用户文本同样不能变成公式
            style_cell(cell, 0)
        ws.row_dimensions[hr].height = 28
        for r in range(hr + 1, max_row + 1):
            band_idx = 1 if (r - hr) % 2 == 0 else 2   # 斑马 / 白
            for c in range(1, max_col + 1):
                cell = ws.cell(row=r, column=c)
                if cell.value is None and not cell.has_style:
                    continue
                guard_formula(cell)
                style_cell(cell, band_idx)
        ws.freeze_panes = ws.cell(row=hr + 1, column=1)
        ws.auto_filter.ref = f"A{hr}:{get_column_letter(max_col)}{max_row}"
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.sheet_properties.tabColor = ACCENT
        if ws.title in sheet_titles:
            ws.sheet_view.showGridLines = False
