"""Excel 视觉规范（v1.2.0）。

所有导出的工作簿共用一套设计语言：深蓝标题带、KPI 卡片、浅色表头、斑马纹、
细边框、状态色、冻结表头、自动筛选、横向打印且按页宽缩放。
只依赖 openpyxl；不引入模板文件，避免打包遗漏。
"""

from __future__ import annotations

from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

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

THIN = Side(style="thin", color=GRID)
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def font(size: float = 10, bold: bool = False, color: str = INK) -> Font:
    return Font(name=FONT, size=size, bold=bold, color=color)


def fill(color: str) -> PatternFill:
    return PatternFill("solid", start_color=color, end_color=color)


def center(wrap: bool = False) -> Alignment:
    return Alignment(horizontal="center", vertical="center", wrap_text=wrap)


def left(wrap: bool = False) -> Alignment:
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


def table(ws: Worksheet, row: int, headers: list[str], rows: list[list],
          widths: list[int] | None = None, status_col: int | None = None,
          number_cols: set[int] | None = None, wrap_cols: set[int] | None = None) -> int:
    """标准表格：深蓝表头白字、斑马纹、细边框、状态列自动着色。

    status_col / number_cols / wrap_cols 均为 1 基列号。返回值：表格下一行。
    """
    for j, h in enumerate(headers, start=1):
        c = ws.cell(row=row, column=j, value=h)
        guard_formula(c)
        c.font = font(9.5, True, WHITE)
        c.fill = fill(PRIMARY)
        c.alignment = center(True)
        c.border = BORDER
    ws.row_dimensions[row].height = 30
    for i, rowvals in enumerate(rows):
        r = row + 1 + i
        band = ZEBRA if i % 2 else WHITE
        for j in range(1, len(headers) + 1):
            v = rowvals[j - 1] if j - 1 < len(rowvals) else ""
            c = ws.cell(row=r, column=j, value=v)
            guard_formula(c)
            c.font = font(9.5)
            c.fill = fill(band)
            c.border = BORDER
            c.alignment = left(j in (wrap_cols or set())) if j not in (
                number_cols or set()) else center()
        if status_col:
            paint_status(ws.cell(row=r, column=status_col))
        if number_cols:
            for j in number_cols:
                ws.cell(row=r, column=j).number_format = "0"
    if widths:
        for j, w in enumerate(widths, start=1):
            if w:
                ws.column_dimensions[get_column_letter(j)].width = w
    return row + 1 + len(rows)


def paint_status(cell, value: str | None = None) -> None:
    """按文字内容给单元格上状态色（逾期/风险/进行中等）。"""
    text = str(value if value is not None else cell.value or "")
    if any(k in text for k in ("逾期", "风险", "失败", "阻塞", "异常")):
        cell.font = font(9.5, True, BAD)
        cell.fill = fill(BAD_BG)
    elif any(k in text for k in ("关注", "预警", "今天", "待", "进行", "未完成")):
        cell.font = font(9.5, True, WARN)
        cell.fill = fill(WARN_BG)
    elif any(k in text for k in ("完成", "正常", "准时", "健康", "通过", "已发")):
        cell.font = font(9.5, True, OK)
        cell.fill = fill(OK_BG)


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
    sheet_titles = sheet_titles or {}
    for ws in wb.worksheets:
        max_col = ws.max_column or 1
        max_row = ws.max_row or 1
        hr = max(1, min(header_row, max_row))   # 每张表独立算，不能改掉入参影响下一张表
        for c in range(1, max_col + 1):
            cell = ws.cell(row=hr, column=c)
            if cell.value is None:
                continue
            guard_formula(cell)   # 旧导出里混入的用户文本同样不能变成公式
            cell.font = font(9.5, True, WHITE)
            cell.fill = fill(PRIMARY)
            cell.alignment = center(True)
            cell.border = BORDER
        ws.row_dimensions[hr].height = 28
        for r in range(hr + 1, max_row + 1):
            band = ZEBRA if (r - hr) % 2 == 0 else WHITE
            for c in range(1, max_col + 1):
                cell = ws.cell(row=r, column=c)
                if cell.value is None and not cell.has_style:
                    continue
                guard_formula(cell)
                cell.font = font(9.5)
                cell.fill = fill(band)
                cell.border = BORDER
                cell.alignment = left(True)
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
