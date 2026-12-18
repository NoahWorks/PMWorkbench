"""CPK/PPK 任务编排：校验 → 展开 → 逐份生成。

展开规则：零件号 × 特性 × 腔号 × 份数。每行可自带零件号 / 腔号（Excel 申请单导入的场景），
没带才用表头的基础信息。

线程约定：run() 只做计算和写临时文件，不碰数据库；归档由调用方在主线程完成
（SQLite 连接不能跨线程共用）。
"""

from __future__ import annotations

import math
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .engine import MAX_DECIMALS, MIN_NORMAL_POINTS, CpkEngine, Spec

MAX_POINTS = 125
#: 单行腔号数上限（超过就没有实际意义，且会静默生成上千份报告）
MAX_CAVITY = 50
#: 单行份数上限
MAX_COPIES = 20
#: 单行展开份数上限（腔号数 × 份数）
MAX_PER_ROW = 200
#: 整批份数上限
MAX_JOBS = 500


@dataclass
class Job:
    """展开后的一份报告任务"""
    part_no: str
    item: dict
    cavity: int
    copy: int
    cav_n: int
    copies_n: int = 1               # 规范化后的份数（行数据里可能是 "2" 这样的字符串，不要回头再取）
    ball: bool = False              # 球头模式（Linkrod）：文件名带规格描述和零件号
    desc: str = ""
    date: str = ""
    diamond: str = "black"
    drawing: str = ""               # 图号（模板 E7）
    rev: str = ""                   # 图纸版本 / 更改状态（模板 L7）
    unit: str = "mm"                # 单位（单边模板 L9），默认 mm

    @property
    def label(self) -> str:
        name = self.item.get("char") or self.item.get("spec") or "未命名"
        tag = f" 腔{self.cavity}" if self.cav_n > 1 else ""
        tag += f" 第{self.copy}份" if self.copies_n > 1 else ""
        return f"{name}{tag}".strip()


@dataclass
class JobResult:
    ok: bool
    error: str = ""
    file: Path | None = None
    name: str = ""
    char: str = ""
    report: str = "CPK"
    cavity: int = 1
    copy: int = 1
    part_no: str = ""
    source: str = "auto"        # auto（自动生成）/ python（无 LibreOffice，Python 计算）
    cp: float | None = None
    cpk: float | None = None
    pp: float | None = None
    ppk: float | None = None
    n: int | None = None
    normal_ok: bool | None = None
    acceptable: bool | None = None
    attempt: int = 0
    warning: str = ""
    dec_used: int | None = None      # 实际用于生成的小数位（自动升位后可能大于设定值）
    dec_display: int | None = None   # 表格里显示的小数位（始终等于用户设定值）
    dec_upgraded: int = 0            # 升了几位（0 = 未升位）
    dec_note: str = ""               # 升位说明，直接给用户看
    decimals_note: str = ""
    py_cpk: float | None = None
    est_out_of_tol: float | None = None  # 模板预估的超差数量（按正态分布推算，非实际点数）
    template: str = ""
    manual_by_python: bool = False    # 实测数据报告：未经 LibreOffice 重算，能力值由内置算法计算
    target: list | None = None
    archived_to: str = ""       # 归档后的相对路径（主线程填）
    item: dict | None = None    # 该行的原始数据快照，用于「单行重跑」

    @property
    def is_ppk(self) -> bool:
        """报表类型是唯一权威，不能用某次计算恰好返回了哪些字段猜测。"""
        return self.report.upper() == "PPK"

    def metrics(self) -> tuple[float | None, float | None]:
        """(Pp 或 Cp, Ppk 或 Cpk)"""
        return (self.pp, self.ppk) if self.is_ppk else (self.cp, self.cpk)

    def key_metric(self) -> float | None:
        return self.ppk if self.is_ppk else self.cpk


# ---------------------------------------------------------------- 校验
def _parse_int(raw) -> tuple[int | None, str]:
    """把界面 / Excel 传来的值解析成整数，返回 (值, 错误文案)。

    接受 2、2.0、"2"、"2.0"、"1e2"、"1,000"；不整数的（2.5）与无法解析的给中文提示，
    不抛英文异常。
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, ""
    if isinstance(raw, bool):
        return None, "必须是整数"
    if isinstance(raw, (int, float)):
        f = float(raw)
    else:
        s = str(raw).replace(",", "").strip()
        try:
            f = float(s)
        except (TypeError, ValueError):
            return None, f"「{raw}」不是数字，请填写整数"
    if not math.isfinite(f):
        return None, f"「{raw}」不是有效数字，请填写整数"
    if abs(f - round(f)) > 1e-9:
        return None, f"「{raw}」不是整数，请填写整数"
    return int(round(f)), ""


def validate(items: list[dict]) -> str | None:
    """提交前拦住规格错误。返回第一条错误的文案；全部合法返回 None。

    """
    if not items:
        return "至少填写一行特性（上限或下限）"
    for i, it in enumerate(items, start=1):
        name = it.get("char") or f"第 {i} 行"
        usl, lsl = it.get("usl"), it.get("lsl")
        nominal = it.get("nominal")
        data = it.get("data") or []
        has_data = bool(data)
        if usl in (None, "") and lsl in (None, ""):
            return f"第 {i} 行「{name}」：上限与下限至少填写一项"
        usl_v, lsl_v = _f(usl), _f(lsl)
        if usl not in (None, "") and usl_v is None:
            return f"第 {i} 行「{name}」：上限「{usl}」不是数字"
        if lsl not in (None, "") and lsl_v is None:
            return f"第 {i} 行「{name}」：下限「{lsl}」不是数字"
        if nominal not in (None, "") and _f(nominal) is None:
            return f"第 {i} 行「{name}」：正常值「{nominal}」不是数字"
        decimals = it.get("decimals")
        if decimals not in (None, ""):
            dv, derr = _parse_int(decimals)
            if derr or dv is None:
                return f"第 {i} 行「{name}」：小数位{derr or '不是整数'}"
            if not 0 <= dv <= MAX_DECIMALS:
                return (f"第 {i} 行「{name}」：小数位需在 0~{MAX_DECIMALS} 之间"
                        f"（当前 {decimals}）")
        diamond = str(it.get("diamond") or "").strip().lower()
        if diamond and diamond not in ("black", "white"):
            return (f"第 {i} 行「{name}」：菱形「{it.get('diamond')}」无效，"
                    "只能填 black（黑菱形）或 white（白菱形）")
        report = str(it.get("report") or "").strip().upper()
        if report and report not in ("CPK", "PPK"):
            return f"第 {i} 行「{name}」：报表类型「{it.get('report')}」无效，只能是 CPK 或 PPK"
        if has_data and any(_f(v) is None for v in data):
            return (f"第 {i} 行「{name}」：实测数据包含无效数值，"
                    "请只填写有限数字（不能为 NaN 或 Inf）")
        if usl_v is not None and lsl_v is not None and usl_v <= lsl_v:
            return f"第 {i} 行「{name}」：上限必须大于下限（当前 {lsl} ~ {usl}）"
        single = usl_v is None or lsl_v is None

        # ---- 点数：实测数据按实际点数，自动生成按填写值
        if has_data:
            n = len(data)
            if n < 2:
                return f"第 {i} 行「{name}」：实测数据至少需要 2 个点"
            if n > MAX_POINTS:
                return f"第 {i} 行「{name}」：实测数据 {n} 个点，模板最多支持 {MAX_POINTS} 个点"
            if single and n % 5:
                return (f"第 {i} 行「{name}」：单边模板按 5 个点一组排版，"
                        f"实测数据需为 5 的倍数（当前 {n} 个点）")
        else:
            raw_n = it.get("n")
            if raw_n in (None, ""):
                n = 100
            else:
                n, err = _parse_int(raw_n)
                if err:
                    return f"第 {i} 行「{name}」：点数{err}"
            if single:
                if n not in (100, 125):
                    return f"第 {i} 行「{name}」：单边规格（只有上限或下限）点数只能是 100 或 125"
            elif not (MIN_NORMAL_POINTS <= n <= MAX_POINTS):
                return (f"第 {i} 行「{name}」：双边规格点数需在 {MIN_NORMAL_POINTS}~{MAX_POINTS} 之间"
                        f"（模板在 {MIN_NORMAL_POINTS} 点以下不计算能力值，只输出 N/A）")

        # ---- 腔号数 / 份数
        cav = cps = 1
        for label, raw, cap in (("腔号数", it.get("cavity"), MAX_CAVITY),
                                ("份数", it.get("copies"), MAX_COPIES)):
            if raw in (None, ""):
                continue
            v, err = _parse_int(raw)
            if err:
                return f"第 {i} 行「{name}」：{label}{err}"
            if v < 1:
                return f"第 {i} 行「{name}」：{label}至少为 1（当前 {raw}）"
            if v > cap:
                return f"第 {i} 行「{name}」：{label}最多为 {cap}（当前 {v}）"
            if label == "腔号数":
                cav = v
            else:
                cps = v
        if has_data and (cav > 1 or cps > 1):
            return (f"第 {i} 行「{name}」：一行实测数据只对应一份报告，"
                    f"腔号数与份数只能为 1（当前腔号数 {cav}、份数 {cps}）")
        if cav * cps > MAX_PER_ROW:
            return (f"第 {i} 行「{name}」：腔号数 × 份数最多 {MAX_PER_ROW} 份"
                    f"（当前 {cav} × {cps} = {cav * cps}）")
    return None


def check_total(jobs: list) -> str | None:
    """整批份数上限。返回错误文案；未超限返回 None。"""
    if len(jobs) > MAX_JOBS:
        return (f"本次共需生成 {len(jobs)} 份报告，超过上限 {MAX_JOBS} 份。"
                f"请减少腔号数 / 份数 / 特性行数，或分批生成。")
    return None


# ---------------------------------------------------------------- 展开
def expand(payload: dict) -> list[Job]:
    """payload = {base: {part_no, part_desc, date, diamond}, cavity, items: [...]}"""
    items = payload.get("items") or []
    base = payload.get("base") or {}
    cav0, _e = _parse_int(payload.get("cavity") if payload.get("cavity") not in (None, "") else 1)
    if _e or not cav0 or cav0 < 1:
        raise ValueError(f"腔号数「{payload.get('cavity')}」无效，需填正整数")
    cavity = cav0
    part_nos = [x.strip() for x in re.split(r"[,，;；\s]+", str(base.get("part_no") or "")) if x.strip()] or [""]

    # 球头腔号（Linkrod 专用）：一根连杆两个球头，各自所在腔号。
    # 填了就按「每个球头一份报告」展开，腔号即文件名里的 -<腔号>-<序号>；
    # 两个球头同腔（AA）时用序号 1、2 区分。
    # 每个球头一组腔号：4 腔模具时两个球头各占两个腔（如 A=1,2 / B=3,4）
    ball_groups: list[list[int]] = []
    for key, label in (("ball_a", "球头 A"), ("ball_b", "球头 B")):
        raw = str(base.get(key) or "").strip()
        if not raw:
            continue
        cavs: list[int] = []
        for token in re.split(r"[,，;；\s]+", raw):
            if not token:
                continue
            v, err = _parse_int(token)
            if err or v is None or v < 1:
                # 球头数据写错必须报错，不能静默丢掉一个球头/腔号还照常出报告
                raise ValueError(f"{label}腔号「{token}」无效，需填正整数（如 1,2）")
            cavs.append(v)
        if cavs:
            ball_groups.append(cavs)

    jobs: list[Job] = []
    for it in items:
        pns = [str(it["part_no"]).strip()] if it.get("part_no") else part_nos
        cav_v, _e1 = _parse_int(it.get("cavity") if it.get("cavity") not in (None, "") else cavity)
        if _e1 or not cav_v or not 1 <= cav_v <= MAX_CAVITY:
            raise ValueError(f"腔号数「{it.get('cavity')}」无效，需在 1~{MAX_CAVITY} 之间")
        cav_n = cav_v
        cps_v, _e2 = _parse_int(it.get("copies") if it.get("copies") not in (None, "") else 1)
        if _e2 or not cps_v or not 1 <= cps_v <= MAX_COPIES:
            raise ValueError(f"份数「{it.get('copies')}」无效，需在 1~{MAX_COPIES} 之间")
        copies = cps_v
        diamond = str(it.get("diamond") or base.get("diamond") or "black").strip().lower()
        if diamond not in ("black", "white"):
            raise ValueError(f"菱形「{it.get('diamond') or base.get('diamond')}」无效，"
                             "只能填 black（黑菱形）或 white（白菱形）")
        # 零件描述 / 图号 / 版本 / 单位只认本行：不同零件各有各的，
        # 从 base（第一行）继承会把 Leadframe 的图号印到 Cover 的报告上
        common = dict(desc=it.get("part_desc") or "",
                      date=it.get("date") or base.get("date") or "",
                      diamond=diamond,
                      drawing=it.get("drawing") or "",
                      rev=it.get("rev") or "",
                      unit=it.get("unit") or "mm")

        if ball_groups:
            if len(pns) > 2:
                raise ValueError(f"球头模式最多对应两个零件号，当前 {len(pns)} 个，"
                                 "多出的零件号不能静默丢弃，请分批生成")
            if len(pns) == 2 and len(ball_groups) < 2:
                raise ValueError("球头模式填了两个零件号时，球头 A、球头 B 腔号都要填写，"
                                 "否则第二个零件号会被丢弃")
            if copies > 1:
                raise ValueError("球头模式每腔只生成一份报告，份数只能为 1"
                                 f"（当前 {copies}），多出的份数不能静默丢弃")
            # 球头与零件号一一对应：两个零件号时 A 对第一个、B 对第二个；
            # 只有一个零件号时两个球头都归它。每个腔号出一份报告。
            if len(pns) >= 2:
                pairs = [(pns[0], ball_groups[0])]
                if len(ball_groups) > 1:
                    pairs.append((pns[1], ball_groups[1]))
            else:
                pairs = [(pns[0], [c for g in ball_groups for c in g])]
            for pn_b, cavs in pairs:
                for cav in cavs:
                    jobs.append(Job(part_no=pn_b, item=it, cavity=cav, copy=1,
                                    cav_n=len(cavs), copies_n=len(cavs), ball=True, **common))
            continue

        for pn in pns:
            for cav in range(1, cav_n + 1):
                for cp in range(1, copies + 1):
                    jobs.append(Job(part_no=pn, item=it, cavity=cav, copy=cp, cav_n=cav_n,
                                    copies_n=copies, **common))
    return jobs


def _num(v):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _fnum(v: float) -> str:
    """数字转文本：去掉多余的 0 和小数点（331.40 → 331.4）"""
    s = f"{float(v):.6f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def spec_text(item: dict) -> str:
    """按客户示例的习惯生成规格描述，用于文件名：＜0.8 / ＞250N / 331.4±0.3。

    规则来自预置（spec_text_rule）；手填的特性没有规则时按上下限推断。
    注意用全角 ＜ ＞：Windows 文件名不允许半角 < >。
    """
    rule = str(item.get("spec_text_rule") or "").strip()
    unit = str(item.get("unit") or "").strip()
    usl, lsl, nom = _num(item.get("usl")), _num(item.get("lsl")), _num(item.get("nominal"))
    if rule == "sym_center" and usl is not None and lsl is not None:
        c = nom if nom is not None else (usl + lsl) / 2
        return f"{_fnum(c)}±{_fnum((usl - lsl) / 2)}"
    if rule == "greater_than" and lsl is not None:
        return f"＞ {_fnum(lsl)}{unit}"
    if rule == "less_than" and usl is not None:
        return f"＜ {_fnum(usl)}"
    if usl is not None and lsl is not None:
        c = nom if nom is not None else (usl + lsl) / 2
        return f"{_fnum(c)}±{_fnum((usl - lsl) / 2)}"
    if usl is not None:
        return f"＜ {_fnum(usl)}"
    if lsl is not None:
        return f"＞ {_fnum(lsl)}{unit}"
    return ""


def file_tag(job: Job) -> str:
    """文件名后缀：只写大于 1 的维度，值为 1 的维度省略。

    腔1 份1 → 无后缀        PPK-宽度 6.5±0.2.xlsx
    腔1 份2 → -1 / -2       PPK-宽度 6.5±0.2 -1.xlsx
    腔2 份1 → -1 / -2       PPK-宽度 6.5±0.2 -1.xlsx
    腔2 份2 → -1-1 … -2-2   PPK-宽度 6.5±0.2 -2-1.xlsx
    """
    try:
        cav, cp = int(job.cavity), int(job.copy)
        cav_n, cp_n = int(job.cav_n or 1), int(job.copies_n or 1)
    except (TypeError, ValueError):
        return f" -{job.cavity}-{job.copy}"
    # 看的是总数不是当前值：有 2 份时第 1 份也要写 -1，否则两份只差一个后缀
    parts = ([str(cav)] if cav_n > 1 else []) + ([str(cp)] if cp_n > 1 else [])
    return (" -" + "-".join(parts)) if parts else ""


def safe_part(part_no: str) -> str:
    out = re.sub(r'[\\/:*?"<>|\r\n]', "_", str(part_no or ""))[:40]
    return "" if out.strip(". ") == "" else out   # "." / ".." 不能当目录名穿越


def unique_path(path: Path) -> Path:
    """重名自动加 (2)(3)…"""
    if not path.exists():
        return path
    i = 2
    while True:
        cand = path.with_name(f"{path.stem}({i}){path.suffix}")
        if not cand.exists():
            return cand
        i += 1


# ---------------------------------------------------------------- 运行
def run(payload: dict, engine: CpkEngine, workdir: Path, *,
        progress=None, cancelled=None, only: tuple[int, int] | None = None) -> list[JobResult]:
    """在当前线程逐份生成报告。

    progress(done, total, current)：每完成一份回调一次（调用方负责切回主线程）。
    cancelled()：返回 True 时在当前这份做完后停止，未做的标记为已取消。
    only=(腔号, 份数)：只生成指定的那一份（「单行重跑」用），不重新展开整组特性，
    其余份数不受影响。
    生成的文件落在 workdir / <零件号>/ 下（文件名已含腔号 / 份数后缀并去重），由调用方归档。
    """
    # 先校验后展开：校验失败时不能已经展开（更不能已写出文件）
    err = validate(payload.get("items") or [])
    if err:
        raise ValueError(err)
    jobs = expand(payload)
    if only is not None:
        cav, cp = only
        picked = [j for j in jobs if j.cavity == cav and j.copy == cp]
        if not picked:
            raise ValueError("未找到需要重跑的那一份（腔号或份数与原报告不一致）")
        jobs = picked
    else:
        err = check_total(jobs)
        if err:
            raise ValueError(err)
    results: list[JobResult] = []
    total = len(jobs)
    for idx, job in enumerate(jobs):
        it = job.item
        res = JobResult(ok=False, char=it.get("char") or "", report=(it.get("report") or "CPK").upper(),
                        cavity=job.cavity, copy=job.copy, part_no=job.part_no,
                        item=dict(it, part_no=job.part_no))
        if cancelled and cancelled():
            res.error = "已取消"
            results.append(res)
            continue
        spec = Spec(
            char=it.get("char") or "", means=it.get("means") or "CMM",
            nominal=_f(it.get("nominal")), usl=_f(it.get("usl")), lsl=_f(it.get("lsl")),
            part_no=job.part_no, part_desc=job.desc, date=job.date,
            diamond=job.diamond, decimals=_dec_int(it.get("decimals")), unit=job.unit or "mm",
            drawing=job.drawing or "",
            rev=job.rev or "",
            cavity_no=str(it.get("cavity_no") or "").strip(),
            cavity_n=job.cavity)
        try:
            data = it.get("data") or None
            if data:
                n = len(data)
            else:
                n, _e = _parse_int(it.get("n") or 100)
                n = n or 100
            # 每份先在各自的临时子目录里生成：两行特性同名同类型时文件名相同，
            # 放在同一目录会互相覆盖。生成完再按去重后的名字落到 <零件号>/ 下。
            part_dir = Path(workdir) / (safe_part(job.part_no) or "part")
            f, r = engine.generate(spec, n, res.report, Path(workdir) / f"_{idx:03d}",
                                   tpl_name=it.get("tpl") or None, data=data)
            src = Path(f)
            part_dir.mkdir(parents=True, exist_ok=True)
            if job.ball:
                # 球头零件按客户示例命名：报表-规格描述 零件号[ - 腔号].xlsx
                desc = spec_text(it) or safe_part(it.get("char") or "") or "规格"
                base_name = f"{res.report}-{desc} {safe_part(job.part_no)}".strip()
                if job.cav_n > 1:
                    base_name += f" - {job.cavity}"
                final = unique_path(part_dir / f"{base_name}{src.suffix}")
            else:
                final = unique_path(part_dir / f"{src.stem}{file_tag(job)}{src.suffix}")
            shutil.move(str(src), str(final))
            shutil.rmtree(src.parent, ignore_errors=True)
            res.file = final
            res.name = final.name
            res.ok = True
            for k in ("cp", "cpk", "pp", "ppk", "n", "normal_ok", "acceptable", "attempt",
                      "warning", "decimals_note", "py_cpk", "est_out_of_tol", "out_count",
                      "template", "target", "dec_used", "dec_display", "dec_upgraded",
                      "dec_note", "manual_by_python"):
                if r.get(k) is not None:
                    setattr(res, k, r[k])
            res.source = r.get("source") or "auto"
        except Exception as e:          # 单份失败不影响其余
            res.error = _err_text(e)
        results.append(res)
        if progress:
            progress(idx + 1, total, job.label if idx + 1 < total else "")
    return results


_THOUSANDS_RE = re.compile(r"^-?\d{1,3}(?:,\d{3})+(?:\.\d+)?$")


def _f(v):
    if v in (None, ""):
        return None
    s = str(v).strip()
    # 只认标准千分位（逗号后恰好三位）。"1,5" 这种不猜，交给 float 失败返回 None，
    # 免得把欧洲写法的 1.5 误读成 15。
    if _THOUSANDS_RE.match(s):
        s = s.replace(",", "")
    try:
        value = float(s)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _dec_int(v):
    """小数位必须是整数：界面/Excel 里常是 2.0 这种浮点，
    直接传给 np.round 会报 TypeError: 'float' object cannot be interpreted as an integer。"""
    f = _f(v)
    if f is None:
        return None
    return max(0, min(MAX_DECIMALS, int(round(f))))   # 范围限定，防超大/负数


def _err_text(exc: BaseException) -> str:
    """单份失败的文案：自己抛出的中文说明直接用，其余走统一的中文翻译。

    不把英文异常原文或堆栈直接给用户。
    """
    msg = str(exc).strip()
    if msg and any("\u4e00" <= ch <= "\u9fff" for ch in msg):
        return msg
    from ..errtext import explain
    return explain(exc)
