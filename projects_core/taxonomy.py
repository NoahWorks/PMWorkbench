"""Valeo 项目档案标准目录与文件自动归类规则。

移植自 Web 版 engine/proj_store.py（FOLDERS / RULES / classify / build_folders / save_file 的归位逻辑）。
业务规则原样保留，不改动。
"""

from __future__ import annotations

import re
from pathlib import Path

# (相对路径, 分类码, 说明) —— 路径带 / 表示子目录，PPAP 为父级
FOLDERS: list[tuple[str, str, str]] = [
    ('1.1 图纸',        'drawing',   '客户图纸、2D/3D、GD&T'),
    ('1.2 BOM',         'bom',       '物料清单、层级表'),
    ('1.3 材料物性表',  'material',  '材料证明、物性表、MSDS'),
    ('1.4 DFM',         'dfm',       '可制造性分析、模流分析'),
    ('1.5 供应商报价',  'quote',     '询价、比价、供应商报价单'),
    ('1.6 模具资料',    'mold',      '模具方案、T0/T1 报告、修模记录'),
    ('1.7 检具资料',    'gauge',     '检具方案、验收报告'),
    ('1.8 测量方案',    'measure',   'CMM 程序、测量计划、基准定义'),
    ('1.9 尺寸报告',    'dimension', 'FAI、CMM 尺寸报告、全尺寸'),

    ('2.1 样件',        'sample',    '样件申请、样件清单、OTS 件'),
    ('2.2 出货记录',    'shipment',  '发货单、装箱单、快递面单'),

    ('3.1 PPAP',                'ppap',       'PPAP 提交包总目录、提交清单'),
    ('3.1 PPAP/3.1.1 PFMEA',    'pfmea',      'PFMEA 三表（变更尺寸/流程图/FMEA）'),
    ('3.1 PPAP/3.1.2 控制计划',  'control',    'Control Plan'),
    ('3.1 PPAP/3.1.3 过程流程图', 'flow',      'Process Flow Chart'),
    ('3.1 PPAP/3.1.4 MSA',      'msa',        'GR&R、量具重复性再现性'),
    ('3.1 PPAP/3.1.5 CPK-PPK',  'cpk',        '初始过程研究、过程能力报告'),
    ('3.1 PPAP/3.1.6 PSW',      'psw',        'Part Submission Warrant'),
    ('3.1 PPAP/3.1.7 其他',     'ppap_other', 'AAR、实验室资质、客户特殊要求'),

    ('4.1 IMDS',        'imds',      'IMDS 提交记录'),
    ('4.2 RUCSL',       'rucsl',     'Valeo RUCSL / SRM 合规'),
    ('5.1 报价与PO',    'po',        '商务报价、PO、合同'),
    ('5.2 Invoice',     'invoice',   '发票、对账单'),
    ('6.1 会议纪要',    'meeting',   '会议记录、沟通往来'),
    ('0. 待分类',       'unsorted',  '未识别文件，可手动移动'),
]

FOLDER_MAP = {code: name for name, code, _ in FOLDERS}
CODE_OF = {name: code for name, code, _ in FOLDERS}
DESC_OF = {name: desc for name, _code, desc in FOLDERS}

# 顺序敏感：越具体越靠前。全部小写匹配。
RULES: list[tuple[str, list[str]]] = [
    ('measure',   ['测量方案', 'measure plan', 'measurement plan', 'cmm program', '测量计划']),
    ('dimension', ['尺寸报告', 'dimension report', 'fai', '全尺寸', 'layout', 'cmm', '尺寸']),
    ('flow',      ['过程流程图', 'process flow', 'flow chart', '流程图']),
    ('control',   ['控制计划', 'control plan']),
    ('pfmea',     ['pfmea', 'fmea']),
    ('msa',       ['msa', 'gr&r', 'gage r&r', 'grr']),
    ('cpk',       ['cpk', 'ppk', '过程能力', '能力分析']),
    ('psw',       ['psw', 'part submission warrant']),
    ('ppap_other', ['aar', '实验室资质', '客户特殊要求', 'csr']),
    ('ppap',      ['ppap', 'part submission']),
    ('imds',      ['imds']),
    ('rucsl',     ['rucsl', 'srm']),
    ('invoice',   ['invoice', '发票', '对账']),
    ('po',        ['purchase order', '采购单', '订单', 'po_', '_po', 'po-']),
    ('quote',     ['报价', 'quote', 'quotation', 'rfq', '询价', '比价']),
    ('mold',      ['模具', 'mold', 'tooling', 't0报告', 't1报告', '修模']),
    ('gauge',     ['检具', 'gauge', 'fixture', 'checking fixture']),
    ('material',  ['物性', 'material', 'datasheet', 'msds', '材料证明', '材质']),
    ('dfm',       ['dfm', '可制造', '模流', 'moldflow']),
    ('bom',       ['bom', '物料清单', '零件清单']),
    ('drawing',   ['图纸', 'drawing', 'dwg', 'gd&t', 'gdt', '3d', 'step', 'stp']),
    ('sample',    ['样件', 'sample', 'prototype', 'ots件', '首件']),
    ('shipment',  ['出货', '发货', 'shipping', 'delivery', 'packing', '装箱', '快递', '面单']),
    ('meeting',   ['会议', 'meeting', 'minutes', '纪要']),
]

_BAD = re.compile(r'[\\/:*?"<>|\r\n\t]')


def safe_name(s: str, maxlen: int = 60) -> str:
    s = _BAD.sub('_', str(s or '').strip())
    s = re.sub(r'\s+', ' ', s).strip(' .')
    return s[:maxlen] or 'unnamed'


def classify(filename: str) -> str:
    """按文件名猜分类；猜不到进「待分类」(unsorted)。"""
    n = str(filename or '').lower()
    for code, keys in RULES:
        for k in keys:
            if k in n:
                return code
    return 'unsorted'


def leaf_folders() -> list[str]:
    """末级分类文件夹：本身不是别的分类的父目录。"""
    allp = [f for f, _c, _d in FOLDERS]
    return [f for f in allp
            if not any(o != f and o.startswith(f + '/') for o in allp)]


def category_of(rel_path: str) -> tuple[str, str]:
    """由文件相对路径反推 (分类文件夹, 分类码)。

    取路径里最深一级命中的标准目录：「3.1 PPAP/3.1.5 CPK-PPK/x.xlsx」算 cpk，
    直接放在父级的「3.1 PPAP/提交清单.xlsx」算 ppap；不在标准目录下的归 unsorted。
    """
    parts = str(rel_path or '').replace('\\', '/').split('/')
    hit = ('0. 待分类', 'unsorted')
    for i in range(1, len(parts)):
        prefix = '/'.join(parts[:i])
        if prefix in CODE_OF:
            hit = (prefix, CODE_OF[prefix])
    return hit


def build_folders(project_dir: Path, part_nos: list[str]) -> list[str]:
    """按「分类 / 零件号」建目录。

    只有 2 个及以上零件时才分零件子目录；单零件项目不多加一层。
    返回实际创建的相对路径列表。
    """
    pns = [safe_name(x, 30) for x in part_nos if str(x or '').strip()]
    multi = len(pns) >= 2
    created = []
    for folder, _code, _desc in FOLDERS:
        (project_dir / folder).mkdir(parents=True, exist_ok=True)
        created.append(folder)
    if multi:
        for leaf in leaf_folders():
            for pn in pns:
                (project_dir / leaf / pn).mkdir(parents=True, exist_ok=True)
                created.append(f'{leaf}/{pn}')
    return created


def locate_dest(project_dir: Path, part_nos: list[str], filename: str,
                code: str | None = None) -> tuple[Path, str]:
    """决定文件应落在哪个目录：自动分类 + 多零件时按文件名中的零件号进子目录。

    返回 (目标目录 Path, 分类码)。不负责创建目录/写文件。
    """
    code = code if code in FOLDER_MAP else classify(filename)
    dest_dir = project_dir / FOLDER_MAP.get(code, FOLDER_MAP['unsorted'])

    pns = [safe_name(x, 30) for x in (part_nos or []) if str(x or '').strip()]
    if len(pns) >= 2:
        up = Path(str(filename or '')).name.upper()
        hit = next((x for x in pns if x.upper() in up), None)
        if hit:
            dest_dir = dest_dir / hit
    return dest_dir, code
