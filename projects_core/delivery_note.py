"""Valeo 收货单（Delivery Note）生成（移植自 Web 版 engine/delivery_note.py）

模板：_模板/valeo_delivery_note.xlsx（A4 横向）
流程：复制模板 → 填 C1/C2/B17 + 第 5 行起的明细 → LibreOffice 转成 A4 PDF

表头可编辑单元格：
  C1  客户名称
  C2  发货日期
  B17 供应商签署日期
明细区：第 5 行起，B~K 列
  B 零件号 / C 英文名 / D 中文名 / E 箱数 / F 发货数量
  G 项目名 / H 订单类型(Free/C1/Close/Open) / I PO号
  J 样件状态(Pro/OTS/IS) / K 生产日期
"""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path

from . import office

FIRST_ROW = 5          # 明细首行
TPL_LAST_ROW = 14      # 模板预留明细末行（含）
NOTE_ROW = 15          # 注意事项行（明细下方第一行）


def fmt_date(v) -> str:
    """统一成 2026.11.9 这种点分格式（与模板一致）"""
    if v in (None, ""):
        return ""
    if isinstance(v, (date, datetime)):
        return f"{v.year}.{v.month}.{v.day}"
    s = str(v).strip()
    m = re.search(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})", s)
    if m:
        return f"{int(m.group(1))}.{int(m.group(2))}.{int(m.group(3))}"
    return s


def _copy_style(src, dst):
    if src.has_style:
        dst.font = src.font.copy()
        dst.border = src.border.copy()
        dst.fill = src.fill.copy()
        dst.number_format = src.number_format
        dst.protection = src.protection.copy()
        dst.alignment = src.alignment.copy()


def _snapshot_style(cell):
    """把一个单元格的样式整套取下来（插行前用，避免插行后原位置变成空行）。"""
    return (cell.font.copy(), cell.border.copy(), cell.fill.copy(),
            cell.number_format, cell.protection.copy(), cell.alignment.copy())


def _apply_style(snap, dst):
    dst.font, dst.border, dst.fill = snap[0], snap[1], snap[2]
    dst.number_format = snap[3]
    dst.protection, dst.alignment = snap[4], snap[5]


TAIL_ROWS = 2        # 注意事项行之后还有 2 行（供应商 / 日期）


def _load_openpyxl():
    """首次生成收货单时再加载工作簿库及其 NumPy 依赖。"""
    global openpyxl
    if "openpyxl" not in globals():
        import openpyxl
        import openpyxl.utils


def _ensure_rows(ws, need: int) -> int:
    """确保明细区有 need 行；不够就在注意事项行前插行并复制样式。返回注意事项行的新行号。

    openpyxl 插行只移动单元格内容，不移动合并区域和行高，所以这两样要自己处理：
    - 合并区域按插入行数下移；
    - 新明细行的样式与行高从模板最后一行明细带下来；
    - 注意事项 / 供应商 / 签署三行的样式与行高必须按「插行前」的快照恢复。
      插行后原位置已经变成新插入的空行，再从原位置取样式会把明细行样式
      盖到这三行上（这是之前超过 10 个零件时三行样式错乱的根因）。
    """
    have = TPL_LAST_ROW - FIRST_ROW + 1
    if need <= have:
        return NOTE_ROW
    extra = need - have
    style_row = TPL_LAST_ROW
    tail_styles = [[_snapshot_style(ws.cell(NOTE_ROW + k, c)) for c in range(1, 12)]
                   for k in range(TAIL_ROWS + 1)]
    tail_heights = [ws.row_dimensions[NOTE_ROW + k].height for k in range(TAIL_ROWS + 1)]
    moved = [str(m) for m in ws.merged_cells.ranges if m.min_row >= NOTE_ROW]
    for ref in moved:
        ws.unmerge_cells(ref)
    ws.insert_rows(NOTE_ROW, extra)
    for ref in moved:
        c1, r1, c2, r2 = openpyxl.utils.cell.range_boundaries(ref)
        ws.merge_cells(start_row=r1 + extra, start_column=c1, end_row=r2 + extra, end_column=c2)
    for i in range(extra):
        r = TPL_LAST_ROW + 1 + i
        ws.row_dimensions[r].height = ws.row_dimensions[style_row].height
        for c in range(1, 12):
            _copy_style(ws.cell(style_row, c), ws.cell(r, c))
    for k in range(TAIL_ROWS + 1):
        dst = NOTE_ROW + extra + k
        ws.row_dimensions[dst].height = tail_heights[k]
        for c in range(1, 12):
            _apply_style(tail_styles[k][c - 1], ws.cell(dst, c))
    if ws.print_area:
        for part in list(ws.print_area):
            c1, r1, c2, r2 = openpyxl.utils.cell.range_boundaries(str(part))
            ws.print_area = f"{openpyxl.utils.get_column_letter(c1)}{r1}:{openpyxl.utils.get_column_letter(c2)}{r2 + extra}"
    return NOTE_ROW + extra


def _guard(cell):
    """防公式注入：用户文本以 =、+、-、@ 等开头时强制按文本保存，不当公式执行。
    模板原有公式格不经过这里，不受影响。"""
    v = cell.value
    if isinstance(v, str) and v.lstrip(" \t\r\n")[:1] in ("=", "+", "-", "@", "|", "%"):
        cell.data_type = "s"
        cell.quotePrefix = True
    return cell


def _num(v):
    if v in (None, ""):
        return None
    try:
        f = float(v)
        return int(f) if f == int(f) else f
    except (TypeError, ValueError):
        return v


def fill_workbook(ship: dict, template: Path, out_xlsx: Path, customer: str = "") -> Path:
    """把一条发货记录填进模板，返回填好的 xlsx 路径"""
    _load_openpyxl()
    if not Path(template).exists():
        raise RuntimeError(f"收货单模板不存在：{template}")
    wb = openpyxl.load_workbook(template)
    ws = wb["Sheet1"] if "Sheet1" in wb.sheetnames else wb.active

    items = [x for x in (ship.get("items") or []) if isinstance(x, dict)]
    if not items:
        raise RuntimeError("该发货记录无零件明细，无法生成收货单")

    note_row = _ensure_rows(ws, len(items))

    # ---------- 表头 ----------
    ws["C1"] = (customer or ship.get("customer") or "").strip()
    _guard(ws["C1"])
    ws["C2"] = fmt_date(ship.get("actual_date") or ship.get("plan_date"))
    _guard(ws["C2"])

    # ---------- 明细 ----------
    for i, it in enumerate(items):
        r = FIRST_ROW + i
        ws.cell(r, 1).value = i + 1
        ws.cell(r, 2).value = str(it.get("part_no") or "").strip()
        ws.cell(r, 3).value = str(it.get("name_en") or "").strip()
        ws.cell(r, 4).value = str(it.get("name_cn") or it.get("part_name") or "").strip()
        ws.cell(r, 5).value = _num(it.get("box_qty"))
        ws.cell(r, 6).value = _num(it.get("qty"))
        ws.cell(r, 7).value = str(it.get("project_name") or ship.get("project") or "").strip()
        ws.cell(r, 8).value = str(it.get("order_type") or "").strip()
        ws.cell(r, 9).value = str(it.get("po_no") or "").strip()
        ws.cell(r, 10).value = str(it.get("sample_status") or "").strip()
        ws.cell(r, 11).value = fmt_date(it.get("prod_date"))
        for c in range(1, 12):
            _guard(ws.cell(r, c))

    # 清空多余明细行（只清内容，保留边框）
    for r in range(FIRST_ROW + len(items), note_row):
        for c in range(1, 12):
            ws.cell(r, c).value = None

    # ---------- 签署日期 ----------
    # 模板 A17 里写死了「日期date：2026.11.9」，先去掉这段日期，避免和 B17 撞在一起
    sign_row = note_row + TAIL_ROWS          # 注意事项行下方第 2 行是签署行
    a_sign = f"A{sign_row}"
    a_text = str(ws[a_sign].value or "")
    ws[a_sign] = re.sub(r"([:：])\s*\d{4}\s*[./-]\s*\d{1,2}\s*[./-]\s*\d{1,2}\s*$", r"\1", a_text)
    ws[f"B{sign_row}"] = fmt_date(ship.get("actual_date") or ship.get("plan_date"))
    _guard(ws[a_sign])
    _guard(ws[f"B{sign_row}"])

    # ---------- 打印设置：A4 横向 ----------
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.orientation = "landscape"
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0               # 高度不限，允许跨页
    ws.print_options.horizontalCentered = True
    # 跨页时每页重复表头（第 1~4 行：客户 / 日期 + 列标题），否则第二页起没有表头
    ws.print_title_rows = f"1:{FIRST_ROW - 1}"

    out_xlsx = Path(out_xlsx)
    out_xlsx.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_xlsx)
    return out_xlsx


def render(ship: dict, template: Path, out_dir: Path, soffice: str | None,
           customer: str = "", keep_xlsx: bool = True) -> dict:
    """一条发货记录 → 收货单 PDF。

    返回 {'pdf': 路径, 'xlsx': 路径 | None}
    LibreOffice 没找到时抛 RuntimeError，由界面引导去设置里填路径。
    """
    if not soffice:
        raise RuntimeError(
            "未检测到 LibreOffice，收货单转换为 PDF 需要该组件。\n"
            "请在「设置」中填写 soffice.exe 的完整路径（例如 D:\\LibreOffice\\program\\soffice.exe）。")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    sid = re.sub(r'[\\/:*?"<>|\r\n]', "_", str(ship.get('id') or 'DN')).strip(" .") or "DN"
    base = f"{sid}_{stamp}"
    xlsx = out_dir / f"{base}.xlsx"
    pdf = out_dir / f"{base}.pdf"
    fill_workbook(ship, template, xlsx, customer=customer)
    try:
        produced = office.convert(soffice, xlsx, out_dir, "pdf:calc_pdf_Export")
        if produced != pdf:
            produced.replace(pdf)
    except BaseException:
        # 转换失败时清掉本次生成的中间文件：临时工作目录由调用方创建，
        # 窗口已关闭或调用方没走清理分支时，残留的 xlsx / 半成品 pdf 会一直留在磁盘上
        xlsx.unlink(missing_ok=True)
        pdf.unlink(missing_ok=True)
        raise
    finally:
        if not keep_xlsx:
            xlsx.unlink(missing_ok=True)
    return {"pdf": pdf, "xlsx": xlsx if keep_xlsx else None}
