#!/usr/bin/env python3
"""CPK/PPK 报告申请单 —— Excel 标准表单生成与解析（移植自 Web 版 engine/cpk/form_template.py）

用途：用户在一张 Excel 里填好要生成的报告清单（零件号、特性、规格、
报表类型、份数等），导入软件后批量生成对应报告。

设计要点：
  · 一行 = 一份报告。多零件、多特性、多腔号都在一张表里列清楚
  · 表头用中文，带批注说明取值规则，避免填错
  · 保留「模板」可选列，留空即自动生成
  · 内置 Linkrod 6 条标准特性作为参考页，可直接复制

与界面无关，可独立测试。

openpyxl（会间接加载 NumPy）延迟到真正生成 / 解析工作簿时才加载，
HEADERS / SAMPLE_ROWS 等常量可独立使用，不拖慢启动。
"""
from __future__ import annotations

from datetime import date as _date, datetime as _datetime
from pathlib import Path


def _load_openpyxl() -> None:
    """首次读写工作簿时才加载 openpyxl，并注入模块全局（含样式常量）。"""
    global Workbook, load_workbook, Comment, Alignment, Border, Font
    global PatternFill, Side, get_column_letter, DataValidation
    global HDR_FILL, HDR_FONT, REQ_FONT, THIN, BORDER
    if "Workbook" in globals():
        return
    from openpyxl import Workbook, load_workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    HDR_FILL = PatternFill('solid', fgColor='1F3A52')
    HDR_FONT = Font(color='FFFFFF', bold=True, size=10)
    REQ_FONT = Font(color='FFD08A', bold=True, size=10)
    THIN = Side(style='thin', color='B8C4CE')
    BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


# 依赖 openpyxl 的公开名：外部访问时经模块 __getattr__ 懒加载（PEP 562）
_LAZY_NAMES = ("HDR_FILL", "HDR_FONT", "REQ_FONT", "THIN", "BORDER")


def __getattr__(name: str):
    if name in _LAZY_NAMES:
        _load_openpyxl()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_NAMES))

HEADERS = [
    # (列名, 宽度, 批注, 必填)
    ('零件号', 18, '如 P-1001，必填；同一张表可填写不同零件号。', True),
    ('零件描述', 22, '如 LINK ASSY LHD，选填', False),
    ('图号', 20, '仅单边报告打印在「图号 / Drawing」栏，如 DRW_WCA7376_001；'
                 '双边报告模板没有这一栏，不使用，选填', False),
    ('图纸版本', 12, '仅单边报告打印在「更改状态 / Rev.」栏，如 A.01；'
                     '双边报告模板没有这一栏，不使用，选填', False),
    ('单位', 9, '默认 mm；单边报告打印在「单位 / Unit」栏，如 N / N·m / mm', False),
    ('日期', 13, '格式 2026.11.19 或 2026-12-12；单元格设为 Excel 日期格式也能正确识别；留空则取当天', False),
    ('菱形', 9, 'black=黑菱形◆(CPK>1.67/PPK>2)；white=白菱形◇(CPK>1/PPK>1.33)；留空按 black 处理', False),
    ('腔号数', 9, '需出具报告的腔号数，填 1 表示不分腔；如填 2 则生成 -1、-2 两份', False),
    ('特殊特性', 20, '如 第一次脱拔力 / 扭力 / 总成中心距，必填', True),
    ('测量方式', 12, '如 CMM / 脱拔力机 / 扭力机，留空则默认 CMM', False),
    ('报表类型', 11, 'CPK 或 PPK，必填', True),
    ('正常值', 11, '名义值，选填', False),
    ('上限', 11, '双边规格必填；仅填上限为单边 MAX；两者均填为双边', False),
    ('下限', 11, '双边规格必填；仅填下限为单边 MIN', False),
    ('数量', 9, '测量点数：双边 30~125（模板在 30 点以下不计算能力值）；单边仅限 100 或 125', False),
    ('份数', 8, '每腔生成份数，默认 1', False),
    ('小数位', 9, '留空则自动确定；公差过小时将自动提升并提示', False),
    ('模板', 20, '选填。留空则按规格自动选择；填写时必须与本行的规格类型（双边 / 单边）、报表类型、点数匹配，不匹配会在生成时提示错误。', False),
]

# 列顺序必须与 HEADERS 完全一致：零件号/零件描述/图号/图纸版本/日期/菱形/…
SAMPLE_ROWS = [
    ['P-1001', '主连杆', 'DRW_P1001_001', 'A.01', 'mm', '2026.01.01', 'black', 2, '第一次脱拔力', '脱拔力机', 'CPK', '', 550, 351, 125, 1, '', ''],
    ['P-1001', '主连杆', 'DRW_P1001_001', 'A.01', 'N', '2026.01.01', 'black', 2, '扭力', '扭力机', 'CPK', '', 0.5, '', 125, 1, '', ''],
    ['P-1001', '主连杆', 'DRW_P1001_001', 'A.01', 'N', '2026.01.01', 'black', 2, '拉力', '拉力机', 'PPK', '', '', 2800, 125, 1, '', ''],
    ['P-1002', '从连杆', 'DRW_P1002_001', 'A.01', 'mm', '2026.01.01', 'black', 2, '总成中心距', 'CMM', 'PPK', '', 10.05, 9.95, 100, 1, '', ''],
]

def _guard_cell(cell):
    """防公式注入：用户文本以 =、+、-、@ 等开头时强制按文本保存。"""
    v = cell.value
    if isinstance(v, str) and v.lstrip(" \t\r\n")[:1] in ("=", "+", "-", "@", "|", "%"):
        cell.data_type = "s"
        cell.quotePrefix = True


def build_template(path: Path, rows: list[dict] | None = None) -> Path:
    """按规格生成申请单工作簿，返回保存路径。

    rows 为空时用示例行（供供应商填写的空白模板）；
    传入 items 时按当前表格内容逐行写入，用于存档或发给别人继续改。
    """
    _load_openpyxl()
    wb = Workbook()
    ws = wb.active
    ws.title = '报告清单'

    ws.append(['CPK / PPK 报告申请单'])
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(HEADERS))
    t = ws.cell(1, 1)
    t.font = Font(bold=True, size=14, color='1F3A52')
    t.alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[1].height = 28

    ws.append(['每行对应一份报告。带 * 的列为必填。填写并保存后，在软件的 CPK / PPK 页点击「导入申请单」即可批量生成。'])
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(HEADERS))
    n = ws.cell(2, 1)
    n.font = Font(size=9, color='666666')
    n.alignment = Alignment(horizontal='left', vertical='center')

    hdr_row = 3
    for i, (name, width, tip, req) in enumerate(HEADERS, start=1):
        c = ws.cell(hdr_row, i, ('* ' if req else '') + name)
        c.fill = HDR_FILL
        c.font = REQ_FONT if req else HDR_FONT
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        c.border = BORDER
        if tip:
            c.comment = Comment(tip, '工作台')
            c.comment.width, c.comment.height = 320, 110
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.row_dimensions[hdr_row].height = 30

    if rows:
        data = [_item_to_row(it) for it in rows]
    else:
        data = SAMPLE_ROWS
    for r in data:
        ws.append(r)
    for row in ws.iter_rows(min_row=hdr_row + 1, max_row=hdr_row + len(data),
                            max_col=len(HEADERS)):
        for c in row:
            _guard_cell(c)      # 申请单回写用户文本，不能变成公式

    for row in ws.iter_rows(min_row=hdr_row + 1, max_row=hdr_row + max(len(data), 4) + 40,
                            max_col=len(HEADERS)):
        for c in row:
            c.border = BORDER
            c.font = Font(size=10)
            c.alignment = Alignment(vertical='center')

    # 下拉：菱形 / 报表类型
    dv1 = DataValidation(type='list', formula1='"black,white"', allow_blank=True)
    ws.add_data_validation(dv1)
    # 下拉必须加在对应的列上（按列名取列号，不写死字母）：菱形是第 7 列，不是图纸版本列
    col = lambda name: get_column_letter([h[0] for h in HEADERS].index(name) + 1)
    dv1.add(f'{col("菱形")}{hdr_row + 1}:{col("菱形")}{hdr_row + 200}')

    dv2 = DataValidation(type='list', formula1='"CPK,PPK"', allow_blank=True)
    ws.add_data_validation(dv2)
    dv2.add(f'{col("报表类型")}{hdr_row + 1}:{col("报表类型")}{hdr_row + 200}')

    # 第二页：填写说明
    ws2 = wb.create_sheet('填写说明')
    lines = [
        ('使用说明', ''),
        ('1', '在「报告清单」页从第 4 行开始填写，每行一个特性。示例 4 行可直接替换为实际数据。'),
        ('2', '必填列：零件号、特殊特性、报表类型；其余列留空则采用默认值。'),
        ('3', '规格填写：上下限均填为双边规格；仅填上限为单边 MAX；仅填下限为单边 MIN。'),
        ('4', '腔号数填 2 则自动生成 -1、-2 两份；份数填 2 则每腔生成 2 份。'),
        ('5', '保存后回到软件，点击「导入申请单」选择本文件，清单将自动填入表格，核对后点击生成。'),
        ('', ''),
        ('注意事项', ''),
        ('点数', '单边规格（仅上限或下限）数量只能填写 100 或 125，其他数值将提示错误。'),
        ('双边点数', '双边规格少于 30 点时，模板按统计惯例不计算 Cp/Cpk，仅输出正态性检验；因此双边点数需在 30~125 之间。'),
        ('公差很小', '例如公差 0.1 配 2 位小数时，数据离散化过粗将导致正态检验失败，程序会自动提升小数位并标注 *。'),
        ('模板', '通常留空，由系统按规格自动选择；填写时必须与本行规格匹配，否则生成时会提示错误。'),
        ('图号与版本', '仅单边报告打印；双边报告模板没有这两栏，导入后不使用。'),
        ('实测数据', '如需用实验室实测数据出报告（不重抽、如实判定），请在软件表格的「实测数据」列录入。'),
        ('', ''),
        ('菱形选择', ''),
        ('◆ black', '黑菱形：CPK > 1.67，PPK > 2（关键特性要求）'),
        ('◇ white', '白菱形：CPK > 1，PPK > 1.33（一般特性要求）'),
    ]
    for k, v in lines:
        ws2.append([k, v])
    ws2.column_dimensions['A'].width = 14
    ws2.column_dimensions['B'].width = 88
    for row in ws2.iter_rows():
        row[0].font = Font(bold=True, size=10, color='1F3A52')
        row[1].font = Font(size=10)
        row[1].alignment = Alignment(wrap_text=True, vertical='top')

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


# 表头顺序 → item 字段（导出当前表格时按这个映射写回 Excel）
_ROW_ORDER = [
    ('part_no', '零件号'), ('part_desc', '零件描述'), ('drawing', '图号'),
    ('rev', '图纸版本'), ('unit', '单位'), ('date', '日期'), ('diamond', '菱形'),
    ('cavity', '腔号数'), ('char', '特殊特性'), ('means', '测量方式'),
    ('report', '报表类型'), ('nominal', '正常值'), ('usl', '上限'), ('lsl', '下限'),
    ('n', '数量'), ('copies', '份数'), ('decimals', '小数位'), ('tpl', '模板'),
]


def _item_to_row(it: dict) -> list:
    """把界面表格的一行（item dict）转成申请单的一行单元格。"""
    def g(key, default=''):
        v = it.get(key)
        return default if v in (None, '') else v
    return [
        g('part_no'), g('part_desc'), g('drawing'), g('rev'), g('unit') or 'mm',
        g('date'), g('diamond', 'black'), g('cavity', 1), g('char'), g('means', 'CMM'),
        g('report', 'CPK'), g('nominal'), g('usl'), g('lsl'), g('n', 125),
        g('copies', 1), g('decimals'), g('tpl'),
    ]


# ---------------------------------------------------------------- 解析

def _num(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _txt(v):
    if v is None:
        return ''
    return str(v).strip()


def _date_txt(v):
    """日期列：Excel 日期格式（datetime / date）统一输出为 YYYY-MM-DD，其余按文本原样保留。"""
    if v is None:
        return ''
    if isinstance(v, _datetime):
        return v.strftime('%Y-%m-%d')
    if isinstance(v, _date):
        return v.strftime('%Y-%m-%d')
    return str(v).strip()


def parse_workbook(path: Path) -> dict:
    """解析申请单，返回 {base, items, warnings}

    表头行自动定位（找含「零件号」的行），避免用户插行导致错位。
    """
    _load_openpyxl()
    wb = load_workbook(path, data_only=True)
    ws = None
    for name in wb.sheetnames:
        if '清单' in name or '报告' in name:
            ws = wb[name]
            break
    if ws is None:
        ws = wb[wb.sheetnames[0]]

    hdr_row = None
    col_map = {}
    for r in range(1, min(ws.max_row, 15) + 1):
        vals = [_txt(ws.cell(r, c).value) for c in range(1, min(ws.max_column, 30) + 1)]
        if any('零件号' in v for v in vals):
            hdr_row = r
            for i, v in enumerate(vals, start=1):
                k = v.replace('*', '').strip()
                if k:
                    col_map[k] = i
            break
    if hdr_row is None:
        raise RuntimeError('未找到表头行（需包含「零件号」列）')

    def get(row, key, default=None):
        c = col_map.get(key)
        if not c:
            return default
        return ws.cell(row, c).value

    items, warnings = [], []
    base = {}
    for r in range(hdr_row + 1, ws.max_row + 1):
        part = _txt(get(r, '零件号'))
        char = _txt(get(r, '特殊特性'))
        rep = _txt(get(r, '报表类型')).upper()
        if not part and not char:
            continue
        if not part:
            warnings.append(f'第 {r} 行缺少零件号，已跳过')
            continue
        if not char:
            warnings.append(f'第 {r} 行缺少特殊特性，已跳过')
            continue
        if rep not in ('CPK', 'PPK'):
            warnings.append(f'第 {r} 行报表类型「{rep}」无效，已按 CPK 处理')
            rep = 'CPK'

        usl = _num(get(r, '上限'))
        lsl = _num(get(r, '下限'))
        if usl is None and lsl is None:
            warnings.append(f'第 {r} 行（{char}）未填写上下限，已跳过')
            continue

        n = _num(get(r, '数量'))
        n = n if n is not None else (100 if (usl is None or lsl is None) else 125)
        copies = _num(get(r, '份数'))
        copies = copies if copies is not None else 1

        it = {
            'char': char,
            'means': _txt(get(r, '测量方式')) or 'CMM',
            'report': rep,
            'nominal': _num(get(r, '正常值')),
            'usl': usl,
            'lsl': lsl,
            'n': n,
            'copies': copies,
            'decimals': _num(get(r, '小数位')),
            'part_no': part,
        }
        diamond = _txt(get(r, '菱形')).lower()
        if diamond in ('black', 'white'):
            it['diamond'] = diamond
        elif diamond:
            warnings.append(f'第 {r} 行菱形「{diamond}」无效，已按 black（黑菱形）处理')
        dec_raw = get(r, '小数位')
        if dec_raw not in (None, ''):
            dec = it['decimals']
            if dec is None:
                warnings.append(f'第 {r} 行小数位「{dec_raw}」不是数字，已按自动处理')
            elif dec != int(dec) or not 0 <= dec <= 10:
                warnings.append(f'第 {r} 行小数位「{dec_raw}」需为 0~10 的整数，生成时会报错')
        cavity = _num(get(r, '腔号数'))
        if cavity is not None:
            it['cavity'] = cavity
        tpl = _txt(get(r, '模板'))
        if tpl:
            it['tpl'] = tpl
        desc = _txt(get(r, '零件描述'))
        if desc:
            it['part_desc'] = desc
        drawing = _txt(get(r, '图号'))
        if drawing:
            it['drawing'] = drawing
        rev = _txt(get(r, '图纸版本'))
        if rev:
            it['rev'] = rev
        # 单位留空按 mm：单边模板 L9 默认印 N，不显式写会把 mm 尺寸标成 N
        it['unit'] = _txt(get(r, '单位')) or 'mm'

        date = _date_txt(get(r, '日期'))
        if date:
            it['date'] = date
        items.append(it)

    if not items:
        raise RuntimeError('表格中没有有效数据行')

    base['part_no'] = items[0]['part_no']
    base['part_desc'] = items[0].get('part_desc', '')
    base['date'] = items[0].get('date', '')
    base['diamond'] = items[0].get('diamond', 'black')
    base['drawing'] = items[0].get('drawing', '')
    base['rev'] = items[0].get('rev', '')
    return {'base': base, 'items': items, 'warnings': warnings}
