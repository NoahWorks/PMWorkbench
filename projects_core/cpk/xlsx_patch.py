#!/usr/bin/env python3
"""通用 xlsx 单元格改写器（纯 XML，不经 openpyxl 保存）

为什么必须这样：
  openpyxl 保存 xlsx 会丢掉模板里的 chart / drawing / media（图片、Logo）。
  实测：双边模板 media 11 → 3，单边模板 drawing 5 → 3。
  这些图表是报告的核心内容，不能丢。
  所以所有模板写入一律走 zipfile + 正则就地改 XML，其余文件原样保留。

同时清空公式缓存并置 fullCalcOnLoad，保证 Excel/WPS 打开即重算。
"""
import re
import zipfile
from pathlib import Path

_XML_ILLEGAL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')  # XML 不接受的控制字符
CELL_RE = re.compile(r'<c\b[^>]*?/>|<c\b[^>]*?>.*?</c>', re.S)


class Formula(str):
    """显式标记的模板公式（如 =COUNT(...)）。

    只有用 Formula 包装的字符串才写成公式单元格；普通字符串一律按文本
    （inlineStr）写入——用户填的零件号/特性名以 =、+、-、@ 开头也不会
    被 Excel 当公式执行。"""


def col_to_idx(col: str) -> int:
    """A->0, B->1, ..., Z->25, AA->26"""
    n = 0
    for ch in col:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _make_cell(coord: str, value, style_attr: str = "") -> str:
    """value: None -> 空单元格；str -> inlineStr；数值 -> <v>"""
    if value is None:
        return f'<c r="{coord}"{style_attr}/>'
    if isinstance(value, Formula):
        text = _XML_ILLEGAL.sub('', str(value))
        f = ((text[1:] if text.startswith('=') else text)
             .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
        return f'<c r="{coord}"{style_attr}><f>{f}</f></c>'
    if isinstance(value, str):
        esc = (_XML_ILLEGAL.sub('', value).replace("&", "&amp;").replace("<", "&lt;")
                   .replace(">", "&gt;").replace('"', "&quot;"))
        return f'<c r="{coord}"{style_attr} t="inlineStr"><is><t xml:space="preserve">{esc}</t></is></c>'
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, float):
        v = repr(round(value, 10))
        if v.endswith(".0"):
            v = v[:-2]
    else:
        v = str(value)
    return f'<c r="{coord}"{style_attr}><v>{v}</v></c>'


def strip_cached_values(sheet_xml: str) -> str:
    """删除公式单元格的 <v> 缓存，强制重算"""
    pat = re.compile(r'(<c\b[^>]*>)(<f\b[^>]*>.*?</f>)(<v>.*?</v>)?(</c>)', re.S)
    return pat.sub(lambda m: m.group(1) + m.group(2) + m.group(4), sheet_xml)


def patch_cells(sheet_xml: str, updates: dict) -> str:
    """就地写入/替换单元格，保留原样式与行顺序"""
    by_row = {}
    for coord, val in updates.items():
        m = re.match(r"([A-Z]+)(\d+)$", coord)
        if not m:
            raise ValueError(f"bad coord {coord}")
        by_row.setdefault(int(m.group(2)), []).append(
            (col_to_idx(m.group(1)), m.group(1), coord, val))

    for rownum, items in sorted(by_row.items()):
        items.sort()
        row_pat = re.compile(r'<row r="%d"([^>]*?)(?:/>|>(.*?)</row>)' % rownum, re.S)
        rm = row_pat.search(sheet_xml)
        if rm is None:
            new_cells = "".join(_make_cell(c, v) for _, _, c, v in items)
            new_row = f'<row r="{rownum}">{new_cells}</row>'
            sheet_xml = sheet_xml.replace("</sheetData>", new_row + "</sheetData>", 1)
            continue

        attrs, inner = rm.group(1), (rm.group(2) or "")
        cells = [(col_to_idx(mm.group(1) if False else re.search(r'r="([A-Z]+)\d+"', mm.group(0)).group(1)),
                  mm.group(0)) for mm in CELL_RE.finditer(inner)]
        cell_map = {c[0]: c[1] for c in cells}

        for _, col, coord, val in items:
            ci = col_to_idx(col)
            old = cell_map.get(ci)
            style_attr = ""
            if old:
                sm = re.search(r'\ss="(\d+)"', old)
                if sm:
                    style_attr = f' s="{sm.group(1)}"'
            else:
                for k in sorted((k for k in cell_map if k < ci), reverse=True)[:1] + \
                         sorted(k for k in cell_map if k > ci)[:1]:
                    sm = re.search(r'\ss="(\d+)"', cell_map[k])
                    if sm:
                        style_attr = f' s="{sm.group(1)}"'
                        break
            cell_map[ci] = _make_cell(coord, val, style_attr)

        new_inner = "".join(cell_map[k] for k in sorted(cell_map))
        sheet_xml = sheet_xml[:rm.start()] + f'<row r="{rownum}"{attrs}>{new_inner}</row>' + sheet_xml[rm.end():]

    return sheet_xml


def resolve_sheets(zip_data: dict) -> dict:
    """sheet 名 → xl/worksheets/xxx.xml 路径"""
    wb = zip_data['xl/workbook.xml'].decode('utf-8')
    rels = zip_data['xl/_rels/workbook.xml.rels'].decode('utf-8')
    rel_map = dict(re.findall(r'<Relationship[^>]*Id="([^"]+)"[^>]*Target="([^"]+)"', rels))
    rel_map.update({k: v for v, k in re.findall(r'<Relationship[^>]*Target="([^"]+)"[^>]*Id="([^"]+)"', rels)})
    out = {}
    for m in re.finditer(r'<sheet\b([^>]*)/>', wb):
        attrs = m.group(1)
        name = re.search(r'name="([^"]+)"', attrs)
        rid = re.search(r'r:id="([^"]+)"', attrs)
        if not (name and rid):
            continue
        tgt = rel_map.get(rid.group(1), '')
        tgt = tgt.lstrip('/')
        if not tgt.startswith('xl/'):
            tgt = 'xl/' + tgt
        out[name.group(1)] = tgt
    return out


def apply_numfmt(data: dict, sheet_key: str, cells: list[str], fmt_code: str) -> None:
    """给指定单元格套自定义数字格式（只改显示，不改值）。

    必须走 XML 而不是 openpyxl：openpyxl 重存会丢图表和图片。
    """
    if not cells:
        return
    st = data["xl/styles.xml"].decode("utf-8")

    # 1. 新增 numFmt（自定义格式 id 从 164 起）
    ids = [int(x) for x in re.findall(r'<numFmt numFmtId="(\d+)"', st)]
    nid = max(ids + [163]) + 1
    fmt_xml = f'<numFmt numFmtId="{nid}" formatCode="{fmt_code}"/>'
    if "<numFmts" in st:
        st = re.sub(r'<numFmts count="(\d+)"',
                    lambda m: f'<numFmts count="{int(m.group(1)) + 1}"', st, count=1)
        st = st.replace("</numFmts>", fmt_xml + "</numFmts>", 1)
    else:
        st = st.replace("<cellXfs",
                        f'<numFmts count="1">{fmt_xml}</numFmts><cellXfs', 1)

    # 2. 复制一个 cellXfs 项，把 numFmtId 换成新 id，得到新的 s 索引
    m = re.search(r'<cellXfs count="(\d+)">(.*?)</cellXfs>', st, re.S)
    if not m:
        return
    _, body = int(m.group(1)), m.group(2)
    # count 属性不可信（实测模板里写 208、实际 210 个），索引必须按真实条数算，
    # 否则新 s 指到已有的 General 样式上，格式静默失效
    real = re.findall(r'<xf\b[^>]*?(?:/>|>.*?</xf>)', body, re.S)
    base = re.search(r'<xf[^>]*/>|<xf[^>]*>.*?</xf>', body, re.S)
    if not base:
        return
    xf = base.group(0)
    new_xf = re.sub(r'numFmtId="\d+"', f'numFmtId="{nid}"', xf, count=1)
    if 'numFmtId=' not in new_xf:
        new_xf = new_xf.replace("<xf ", f'<xf numFmtId="{nid}" ', 1)
    # 不加 applyNumberFormat，Excel 会忽略 numFmtId 直接用 General
    if 'applyNumberFormat' in new_xf:
        new_xf = re.sub(r'applyNumberFormat="\d"', 'applyNumberFormat="1"', new_xf, count=1)
    else:
        new_xf = new_xf.replace("<xf ", '<xf applyNumberFormat="1" ', 1)
    new_idx = len(real)
    st = st.replace(m.group(0),
                    f'<cellXfs count="{new_idx + 1}">{body}{new_xf}</cellXfs>', 1)
    data["xl/styles.xml"] = st.encode("utf-8")

    # 3. 把这些单元格的 s 改成新索引
    xml = data[sheet_key].decode("utf-8")
    for coord in cells:
        col = re.match(r"([A-Z]+)(\d+)$", coord)
        if not col:
            continue
        pat = re.compile(r'<c r="%s"([^>]*?)(/>|>(.*?)</c>)' % coord, re.S)
        mm = pat.search(xml)
        if not mm:
            continue
        attrs = mm.group(1)
        if ' s="' in attrs:
            attrs = re.sub(r' s="\d+"', f' s="{new_idx}"', attrs, count=1)
        else:
            attrs = f' s="{new_idx}"' + attrs
        tail = mm.group(2)
        xml = xml[:mm.start()] + f'<c r="{coord}"{attrs}{tail}' + xml[mm.end():]
    data[sheet_key] = xml.encode("utf-8")


def build(template, out, sheet_updates: dict, set_full_calc=True, numfmts=None):
    """sheet_updates: {sheet名: {坐标: 值}}；值为 None 表示清空该格。
    numfmts: {sheet名: (格式代码, [坐标...])}，只改显示格式不改值。"""
    template, out = Path(template), Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(template) as zin:
        names = zin.namelist()
        data = {n: zin.read(n) for n in names}

    smap = resolve_sheets(data)
    for sheet_name, updates in sheet_updates.items():
        key = smap.get(sheet_name)
        if not key or key not in data:
            raise KeyError(f'找不到 sheet {sheet_name}（可用：{list(smap)}）')
        xml = data[key].decode('utf-8')
        xml = patch_cells(xml, updates)
        data[key] = xml.encode('utf-8')

    for sheet_name, (fmt, cells) in (numfmts or {}).items():
        key = smap.get(sheet_name)
        if key and key in data:
            apply_numfmt(data, key, cells, fmt)

    # 关键：所有 worksheet 都要清公式缓存，不只是被改写的表。
    # 否则未被改写的表（如 Synthesis）会保留模板旧缓存值，
    # LibreOffice/Excel 可能直接显示旧值而不重算 —— 实测 PPK 模板就是这样，
    # 不同点数下读回的 Cpk 完全相同（都是模板示例数据的值）。
    for n in list(data.keys()):
        if re.match(r'xl/worksheets/sheet\d+\.xml$', n):
            data[n] = strip_cached_values(data[n].decode('utf-8')).encode('utf-8')

    if set_full_calc:
        wb = data['xl/workbook.xml'].decode('utf-8')
        if '<calcPr' in wb:
            wb = re.sub(r'<calcPr([^>]*?)/>',
                        lambda m: '<calcPr' + re.sub(r'\s*fullCalcOnLoad="[^"]*"', '', m.group(1)) + ' fullCalcOnLoad="1"/>',
                        wb)
        else:
            wb = wb.replace('</workbook>', '<calcPr calcId="191029" fullCalcOnLoad="1"/></workbook>')
        data['xl/workbook.xml'] = wb.encode('utf-8')

    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as zout:
        for n in names:
            zout.writestr(n, data[n])
    return out


