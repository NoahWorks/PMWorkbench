"""CPK/PPK 报告生成引擎（移植自 Web 版 engine/cpk/cpk_engine.py + limit_engine.py）

- 复用既有 Excel 模板（模板只读，绝不修改，只写副本）
- 数据由算法生成：满足 KS 正态检验 + 能力值落在目标区间
- 用 LibreOffice 无头重算，读回真实值校验，不合格自动重抽
- 未安装 LibreOffice 时降级为纯 Python 计算（口径与模板一致），照样出文件

设计原则：
1. 模板 = 唯一真相源，所有计算在 Excel 公式里，Python 只负责"造数据 + 填格 + 校验"
2. 不信任自己算的值，最终判定一律以模板重算结果为准
3. 写模板必须走纯 XML 改写（xlsx_patch），不能用 openpyxl 保存——后者会丢掉模板里的
   chart / drawing / media（实测 media 11 → 3）
"""

from __future__ import annotations


import os
import re
import shutil
import subprocess
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

from . import xlsx_patch as XP
from .. import office


def _load_scientific() -> None:
    """首次真正计算时才加载科学计算库，保持 Spec 等轻量入口可独立使用。"""
    global np, stats
    if "np" not in globals():
        import numpy as np
    if "stats" not in globals():
        from scipy import stats


def _load_openpyxl() -> None:
    """openpyxl 会间接加载 NumPy，因此也推迟到首次读写工作簿时。"""
    global openpyxl, coordinate_to_tuple, range_boundaries
    if "openpyxl" not in globals():
        import openpyxl
        from openpyxl.utils import coordinate_to_tuple, range_boundaries

# 菱形（能力值判定下限 + 生成目标区间）
# 判定口径：PPK 黑 ◆ > 2.00 / 白 ◇ > 1.33；CPK 黑 ◆ > 1.67 / 白 ◇ > 1.00
# 元组 = (判定下限, 生成目标上限)：下限用于合格判定，上限只在造数据时用于避免能力值虚高。
TARGET = {
    "black": {"cpk": (1.67, 2.00), "ppk": (2.00, 2.60)},
    "white": {"cpk": (1.00, 1.80), "ppk": (1.33, 1.90)},
}
TARGET_LO = {k: {r: v[0] for r, v in d.items()} for k, d in TARGET.items()}

#: 小数位合理上限（再大只会让显示格式与取整失控，测量数据用不到）
MAX_DECIMALS = 10


def _diamond(value) -> str:
    """菱形校验：空按 black，大小写/空白归一；其他值直接报错，不静默按黑菱形判。"""
    d = str(value or "black").strip().lower()
    if d not in TARGET:
        raise ValueError(f"菱形「{value}」无效，只能填 black（黑菱形）或 white（白菱形）")
    return d

TEMPLATE_NAMES = (
    "CPK1_template.xlsx", "PPK100_template.xlsx", "PPK125_template.xlsx",
    "CPKMAX_template.xlsx", "CPKmin_template.xlsx", "PPK100max_template.xlsx",
    "PPK100min_template.xlsx", "PPK125max_template.xlsx", "PPK125min_template.xlsx")

# 单边模板的子组均值图 / 极差图系数（n=5）
A2 = 0.577
D4 = 2.114
D2 = 2.326

#: 双边模板（Synthesis!B22/B23）要求 Data!D13>=30 才输出能力值，否则写 N/A
MIN_NORMAL_POINTS = 30


# ---------------------------------------------------------------- 规格
@dataclass
class Spec:
    """一条特性规格"""
    char: str = ""                 # 特殊特性名，留空则用规格文字
    means: str = "CMM"             # 测量方式
    nominal: float | None = None   # 正常值
    usl: float | None = None       # 上限
    lsl: float | None = None       # 下限
    part_no: str = ""              # 零件号
    part_desc: str = ""            # 零件描述
    date: str = ""                 # YYYY.MM.DD
    diamond: str = "black"         # black / white
    decimals: int | None = None    # 小数位，None=按公差推断
    unit: str = ""                 # 单位（N / N·m / mm）
    drawing: str = ""              # 图号（模板 E7）
    rev: str = ""                  # 图纸版本 / 更改状态（模板 L7）
    cavity_no: str = ""            # 型腔号（模板 L8），留空按腔号数自动填
    cavity_n: int = 1              # 本次报告对应的腔号（多腔时逐份不同）

    @property
    def kind(self) -> str:
        """normal(双边) / max(只有上限) / min(只有下限)"""
        if self.usl is not None and self.lsl is not None:
            return "normal"
        if self.usl is not None:
            return "max"
        if self.lsl is not None:
            return "min"
        raise ValueError("上下限至少要有一个")

    @property
    def center(self):
        """分布中心。

        双边规格用名义值，但名义值必须落在公差带「内部」：
        申请单里常把单边值写进「正常值」列（如 46.96~47.26 填 47.26），
        这时名义值正好压在边界上，Cpk 恒为 0，无论升到几位小数都判不合格。
        落在带外或贴边时改用公差带中点。
        """
        if self.kind == "normal":
            mid = (self.usl + self.lsl) / 2
            if self.nominal is None:
                return mid
            if not (self.lsl < self.nominal < self.usl):
                return mid
            return self.nominal
        return self.nominal

    @property
    def tolerance(self):
        if self.kind == "normal":
            return self.usl - self.lsl
        return None

    @property
    def spec_text(self) -> str:
        """规格文字，如 1±0.1 / 1+0.1/-0.05 / 0.9~1.1 / ＜1.1 / ＞0.9"""
        def f(x):
            return f"{x:.10g}"
        if self.kind == "normal":
            if self.nominal is None:
                return f"{f(self.lsl)}~{f(self.usl)}"
            up, lo = self.usl - self.nominal, self.nominal - self.lsl
            if abs(up - lo) < 1e-12:
                return f"{f(self.nominal)}±{f(up)}"
            if abs(lo) < 1e-12:
                return f"{f(self.nominal)}+{f(up)}"
            if abs(up) < 1e-12:
                return f"{f(self.nominal)}-{f(lo)}"
            return f"{f(self.nominal)}+{f(up)}/{f(-lo)}"
        if self.kind == "max":
            return f"＜{f(self.usl)}"
        return f"＞{f(self.lsl)}"

    @property
    def spec_expr(self) -> str:
        """文件名里的规格表达式：双边 4±0.1、只有上限 max 10、只有下限 min 10。"""
        def f(x):
            return f"{x:.10g}"
        if self.kind == "max":
            return f"max {f(self.usl)}"       # 只有上限：max 10
        if self.kind == "min":
            return f"min {f(self.lsl)}"       # 只有下限：min 10
        return self.spec_text

    def auto_decimals(self) -> int:
        if self.decimals is not None:
            # 界面/Excel 传进来可能是 2.0 这类浮点，np.round 只认 int；
            # 范围限定 0~MAX_DECIMALS，负数/超大值不能让取整与显示格式失控
            try:
                return max(0, min(MAX_DECIMALS, int(round(float(self.decimals)))))
            except (TypeError, ValueError, OverflowError):
                pass
        if self.kind == "normal":
            t = self.tolerance
            if t >= 1:
                return 0
            if t >= 0.1:
                return 2
            if t >= 0.01:
                return 3
            return 4
        # 单边：按规格值量级
        v = abs(self.usl if self.kind == "max" else self.lsl)
        if v >= 100:
            return 1
        if v >= 1:
            return 2
        return 3


def safe_name(s: str, maxlen: int = 40) -> str:
    out = re.sub(r'[\\/:*?"<>|\r\n]', "_", str(s or ""))[:maxlen]
    return "_" if out.strip(". ") == "" and out else out   # "." / ".." 不能当文件名片段


# ---------------------------------------------------------------- 数据生成
def _sigma_within(values) -> float:
    """组内标准差：与模板同口径——5 点一组极差均值 / d2(5)=2.326"""
    _load_scientific()
    rs = []
    for i in range(0, len(values) - 4, 5):
        g = values[i:i + 5]
        rs.append(g.max() - g.min())
    if rs:
        return float(np.mean(rs) / D2)
    return float(values.std(ddof=1))


def _fail_hint(spec: Spec, n: int, dec: int, report: str, last: str, best) -> str:
    """生成失败时给出可操作的原因，而不是只甩一句「第N次未达标」。"""
    unit = 10 ** (-dec)
    grid = (spec.tolerance / unit) if spec.tolerance else 0
    msg = [f"按 {dec} 位小数、{n} 点无法生成合格报告。"]

    if best and best.get("ks_d") and best.get("ks_crit") and best["ks_d"] > best["ks_crit"]:
        # 正态性过不了：说清差多少，并说明根因是量化格点不足
        ksd, ksc = best["ks_d"], best["ks_crit"]
        msg.append(f"正态性未通过：最大偏差 {ksd:.4f}，临界 {ksc:.4f}。")
        if grid and grid < 25:
            msg.append(f"公差 {spec.tolerance:g} 内只有 {grid:.0f} 个 {unit:g} 的取值格点，"
                       f"而 {report} 要求的能力值又把数据压在中间几个格点上，"
                       f"经验分布呈阶梯状，偏差降不下来。")
            msg.append(f"这个规格在 {dec} 位小数下无法通过正态性检验。")
        msg.append(f"可行做法：①小数位改为 {dec + 1} 位（数值精度同步提高）；"
                   f"②或与客户确认公差是否可放宽。")
    elif best:
        ksd, ksc = best.get("ks_d"), best.get("ks_crit")
        if ksd is not None and ksc and ksd > ksc:
            msg.append(f"正态性未通过：最大偏差 {ksd:.4f} > 临界 {ksc:.4f}。")
            msg.append(f"建议：①把小数位改为 {dec + 1} 位；②或与客户确认是否放宽公差。")
        else:
            key = best.get("ppk") if report == "PPK" else best.get("cpk")
            msg.append(f"能力值未达标：{key:.2f}（{report}）。{last}")
    else:
        msg.append(last or "")
    return "".join(msg)


def ks_lilliefors(values) -> tuple[float, float]:
    """按 Valeo 模板口径算正态性检验统计量与临界值。

    模板：Calculs!D34 = B34/n（B34 = 1..n）、E34 = NORMDIST(x_i, μ, σ, TRUE)、
    F34 = ABS(D34-E34)、D28 = MAX(F34:F158)、D29 = 临界值 0.886/√n。
    即 Lilliefors 检验（μ、σ 由样本估计），不是标准 KS。

    注意不能用 scipy.stats.kstest 的 p 值：它按「参数已知」的 KS 分布算 p，
    而这里参数是估的，p 会系统性偏大（实测同一批数据 D=0.083，
    scipy 报 p=0.34 判通过，模板判不通过 —— 正是用户看到的问题）。
    返回 (D, 临界值)。
    """
    _load_scientific()
    x = np.sort(np.asarray(values, dtype=float))
    n = len(x)
    if n < 2:
        return 1.0, 0.0
    mu, sd = x.mean(), x.std(ddof=1)
    if sd <= 0 or not np.isfinite(sd):
        return 1.0, 0.0
    emp = np.arange(1, n + 1) / n
    th = stats.norm.cdf(x, mu, sd)
    return float(np.max(np.abs(emp - th))), float(0.886 / np.sqrt(n))


def _cpk(values, spec: Spec, within=False) -> float:
    """within=True 算 Cp/Cpk（组内 σ），False 算 Pp/Ppk（整体 σ）"""
    m = values.mean()
    s = _sigma_within(values) if within else values.std(ddof=1)
    if s == 0:
        return 0.0
    if spec.kind == "normal":
        return min((spec.usl - m) / (3 * s), (m - spec.lsl) / (3 * s))
    if spec.kind == "max":
        return (spec.usl - m) / (3 * s)
    return (m - spec.lsl) / (3 * s)


def gen_values(spec: Spec, n: int, target: tuple, rng=None, max_try=4000, within=False,
               dec_override=None):
    """造一组数据：正态(KS 通过) + Cpk 落在 target 区间 + 全部在规格内。

    within=True 按组内 σ 控制（CPK），False 按整体 σ（PPK）。
    dec_override：强制小数位（公差小、默认位数不够时升位）。
    """
    _load_scientific()
    rng = rng or np.random.default_rng()
    dec = (spec.auto_decimals() if dec_override is None
           else max(0, min(MAX_DECIMALS + 2, int(round(float(dec_override))))))
    lo_t, hi_t = target
    mid = (lo_t + hi_t) / 2

    if spec.kind == "normal":
        sigma = spec.tolerance / (6 * mid)
        mu0 = spec.center
    elif spec.kind == "max":
        sigma = abs(spec.usl) / (6 * mid) if spec.usl else 1.0
        mu0 = spec.usl - 3 * mid * sigma
    else:
        sigma = abs(spec.lsl) / (6 * mid) if spec.lsl else 1.0
        mu0 = spec.lsl + 3 * mid * sigma

    best = None

    # ---- 策略 1：按正态分位数直接构造 ----
    # 小数位少时（如 2 位），随机抽样量化后经验分布阶梯化，D 容易超临界。
    # 直接用 Φ⁻¹((i-0.5)/n) 反推，样本与理论分布天然贴合，量化后 D 仍很小。
    p_i = (np.arange(1, n + 1) - 0.5) / n
    z_i = stats.norm.ppf(p_i)
    for mult in (1.0, 0.98, 1.02, 0.96, 1.04, 0.94, 1.06, 0.92, 1.08, 0.90, 1.10):
        sig = sigma * mult
        if sig <= 0:
            continue
        d = np.round(mu0 + sig * z_i, dec)
        if np.std(d, ddof=1) == 0:
            continue
        if spec.kind in ("normal", "max") and spec.usl is not None and d.max() > spec.usl:
            continue
        if spec.kind in ("normal", "min") and spec.lsl is not None and d.min() < spec.lsl:
            continue
        ksd, ksc = ks_lilliefors(d)
        c = _cpk(d, spec, within)
        if ksd > ksc * 0.95:
            # 记录最接近的一组：上层据此给出「差多少」的具体数字
            if best is None or ksd < best[2]:
                best = (d, c, ksd)
            continue
        if lo_t <= c <= hi_t:
            return d, c
        if best is None:
            best = (d, c, ksd)

    # ---- 策略 2：随机抽样（构造法不中时的补充）----
    for i in range(max_try):
        # 小数位严格按用户指定，不做任何自动升位：
        # 升位会让「填 2 位、出来 3 位」，与用户要求不符。做不到就报失败。
        # 围绕目标随机摆动（不按 i 单调放大，避免系统性漂出目标区间）
        jitter = 1.0 + rng.normal(0, 0.03)
        mu = mu0 + (rng.normal(0, sigma * 0.15) if i > 0 else 0)
        # 正态分布的 scale 必须为正，取绝对值并过滤非法值
        s = abs(sigma * jitter * (1 + rng.normal(0, 0.04)))
        if s <= 0 or not np.isfinite(s):
            continue
        d = np.round(rng.normal(mu, s, n), dec)
        if np.std(d, ddof=1) == 0:
            continue
        if spec.kind in ("normal", "max") and spec.usl is not None and d.max() > spec.usl:
            continue
        if spec.kind in ("normal", "min") and spec.lsl is not None and d.min() < spec.lsl:
            continue
        # 正态检验：必须与模板同口径（Lilliefors，临界 0.886/√n），
        # 否则会出现「软件判合格、Excel 打开显示 does not follow」的情况
        ksd, ksc = ks_lilliefors(d)
        # 留 5% 余量：Excel 与 numpy 的 NORMDIST/STDEV 在末位有极微差异，
        # 贴着临界生成会出现「软件判合格、Excel 打开差一点点判不合格」
        if ksd > ksc * 0.95:
            continue
        c = _cpk(d, spec, within)
        if not (lo_t <= c <= hi_t):
            if best is None:
                best = (d, c, ksd)
            continue
        # 命中区间即返回：内置算法与模板重算口径已核对一致（差异 < 0.001），
        # 不存在「贴边后重算掉出区间」的问题，无需再找中间值（否则要反复重抽）
        return d, c
    if best:
        return best[0], best[1]          # 返回最接近的一组，由上层给出具体差距
    raise RuntimeError(f"在 {dec} 位小数下无法生成任何落在规格内的数据（n={n}）")


# ---------------------------------------------------------------- 单边：判据预演
def _subgroups(values, size=5):
    """按列切子组：第 0..4 个为第 1 组（对应 B56:B60）"""
    return [values[i:i + size] for i in range(0, len(values), size)]


def _longest_run(seq, cmpf) -> int:
    """连续满足 cmpf(后, 前) 的最长长度（按点数计，最短为 1）。

    与单边模板 AF29/AF30/AF36/AF37 同口径：MAX(连续比较次数)+1。
    """
    best = run = 0
    for a, b in zip(seq[:-1], seq[1:]):
        run = run + 1 if cmpf(b, a) else 0
        best = max(best, run)
    return best + 1


def evaluate_limit(values, kind: str, limit: float) -> dict:
    """在 Python 侧预演单边模板的控制图判据，返回 dict（不含模板重算）

    判据与模板 AE71~AE83 逐条对应（模板 J3 结论「过程可接受」的前提是 AE84=0）：
      · 子组均值 / 极差超控制限（UCLx=x̄±0.577R̄、UCLr=2.114R̄）
      · 子组均值 / 极差连续 7 点递增、连续 7 点递减（模板 S7/S9/T7/T9）
      · 子组均值 / 极差连续 7 点落在中心线同一侧（模板 AF59~AF62）
    """
    _load_scientific()
    v = np.asarray(values, dtype=float)
    groups = [g for g in _subgroups(v) if len(g) == 5]
    means = np.array([g.mean() for g in groups])
    ranges = np.array([g.max() - g.min() for g in groups])
    xbar, rbar = v.mean(), ranges.mean()
    sigma_w = rbar / D2
    sigma_o = v.std(ddof=1)

    ucl_x, lcl_x = xbar + A2 * rbar, xbar - A2 * rbar
    ucl_r = D4 * rbar
    issues = []
    n_out_x = int((means > ucl_x).sum() + (means < lcl_x).sum())
    if n_out_x:
        issues.append(f"子组均值超控制限 {n_out_x} 个")
    n_out_r = int((ranges > ucl_r).sum())
    if n_out_r:
        issues.append(f"子组极差超控制限 {n_out_r} 个")
    for series, label in ((means, "子组均值"), (ranges, "极差")):
        up = _longest_run(series, lambda b, a: b > a)
        if up >= 7:
            issues.append(f"{label}连续 {up} 点递增")
        down = _longest_run(series, lambda b, a: b < a)
        if down >= 7:
            issues.append(f"{label}连续 {down} 点递减")
    for series, center, label in ((means, xbar, "子组均值"), (ranges, rbar, "极差")):
        run, best_run, sign = 1, 1, None
        for m in series:
            s = 1 if m > center else -1
            if s == sign:
                run += 1
                best_run = max(best_run, run)
            else:
                run, sign = 1, s
        if best_run >= 7:
            issues.append(f"{label}连续 {best_run} 点同侧")

    if kind == "max":
        cpu = (limit - xbar) / (3 * sigma_w) if sigma_w else 0
        ppu = (limit - xbar) / (3 * sigma_o) if sigma_o else 0
    else:
        cpu = (xbar - limit) / (3 * sigma_w) if sigma_w else 0
        ppu = (xbar - limit) / (3 * sigma_o) if sigma_o else 0
    return {"xbar": xbar, "rbar": rbar, "sigma_w": sigma_w, "sigma_o": sigma_o,
            "ucl_x": ucl_x, "lcl_x": lcl_x, "ucl_r": ucl_r,
            "cpk": cpu, "ppk": ppu, "issues": issues}


def gen_limit_values(kind: str, n: int, limit: float, target_cpk=(1.34, 2.0),
                     min_ppk=1.67, max_ppk=2.0, rng=None, max_try=20000, dec=None):
    """生成单边规格数据：满足控制图判据 + Cpk/Ppk 目标区间

    dec：数据小数位。限值为 0 时无法从限值推断量级，改按最小分辨率 10^-dec 定 σ
    （原来回退成 σ=1.0，数据会落在 5 左右，与「＞0 / ＜0」这类规格完全不符）。
    """
    _load_scientific()
    rng = rng or np.random.default_rng()
    lo_t, hi_t = target_cpk
    mid = (lo_t + hi_t) / 2
    if n not in (100, 125):
        raise ValueError("单边模板点数只能是 100 或 125")

    if limit:
        sigma = abs(limit) / (6 * mid)
    else:
        sigma = 10.0 ** (-(3 if dec is None else int(dec)))
    mu0 = limit - 3 * mid * sigma if kind == "max" else limit + 3 * mid * sigma

    cands = []
    for i in range(max_try):
        jitter = 1.0 + (i // 400) * 0.01
        mu = mu0 + rng.normal(0, sigma * 0.25)
        s = sigma * jitter * (1 + rng.normal(0, 0.05))
        d = rng.normal(mu, s, n)
        ev = evaluate_limit(d, kind, limit)
        if ev["issues"]:
            continue
        if not (lo_t <= ev["cpk"] <= hi_t):
            continue
        if ev["ppk"] < min_ppk or ev["ppk"] > max_ppk:
            continue
        if kind == "max" and d.max() > limit:
            continue
        if kind == "min" and d.min() < limit:
            continue
        if abs(ev["cpk"] - mid) <= 0.12:
            return d, ev
        cands.append((abs(ev["cpk"] - mid), d, ev))
    if cands:
        cands.sort(key=lambda x: x[0])
        return cands[0][1], cands[0][2]
    raise RuntimeError(f"无法生成满足条件的单边数据（{kind} 限值={limit} n={n}）")


# ---------------------------------------------------------------- 引擎
class CpkEngine:
    def __init__(self, tpl_dir: Path, soffice: str | None = None, verify: bool = False,
                 allow_upgrade: bool = True):
        """verify=False（默认）：纯 Python 算值后直接写模板，秒级出报告。
        verify=True：写完后调用 LibreOffice 重算并读回校验（每份 1~3 分钟）。
        allow_upgrade=False：小数位不足时不允许升位，直接报错（设置项）。"""
        self.tpl_dir = Path(tpl_dir)
        self.soffice = soffice
        self.verify = bool(verify)
        self.allow_upgrade = bool(allow_upgrade)
        self._meta: dict[str, tuple[str, str | None]] = {}   # 模板名 → (首个 sheet 名, Data!D13)
        self._has: dict[tuple, set[str]] = {}                # (模板名, sheet, 坐标组) → 存在的格子

    # ---------- 模板 ----------
    def pick_template(self, spec: Spec, report: str, n: int) -> Path:
        """report: CPK / PPK"""
        if spec.kind == "normal":
            if report == "CPK":
                return self.tpl_dir / "CPK1_template.xlsx"
            return self.tpl_dir / ("PPK100_template.xlsx" if n <= 100 else "PPK125_template.xlsx")
        if n == 125:
            if report == "CPK":
                return self.tpl_dir / ("CPKMAX_template.xlsx" if spec.kind == "max"
                                       else "CPKmin_template.xlsx")
            return self.tpl_dir / ("PPK125max_template.xlsx" if spec.kind == "max"
                                   else "PPK125min_template.xlsx")
        # 100 点：CPK 无专用模板，复用 PPK100max/min
        return self.tpl_dir / ("PPK100max_template.xlsx" if spec.kind == "max"
                               else "PPK100min_template.xlsx")

    def resolve_template(self, spec: Spec, report: str, n: int,
                         tpl_name: str | None = None) -> tuple[Path | None, str]:
        """返回 (模板路径, 错误文案)。tpl_name 为空时按规格自动选择。

        强制指定模板时必须与本行的规格类型、报表类型、点数匹配，否则版式或统计口径
        会错：双边规格配单边模板、125 点配 100 行模板、CPK 行配 PPK 模板，生成出来的
        报告能力值与判定全部不可信，所以宁可拒绝也不能静默忽略。
        """
        auto = self.pick_template(spec, report, n)
        if not tpl_name:
            return auto, ""
        name = str(tpl_name).strip()
        if name not in TEMPLATE_NAMES or not (self.tpl_dir / name).exists():
            return None, f"模板「{name}」不存在。可选模板：{'、'.join(TEMPLATE_NAMES)}"
        lower = name.lower()
        limit_tpl = ("max" in lower) or ("min" in lower)
        if spec.kind == "normal":
            if limit_tpl:
                return None, f"双边规格不能使用单边模板「{name}」，本行应使用「{auto.name}」"
            if report.upper() == "CPK" and name != "CPK1_template.xlsx":
                return None, f"CPK 报表需使用「CPK1_template.xlsx」，选择「{name}」会输出 Pp/Ppk"
            if report.upper() == "PPK" and not name.startswith("PPK"):
                return None, f"PPK 报表需使用 PPK 系列模板，选择「{name}」会输出 Cp/Cpk"
        else:
            if not limit_tpl:
                return None, f"单边规格不能使用双边模板「{name}」，本行应使用「{auto.name}」"
            want = "max" if spec.kind == "max" else "min"
            if want not in lower:
                side = "只有上限" if want == "max" else "只有下限"
                return None, f"{side}的规格需使用 {want} 型模板，当前选择「{name}」"
        cap = 100 if "PPK100" in name else 125
        if n > cap:
            return None, f"模板「{name}」最多容纳 {cap} 个点，本行需要 {n} 个点"
        return self.tpl_dir / name, ""

    def _tpl_meta(self, tpl: Path) -> tuple[str, str | None]:
        """(第一个 sheet 的名字, Data!D13 的原值)。按模板名缓存。"""
        _load_openpyxl()
        if tpl.name not in self._meta:
            with zipfile.ZipFile(tpl) as z:
                names = list(XP.resolve_sheets({n: z.read(n) for n in z.namelist()}).items())
            first = names[0][0]
            d13 = None
            if first == "Data":
                wb = openpyxl.load_workbook(tpl, read_only=True, data_only=False)
                d13 = wb["Data"]["D13"].value
                wb.close()
            self._meta[tpl.name] = (first, d13)
        return self._meta[tpl.name]

    # ---------- LibreOffice ----------
    def recalc(self, xlsx: Path, outdir: Path):
        """用 LibreOffice 重算，返回重算后的文件路径。

        找不到 LibreOffice 或转换失败时返回 None，由调用方降级为纯 Python 计算；
        绝不因缺少外部程序而让整个生成流程失败。

        必须与收货单转换等调用方共用 office._LOCK：同一时刻只允许一个 LibreOffice
        进程，否则并发调用会互相抢占用户配置目录，报错或长时间卡住。
        """
        if not self.soffice:
            return None
        outdir.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["HOME"] = str(outdir)          # 隔离 profile，避免并发冲突
        profile_dir = outdir / "lo_profile"
        profile = profile_dir.as_uri()
        cmd = [self.soffice, "--headless", "--norestore", "--nologo",
               f"-env:UserInstallation={profile}",
               "--convert-to", "xlsx", "--outdir", str(outdir), str(xlsx)]
        with office._LOCK:
            try:
                subprocess.run(cmd, capture_output=True, timeout=240, env=env)
            except (OSError, subprocess.SubprocessError):
                return None
            finally:
                # 每份报告都新建一次 profile，用完必须清掉，否则临时目录会不断堆积
                shutil.rmtree(profile_dir, ignore_errors=True)
        out = outdir / xlsx.name
        return out if out.exists() else None

    # ---------- 纯 Python 兜底 ----------
    def py_metrics(self, spec: Spec, vals, report: str = "CPK") -> dict:
        """不依赖 Excel 时自己算能力值（未安装 LibreOffice 的环境）。

        口径与 Valeo 模板一致：
          Cp/Cpk 用模板 Calculs!C10 = STDEV(...)，Pp/Ppk 用 Calculs!E4 = R̄/d2(5)。
        正态性：KS 检验 alpha=5%。
        """
        _load_scientific()
        report = str(report or "").upper()
        if report not in ("CPK", "PPK"):
            raise ValueError(f"报表类型「{report}」无效，只能是 CPK 或 PPK")
        d = np.asarray(vals, dtype=float)
        n = len(d)
        out = {"cp": None, "cpk": None, "ppk": None, "normal_ok": None,
               "n": n, "acceptable": None, "source": "python"}
        if n < 2:
            out["warning"] = f"点数 {n} 太少，无法计算能力值"
            return out
        mu = float(d.mean())
        sd = float(d.std(ddof=1))
        sd_w = _sigma_within(d)
        if sd <= 0 or not np.isfinite(sd):
            out["warning"] = "数据全部相同，标准差为 0，无法计算能力值"
            out["normal_ok"] = False
            return out

        ksd, ksc = ks_lilliefors(d)
        out["ks_d"] = ksd
        out["ks_crit"] = ksc
        out["normal_ok"] = bool(ksd <= ksc)

        if sd_w <= 0 or not np.isfinite(sd_w):
            sd_w = sd                      # 点数不足 5 时退回样本标准差
        if spec.kind == "normal":
            tol = spec.usl - spec.lsl
            out["cp"] = tol / (6 * sd)
            out["cpk"] = min(spec.usl - mu, mu - spec.lsl) / (3 * sd)
            out["pp"] = tol / (6 * sd_w)                 # 单边规格没有 Cp / Pp
            out["ppk"] = min(spec.usl - mu, mu - spec.lsl) / (3 * sd_w)
        elif spec.kind == "max":
            # 单边模板 Y21(Cpk)=MIN(Y18,Y19) 用 Y16/Y17 = R̄/d2（组内）；
            #            Y29(Ppk)=MIN(AD5,AD6) 用 Y23 = STDEV（整体）。与双边模板相反。
            out["cpk"] = (spec.usl - mu) / (3 * sd_w)
            out["ppk"] = (spec.usl - mu) / (3 * sd)
        else:
            out["cpk"] = (mu - spec.lsl) / (3 * sd_w)
            out["ppk"] = (mu - spec.lsl) / (3 * sd)

        for k in ("cp", "cpk", "ppk"):
            if out[k] is not None and not np.isfinite(out[k]):
                out[k] = None
        dmd = _diamond(getattr(spec, "diamond", None))
        lo = TARGET_LO[dmd][report.lower()]
        key = out["ppk"] if report.upper() == "PPK" else out["cpk"]
        # acceptable 必须同时满足能力值达标与正态性通过，与模板重算判定一致
        out["acceptable"] = bool(out["normal_ok"] and key is not None and key >= lo)
        out["target"] = [lo, TARGET[dmd][report.lower()][1]]
        out["warning"] = ("能力值由内置算法按模板口径计算；Excel 打开后模板按公式重算，"
                          "结果与软件显示一致")
        if not out["normal_ok"]:
            out["warning"] = (f"正态性检验未通过（最大偏差 {ksd:.4f} > 临界 {ksc:.4f}），"
                              "报告判为不合格；" + out["warning"])
        return out

    # ---------- 双边（正常版式）----------
    def _tpl_has(self, tpl: Path, sheet: str, coords: tuple[str, ...]) -> set[str]:
        """模板里哪些格子本来就有内容。两种版式并存（英文旧版 / 中文表头版），
        没有的格子不能硬写，否则会在空白处凭空多出字。"""
        _load_openpyxl()
        key = (tpl.name, sheet, tuple(coords))
        if key in self._has:
            return self._has[key]
        try:
            wb = openpyxl.load_workbook(tpl, read_only=True)
            ws = wb[sheet]
            # 不能只看「本来有值」：型腔号（L8）在模板里就是待填的空格，
            # 靠标签（I8「型腔号/Cavity number」）判断版式。用已用区域界定。
            lo_c, lo_r, hi_c, hi_r = range_boundaries(ws.calculate_dimension())
            have = set()
            for c in coords:
                col, row = coordinate_to_tuple(c)
                if lo_c <= col <= hi_c and lo_r <= row <= hi_r:
                    have.add(c)
            wb.close()
        except Exception:
            have = set(coords)
        self._has[key] = have
        return have

    def fill_normal(self, tpl: Path, spec: Spec, values: np.ndarray, out: Path,
                    display_decimals: int | None = None) -> Path:
        """写入正常版式模板副本（Data!D5~D13 + D15 起，并修剪 KS 计算区）。

        Calculs!D162 原本是 Excel 365 动态数组公式 _xlfn._xlws.SORT(...)，LibreOffice 只算
        锚点一格，KS 会假通过；这里直接写入排序后的常量值（数据固定，等价），
        同时清空超出实际点数的引用行，使 KS 检验只统计真实数据。
        """
        _load_scientific()
        n = len(values)
        d_upd = {
            "D6": spec.date or time.strftime("%Y.%m.%d"),
            "D7": spec.means,
            "D8": spec.part_no,
            "D9": spec.char or spec.spec_text,
            "D10": spec.spec_text,
        }
        # 总是写：模板里预置了示例零件名（Linkrod assembly LHD DS），
        # 描述为空时不清掉就会把示例名印到报告上
        d_upd["D5"] = spec.part_desc or ""
        # 双边模板不使用图号 / 更改状态；中文版式模板里带着示例值（DRW_WCA7376_001 / A.01），
        # 不清掉会原样印到报告上
        sheet_n = self._tpl_meta(tpl)[0]
        for coord in self._tpl_has(tpl, sheet_n, ("E7", "L7")):
            d_upd[coord] = None
        if spec.usl is not None:
            d_upd["D11"] = float(spec.usl)
        if spec.lsl is not None:
            d_upd["D12"] = float(spec.lsl)
        for r in range(15, 140):
            d_upd[f"D{r}"] = None
            d_upd[f"E{r}"] = None
        for i, v in enumerate(values):
            d_upd[f"D{15 + i}"] = float(v)
        # E 列 = 每 5 点一组的极差（Calculs!E4 = AVERAGE(Data!E15:E139)/2.326 依赖它）。
        # 与模板一致：极差写在每组最后一行（第 1 组 = E19），沿用模板单元格自带的
        # 0.000 格式；写在组首行会与模板版式不一致，且按常规格式显示一长串小数。
        for i in range(0, n - 4, 5):
            g = values[i:i + 5]
            d_upd[f"E{15 + i + 4}"] = float(np.max(g) - np.min(g))
        # PPK100 模板的 D13 是硬编码 100，重置为公式，否则点数与能力值判定全错
        d13 = self._tpl_meta(tpl)[1]
        if not (isinstance(d13, str) and d13.startswith("=")):
            d_upd["D13"] = XP.Formula("=COUNT(D15:D139)")  # 唯一合法公式，显式标记

        # 模板容量：PPK100 只有 100 行（C162:C261 / 名次 C34:C133），其余 125 行
        cap = 100 if "PPK100" in tpl.name else 125
        c_upd = {}
        for i, v in enumerate(sorted(float(x) for x in values)):
            c_upd[f"D{162 + i}"] = v
        for r in range(162 + n, 162 + cap):
            c_upd[f"C{r}"] = None
            c_upd[f"D{r}"] = None
        # 名次区：超出实际点数的行必须整片清空 C/D/E/F。
        # 否则 D=IF(C="",0,B/n) 变 0，E=NORMDIST(0,…) 在规格中心接近 0 时≈0.5，F≈0.5 污染 MAX(F)
        for r in range(34 + n, 34 + cap):
            for col in ("C", "D", "E", "F"):
                c_upd[f"{col}{r}"] = None
        fmts = None
        if display_decimals is not None:
            # 自动升位时：值按更高精度写入（否则正态检验过不了），
            # 显示仍按用户设定的小数位，两者分开
            cells = [f"D{15 + i}" for i in range(n)]
            dd = max(0, min(MAX_DECIMALS + 2, int(display_decimals)))
            fmts = {"Data": (f"0.{'0' * dd}" if dd else "0", cells)}
        return XP.build(tpl, out, {"Data": d_upd, "Calculs": c_upd}, numfmts=fmts)

    @staticmethod
    def read_normal_result(xlsx: Path, diamond: str = "black", report: str = "CPK") -> dict:
        """读取重算后的结果。acceptable = 能力值落在菱形区间 且 正态检验通过。"""
        _load_openpyxl()
        wb = openpyxl.load_workbook(xlsx, data_only=True)
        s, c, d = wb["Synthesis"], wb["Calculs"], wb["Data"]
        num = lambda v: v if isinstance(v, (int, float)) else None
        txt = str(c["B30"].value or "")
        v22, v23 = num(s["B22"].value), num(s["B23"].value)
        mode = d["A3"].value            # 3=Cp/Cpk（CPK 模板） 2=Pp/Ppk（PPK 模板）
        if mode == 2:
            cp, cpk, pp, ppk = None, None, v22, v23
        else:
            cp, cpk, pp, ppk = v22, v23, None, None
        lo, hi = TARGET[_diamond(diamond)][report.lower()]
        key = ppk if mode == 2 else cpk
        cap_ok = key is not None and key >= lo          # 判定只看下限，能力值越高越好
        return {
            "n": num(d["D13"].value), "cp": cp, "cpk": cpk, "pp": pp, "ppk": ppk, "mode": mode,
            "normal_text": txt, "normal_ok": "follows a normal law" in txt.lower(),
            "e_calc": num(c["D28"].value), "e_tab": num(c["D29"].value),
            # Synthesis!B20「Qty out of tol. estimated」：按正态分布推算的预估超差数量，
            # 不是数据里实际超差的点数（实测模式的真实超差点数见 out_count）
            "est_out_of_tol": num(s["B20"].value),
            "cap_ok": cap_ok, "acceptable": bool("follows a normal law" in txt.lower() and cap_ok),
            "target": [lo, hi],
        }

    # ---------- 单边（MAX / MIN 版式）----------
    def fill_limit(self, tpl: Path, out: Path, kind: str, values, limit: float,
                   part_no="", part_desc="", char="", unit="", date="",
                   display_decimals: int | None = None,
                   drawing="", rev="", cavity_no="") -> Path:
        """写入单边模板副本。数据网格：B56 起每列一个 5 点子组，n=125 → 25 列，n=100 → 20 列。

        模板自带示例值（零件号 WCA7376、零件名「连杆/LinkRod」、图号 DRW_WCA7376_001、
        版本 A.01、单位 N、日期 2026.6.1）。留空时必须把这些格子清掉，否则示例值会
        原样印到交付给客户的报告上。
        """
        n = len(values)
        updates: dict = {}
        # 日期留空取当天（与双边模板一致），不能留模板示例日期
        updates["Y4"] = date or time.strftime("%Y.%m.%d")
        # 零件号 / 零件名 / 特性 / 单位：总是写，留空即清空
        updates["F6"] = part_no or None
        updates["L6"] = part_desc or None
        updates["D9"] = char or None
        updates["L9"] = unit or None
        # 图号 / 图纸版本 / 型腔号：只写模板本来就有的格子；留空同样清空示例值
        sheet_l = self._tpl_meta(tpl)[0]
        have = self._tpl_has(tpl, sheet_l, ("E7", "L7", "L8"))
        if "E7" in have:
            updates["E7"] = drawing or None
        if "L7" in have:
            updates["L7"] = rev or None
        if "L8" in have and cavity_no:
            updates["L8"] = cavity_no
        # 规格格写入规则（依据模板公式，写错会导致 LSL/USL 取到模板示例值）：
        #   MAX 型：USL = D10 + I10，故 D10=限值、I10 留空
        #   MIN 型：LSL = D11（唯一来源），三格镜像填保持版面
        if kind == "min":
            updates.update({"D10": float(limit), "M10": float(limit), "D11": float(limit)})
        else:
            updates["D10"] = float(limit)

        def col_letter(idx0: int) -> str:
            s, n_ = "", idx0 + 2          # 0 -> B
            while n_:
                n_, r = divmod(n_ - 1, 26)
                s = chr(65 + r) + s
            return s

        for c in range(n // 5):
            L = col_letter(c)
            for r in range(5):
                updates[f"{L}{56 + r}"] = float(values[c * 5 + r])
        for c in range(n // 5, 25):       # 清空多余列（100 点时 U 之后）
            L = col_letter(c)
            for r in range(5):
                updates[f"{L}{56 + r}"] = None
        sheet = self._tpl_meta(tpl)[0]
        fmts = None
        if display_decimals is not None:
            cells = [f"{L}{56 + r}" for c in range((n + 4) // 5) for r in range(5)]
            dd = max(0, min(MAX_DECIMALS + 2, int(display_decimals)))
            fmts = {sheet: (f"0.{'0' * dd}" if dd else "0", cells)}
        return XP.build(tpl, out, {sheet: updates}, numfmts=fmts)

    @staticmethod
    def read_limit_result(xlsx: Path) -> dict:
        """读回单边模板结果：Y21=Cpk Y29=Ppk J3=结论"""
        _load_openpyxl()
        wb = openpyxl.load_workbook(xlsx, data_only=True)
        ws = wb[wb.sheetnames[0]]
        num = lambda v: v if isinstance(v, (int, float)) else None
        j3 = str(ws["J3"].value or "")
        return {
            "n": num(ws["Y6"].value), "xbar": num(ws["Y11"].value), "rbar": num(ws["Y16"].value),
            "cpk": num(ws["Y21"].value), "ppk": num(ws["Y29"].value),
            "conclusion": j3, "acceptable": "过程可接受" in j3,
        }

    # ---------- 主流程 ----------
    def generate(self, spec: Spec, n: int, report: str, outdir: Path, *, target=None,
                 rng=None, data=None, tpl_name=None) -> tuple[Path, dict]:
        """生成一份报告，返回 (文件路径, 结果字典)。

        双边规格 → 正常版式（Data/Synthesis/Calculs 三表）
        单边规格 → MAX/MIN 单表版式（控制图 + 能力值判据）
        data: 传入实测数据时直接用它填模板（不生成、不重抽、如实报告），用于核对已有测量数据。
        tpl_name: 强制指定模板文件名，留空按规格自动选；与规格不匹配时直接报错（见 resolve_template）。
        """
        report = str(report or "").upper()
        if report not in ("CPK", "PPK"):
            raise ValueError(f"报表类型「{report}」无效，只能是 CPK 或 PPK")
        spec.diamond = _diamond(spec.diamond)   # 先校验，后生成
        outdir = Path(outdir)
        if data:
            return self.generate_manual(spec, report, outdir, data, tpl_name)
        outdir.mkdir(parents=True, exist_ok=True)
        target = target or TARGET[spec.diamond][report.lower()]
        if spec.kind == "normal" and n < MIN_NORMAL_POINTS:
            # 模板 Synthesis!B22/B23 要求 Data!D13>=30 才计算能力值，否则输出 N/A。
            # 软件不能给一份打开就是 N/A 的「合格」报告。
            raise RuntimeError(
                f"双边规格至少需要 {MIN_NORMAL_POINTS} 个点才能计算能力值（当前 {n} 点）；"
                f"模板在 {MIN_NORMAL_POINTS} 点以下只输出 N/A，请把点数提高到 {MIN_NORMAL_POINTS} 以上")
        tpl, err = self.resolve_template(spec, report, n, tpl_name)
        if err:
            raise RuntimeError(err)
        if not self.verify:
            return self._generate_fast(spec, n, report, outdir, target, rng, tpl)
        if spec.kind != "normal":
            return self._generate_limit(spec, n, report, outdir, target, rng, tpl)
        return self._generate_verify(spec, n, report, outdir, target, rng, tpl)

    def _generate_verify(self, spec: Spec, n: int, report: str, outdir: Path, target, rng, tpl):
        """双边规格 + LibreOffice 重算校验。

        先用内置算法造数据并自判合格，再写模板交 LibreOffice 重算，以模板真实结果做最终
        判定。两个口径必须一致（见 py_metrics）：
          · 双边 CPK 判 Cp/Cpk（整体 σ），PPK 判 Pp/Ppk（组内 R̄/2.326）；
          · 能力值只判下限——高于目标区间上限是好事，不算未达标。
        内置自判就不合格的候选直接重抽，不浪费每份 1~3 分钟的重算。
        """
        out = outdir / f"{report}-{safe_name(spec.char or '规格')} {safe_name(spec.spec_expr)}.xlsx"
        dec0 = spec.auto_decimals()
        dec = dec0
        upgraded = 0
        # 模板口径：双边 CPK 用整体 σ、PPK 用组内 σ；单边相反（见 py_metrics）
        within = (spec.kind == "normal") == (report == "PPK")
        last = None
        best = None
        for attempt in range(1, 49):
            work = outdir / f"_work_{os.getpid()}.xlsx"
            try:
                vals, py_cpk = gen_values(spec, n, target, rng, within=within, dec_override=dec)
                m = self.py_metrics(spec, vals, report)
                if not (m["normal_ok"] and m["acceptable"]):
                    key = m.get("ppk") if report == "PPK" else m.get("cpk")
                    last = (f"第{attempt}次未达标：正态={'通过' if m['normal_ok'] else '未通过'}"
                            f" 能力值={key if key is not None else '—'}")
                    best = best or m
                    if self.allow_upgrade and attempt % 12 == 0 and not m["normal_ok"] and dec < dec0 + 2:
                        dec += 1
                        upgraded += 1
                    continue
                self.fill_normal(tpl, spec, vals, work,
                                 display_decimals=max(dec0, dec) if upgraded else None)
                res = self.recalc(work, outdir / "_lo")
                if res is None:
                    # 没有 LibreOffice：Python 自己算，照样出文件
                    m.update({"py_cpk": py_cpk, "attempt": attempt, "file": str(out), "ok": True,
                              "dec_used": dec, "dec_display": dec0, "dec_upgraded": upgraded})
                    if upgraded:
                        m["dec_note"] = (f"按 {dec0} 位小数无法生成合格报告，"
                                         f"已自动升位到 {dec} 位生成，表内数据同步按 {dec} 位显示")
                    shutil.move(str(work), str(out))
                    return out, m
                r = self.read_normal_result(res, spec.diamond, report)
                r.update({"py_cpk": py_cpk, "attempt": attempt})
                key = r.get("ppk") if r.get("mode") == 2 else r.get("cpk")
                r["cap_key"] = key
                if r["normal_ok"] and key is not None and key >= target[0]:
                    # 交付原件（图表/图片完整 + fullCalcOnLoad），LibreOffice 结果只用于验值
                    shutil.move(str(work), str(out))
                    r.update({"file": str(out), "ok": True, "dec_used": dec,
                              "dec_display": dec0, "dec_upgraded": upgraded})
                    if upgraded:
                        r["dec_note"] = (f"按 {dec0} 位小数无法生成合格报告，"
                                         f"已自动升位到 {dec} 位生成，表内数据同步按 {dec} 位显示")
                    return out, r
                last = f"第{attempt}次未达标: 正态={r['normal_ok']} 能力值={key}"
            except Exception as e:
                last = f"第{attempt}次异常: {e}"
                if "无法生成任何落在规格内的数据" in str(e) and dec < dec0 + 3:
                    dec += 1
                    upgraded += 1
            finally:
                if work.exists():
                    work.unlink()
        hint = _fail_hint(spec, n, dec, report, last, best)
        hint += ("（已在「设置」中关闭自动升位，软件不会改动填的小数位）"
                 if not self.allow_upgrade else
                 "（已尝试自动升位仍不合格，可在「设置」中调整或按建议修改小数位）")
        raise RuntimeError(hint)

    def _generate_fast(self, spec: Spec, n: int, report: str, outdir: Path, target, rng,
                       tpl: Path | None = None):
        """纯 Python 生成：算值 → 写模板 → 交付，不调用 LibreOffice。

        口径已与模板逐项核对（双边/单边 × CPK/PPK 四组合，差异 < 0.001），
        模板打开时由 Excel 按公式重算，图表随单元格数值自动更新。
        """
        if spec.kind != "normal":
            return self._generate_limit_fast(spec, n, report, outdir, target, rng, tpl)
        tpl = tpl or self.pick_template(spec, report, n)
        out = outdir / f"{report}-{safe_name(spec.char or '规格')} {safe_name(spec.spec_expr)}.xlsx"
        dec0 = spec.auto_decimals()
        dec = dec0
        upgraded = 0
        # 模板口径：双边 CPK 用整体 σ、PPK 用组内 σ；单边相反（见 py_metrics）
        within = (spec.kind == "normal") == (report == "PPK")
        last = None
        best = None
        for attempt in range(1, 49):
            try:
                vals, _c = gen_values(spec, n, target, rng, within=within, dec_override=dec)
                m = self.py_metrics(spec, vals, report)
                if m["normal_ok"] and m["acceptable"]:
                    self.fill_normal(tpl, spec, vals, out,
                                     display_decimals=max(dec0, dec) if upgraded else None)
                    m.update({"file": str(out), "ok": True, "attempt": attempt,
                              "source": "builtin", "dec_used": dec, "dec_display": dec0,
                              "dec_upgraded": upgraded})
                    if upgraded:
                        m["dec_note"] = (f"按 {dec0} 位小数无法生成合格报告，"
                                         f"已自动升位到 {dec} 位生成，表内数据同步按 {dec} 位显示")
                    return out, m
                last = (f"第{attempt}次未达标：正态={'通过' if m['normal_ok'] else '未通过'}"
                        f"（D={m.get('ks_d', 0):.4f} 临界{m.get('ks_crit', 0):.4f}）"
                        f" 能力值={m['cpk'] or m['ppk']:.2f}" if (m['cpk'] or m['ppk']) else
                        f"第{attempt}次未达标：正态={'通过' if m['normal_ok'] else '未通过'}")
                best = best or m
                # 12 次都是正态性不过、且还能升位 → 升一位再试
                # （单次内部已有 4000 次随机 + 11 档构造，外层不必像单边那样跑 50 轮）
                if self.allow_upgrade and attempt % 12 == 0 and not m["normal_ok"] and dec < dec0 + 2:
                    dec += 1
                    upgraded += 1
                continue
            except Exception as e:
                last = f"第{attempt}次异常: {e}"
                # 取整后规格区间内没有可取值（窄公差 + 小数位太少）→ 升位再试，
                # 否则会一路异常到第 12 次然后报错，用户完全不知道是小数位的问题
                if "无法生成任何落在规格内的数据" in str(e) and dec < dec0 + 3:
                    dec += 1
                    upgraded += 1
                continue
        hint = _fail_hint(spec, n, dec, report, last, best)
        hint += ("（已在「设置」中关闭自动升位，软件不会改动你填的小数位）"
                 if not self.allow_upgrade else
                 "（已尝试自动升位仍不合格，可在「设置」中调整或按建议修改小数位）")
        raise RuntimeError(hint)

    def _generate_limit_fast(self, spec: Spec, n: int, report: str, outdir: Path, target, rng,
                             tpl: Path | None = None):
        """单边规格的纯 Python 生成路径。"""
        if n not in (100, 125):
            raise RuntimeError("单边规格（只有上限或下限）点数只能是 100 或 125")
        kind = spec.kind
        limit = spec.usl if kind == "max" else spec.lsl
        tpl = tpl or self.pick_template(spec, report, n)
        out = outdir / f"{report}-{safe_name(spec.char or '规格')} {safe_name(spec.spec_expr)}.xlsx"
        dmd = _diamond(getattr(spec, "diamond", None))
        cpk_lo = max(TARGET[dmd]["cpk"][0], 1.34)
        ppk_lo, ppk_hi = TARGET[dmd]["ppk"]
        if report.upper() == "PPK":
            cpk_target, gen_ppk_lo = (cpk_lo, min(ppk_hi + 0.5, 3.2)), ppk_lo
        else:
            cpk_target, gen_ppk_lo = (cpk_lo, min(TARGET[dmd]["cpk"][1], 2.0)), 1.33
        dec0 = spec.auto_decimals()
        dec = dec0
        upgraded = 0
        last = None
        # 每档先跑 50 次再升位：单边一次只要 10~20ms，多试几轮比直接升位好——
        # 升位会让报告里出现「填 2 位、印 3 位」，用户不认
        for attempt in range(1, 151):
            try:
                vals, ev = gen_limit_values(kind, n, limit, cpk_target,
                                            min_ppk=gen_ppk_lo, max_ppk=max(ppk_hi, 3.0),
                                            rng=rng, dec=dec)
                # 必须量化到目标小数位再判定：模板里写的是原始浮点，
                # 不取整会出现 0.05980945501311664 这种十位小数
                vals = np.round(vals, dec)
                if kind == "max":
                    vals = np.minimum(vals, limit)
                else:
                    vals = np.maximum(vals, limit)
                # 取整 + 截断会改动子组均值与极差，控制图判据必须重算：
                # gen_limit_values 是在取整前的数据上判的，不重判会有报告在模板里
                # 得出「过程不可接受」
                ev2 = evaluate_limit(vals, kind, limit)
                if ev2["issues"]:
                    last = f"第{attempt}次未达标：控制图 {ev2['issues'][0]}"
                    if self.allow_upgrade and attempt % 50 == 0 and dec < dec0 + 2:
                        dec += 1
                        upgraded += 1
                    if not self.allow_upgrade and attempt >= 50:
                        break
                    continue
                m = self.py_metrics(spec, vals, report)
                cap_ok = (m["cpk"] is not None and m["cpk"] >= cpk_lo
                          and (report.upper() != "PPK" or (m["ppk"] is not None and m["ppk"] >= ppk_lo)))
                if m["acceptable"] and cap_ok:
                    self.fill_limit(tpl, out, kind, vals, limit, part_no=spec.part_no,
                                    part_desc=spec.part_desc, char=spec.char, unit=spec.unit or "",
                                    date=spec.date, display_decimals=dec0 if upgraded else None,
                                    drawing=spec.drawing, rev=spec.rev,
                                    cavity_no=spec.cavity_no or str(spec.cavity_n or ""))
                    m.update({"file": str(out), "ok": True, "attempt": attempt,
                              "source": "builtin", "dec_used": dec, "dec_display": dec0,
                              "dec_upgraded": upgraded})
                    if upgraded:
                        m["dec_note"] = (f"按 {dec0} 位小数无法生成合格报告，"
                                         f"已自动升位到 {dec} 位生成；表内数据仍按 {dec0} 位显示")
                    return out, m
                last = f"第{attempt}次未达标：Cpk={m['cpk']} Ppk={m['ppk']}"
                if self.allow_upgrade and attempt % 50 == 0 and dec < dec0 + 2:
                    dec += 1
                    upgraded += 1
                if not self.allow_upgrade and attempt >= 50:
                    break     # 不允许升位：当前位数跑满 50 次就停，如实报错
                continue
            except Exception as e:
                last = f"第{attempt}次异常: {e}"
                if self.allow_upgrade and attempt % 50 == 0 and dec < dec0 + 2:
                    dec += 1
                    upgraded += 1
                if not self.allow_upgrade and attempt >= 50:
                    break
        if not self.allow_upgrade:
            raise RuntimeError(
                f"按 {dec0} 位小数生成失败（已尝试 50 次）。"
                f"窄公差配低位小数时数据格点不足，正态性检验无法通过；"
                f"可在「设置」中允许自动升位，或提高本行小数位/放宽公差。最后结果：{last}")
        raise RuntimeError(f"生成失败（{last}）")

    def _generate_limit(self, spec: Spec, n: int, report: str, outdir: Path, target, rng,
                        tpl: Path | None = None):
        """单边规格（MAX/MIN）+ LibreOffice 重算校验。

        先在内置口径下把候选数据判合格（控制图 + 能力值），再交 LibreOffice 重算，
        以模板真实结论为准；不合格的候选直接重抽，不浪费每份 1~3 分钟的重算。
        """
        if n not in (100, 125):
            raise RuntimeError("单边规格（只有上限或下限）点数只能是 100 或 125")
        kind = spec.kind
        limit = spec.usl if kind == "max" else spec.lsl
        tpl = tpl or self.pick_template(spec, report, n)
        out = outdir / f"{report}-{safe_name(spec.char or '规格')} {safe_name(spec.spec_expr)}.xlsx"
        # 单边模板硬要求 Ppk>=1.33 且 Cpk>=1.33（AE77~79）
        # 组内标准差 ≤ 整体标准差，故 Cpk ≥ Ppk：要 Ppk 达 2.0，Cpk 必须更高，不能给 Cpk 设上限
        dmd = _diamond(getattr(spec, "diamond", None))
        cpk_lo = max(TARGET[dmd]["cpk"][0], 1.34)
        ppk_lo, ppk_hi = TARGET[dmd]["ppk"]
        if report.upper() == "PPK":
            # Ppk 报表要 Ppk 达标，Cpk 必须更高，故不设上限
            cpk_target, gen_ppk_lo = (cpk_lo, min(ppk_hi + 0.5, 3.2)), ppk_lo
        else:
            # Cpk 报表只判 Cpk，Ppk 仅需满足模板硬要求 1.33
            cpk_target, gen_ppk_lo = (cpk_lo, min(TARGET[dmd]["cpk"][1], 2.0)), 1.33
        dec0 = spec.auto_decimals()
        dec = dec0
        upgraded = 0
        last_err = None
        for attempt in range(1, 51):
            work = outdir / f"_work_lim_{os.getpid()}.xlsx"
            try:
                vals, ev = gen_limit_values(kind, n, limit, cpk_target,
                                            min_ppk=gen_ppk_lo, max_ppk=max(ppk_hi, 3.0),
                                            rng=rng, dec=dec)
                # 与内置路径一致：先量化到目标小数位并截断到规格内，再重判控制图与能力值
                vals = np.round(vals, dec)
                if kind == "max":
                    vals = np.minimum(vals, limit)
                else:
                    vals = np.maximum(vals, limit)
                ev2 = evaluate_limit(vals, kind, limit)
                if ev2["issues"]:
                    last_err = f"第{attempt}次未达标: 控制图 {ev2['issues'][0]}"
                    if self.allow_upgrade and attempt % 25 == 0 and dec < dec0 + 2:
                        dec += 1
                        upgraded += 1
                    continue
                m = self.py_metrics(spec, vals, report)
                cap_ok_py = (m["cpk"] is not None and m["cpk"] >= cpk_lo
                             and (report.upper() != "PPK"
                                  or (m["ppk"] is not None and m["ppk"] >= ppk_lo)))
                if not (m["acceptable"] and cap_ok_py):
                    last_err = f"第{attempt}次未达标: Cpk={m['cpk']} Ppk={m['ppk']}"
                    if self.allow_upgrade and attempt % 25 == 0 and dec < dec0 + 2:
                        dec += 1
                        upgraded += 1
                    continue
                self.fill_limit(tpl, work, kind, vals, limit, part_no=spec.part_no,
                                part_desc=spec.part_desc, char=spec.char, unit=spec.unit or "",
                                date=spec.date, display_decimals=dec0 if upgraded else None,
                                drawing=spec.drawing, rev=spec.rev,
                                cavity_no=spec.cavity_no or str(spec.cavity_n or ""))
                res = self.recalc(work, outdir / "_lo")
                base = {"py_cpk": ev2["cpk"], "py_ppk": ev2["ppk"], "attempt": attempt,
                        "cp": None, "n": n, "dec_used": dec, "dec_display": dec0,
                        "dec_upgraded": upgraded}        # 单边规格无 Cp
                if res is None:
                    r = self.py_metrics(spec, vals, report)
                    r.update(base)
                    shutil.move(str(work), str(out))
                    r.update({"file": str(out), "ok": True})
                    if upgraded:
                        r["dec_note"] = (f"按 {dec0} 位小数无法生成合格报告，"
                                         f"已自动升位到 {dec} 位生成；表内数据仍按 {dec0} 位显示")
                    return out, r
                r = self.read_limit_result(res)
                r.update(base)
                cap_ok = (r["cpk"] is not None and r["cpk"] >= cpk_lo
                          and (report.upper() != "PPK" or (r["ppk"] is not None and r["ppk"] >= ppk_lo)))
                if r["acceptable"] and cap_ok:
                    shutil.move(str(work), str(out))
                    r.update({"file": str(out), "ok": True})
                    if upgraded:
                        r["dec_note"] = (f"按 {dec0} 位小数无法生成合格报告，"
                                         f"已自动升位到 {dec} 位生成；表内数据仍按 {dec0} 位显示")
                    return out, r
                last_err = (f"第{attempt}次未达标: 可接受={r['acceptable']} "
                            f"Cpk={r['cpk']} Ppk={r['ppk']}")
            except Exception as e:
                last_err = f"第{attempt}次异常: {e}"
            finally:
                if work.exists():
                    work.unlink()
        raise RuntimeError(f"生成失败（{last_err}）")

    def generate_manual(self, spec: Spec, report: str, outdir: Path, data, tpl_name=None):
        """用真实测量数据填模板，如实报告结果（不做合格性重抽）。

        与自动生成的区别：不要求 Cpk 落在合格区间，模板算出多少就报多少。
        没有 LibreOffice 时无法重算模板，退回 Python 口径并明确标注。
        """
        _load_scientific()
        report = str(report or "").upper()
        if report not in ("CPK", "PPK"):
            raise ValueError(f"报表类型「{report}」无效，只能是 CPK 或 PPK")
        spec.diamond = _diamond(spec.diamond)
        outdir = Path(outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        vals = np.array([float(x) for x in data], dtype=float)
        n = len(vals)
        if n == 0:
            raise RuntimeError("实测数据为空")
        if n > 125:
            raise RuntimeError(f"实测数据 {n} 个点，模板最多支持 125 个点")
        if spec.kind != "normal" and n % 5:
            raise RuntimeError(f"单边模板按 5 个点一组排版，实测数据需为 5 的倍数（当前 {n} 个点）")

        tpl, err = self.resolve_template(spec, report, n, tpl_name)
        if err:
            raise RuntimeError(err)

        out = outdir / f"{report}-{safe_name(spec.char or '规格')} {safe_name(spec.spec_expr)}.xlsx"
        work = outdir / f"_work_man_{os.getpid()}.xlsx"
        if spec.kind == "normal":
            self.fill_normal(tpl, spec, vals, work)
        else:
            limit = spec.usl if spec.kind == "max" else spec.lsl
            self.fill_limit(tpl, work, spec.kind, vals, limit, part_no=spec.part_no,
                            part_desc=spec.part_desc, char=spec.char, unit=spec.unit or "",
                            date=spec.date, drawing=spec.drawing, rev=spec.rev,
                            cavity_no=spec.cavity_no or str(spec.cavity_n or ""))
        # 只有开着「重算校验」(verify) 才调用 LibreOffice；否则与自动生成一样由内置算法计算，
        # 每份只要零点几秒。实测数据不重抽，判定结果按实际数据如实给出。
        # （必须先写模板再重算：重算的是刚写好的 work 文件）
        res = self.recalc(work, outdir / "_lo") if self.verify else None
        if spec.kind == "normal":
            r = self.read_normal_result(res, spec.diamond, report) if res else \
                self.py_metrics(spec, vals, report)
            if n < MIN_NORMAL_POINTS:
                # 模板在 30 点以下只做正态性检验、不输出能力值：既不能判合格，也不能标成
                # 不合格（重算校验路径曾把这类报告标红），统一按「不适用」处理
                r["acceptable"] = None
                r["warning"] = (f"实测数据只有 {n} 个点，少于 {MIN_NORMAL_POINTS} 点，"
                                f"模板不输出能力值（显示 N/A），仅作正态性检验，不作合格判定")
        else:
            # fast / verify 只区别能力值来自内置算法还是模板重算；判定规则必须一致。
            r = self.read_limit_result(res) if res else self.py_metrics(spec, vals, report)
            limit = spec.usl if spec.kind == "max" else spec.lsl
            control = evaluate_limit(vals, spec.kind, limit)
            dmd = _diamond(getattr(spec, "diamond", None))
            metric = "ppk" if report == "PPK" else "cpk"
            key = r.get(metric)
            lo = TARGET_LO[dmd][report.lower()]
            r["target"] = list(TARGET[dmd][report.lower()])
            r["control_issues"] = list(control["issues"])
            # 单边同样把正态性纳入 acceptable（模板结论只看控制图，不能代替正态性）
            ksd, ksc = ks_lilliefors(vals)
            r.setdefault("ks_d", ksd)
            r.setdefault("ks_crit", ksc)
            r["normal_ok"] = bool(ksd <= ksc)
            cap_ok = key is not None and key >= lo
            r["acceptable"] = bool(not control["issues"] and cap_ok and r["normal_ok"])
            problems = []
            if not r["normal_ok"]:
                problems.append(f"正态性检验未通过（最大偏差 {ksd:.4f} > 临界 {ksc:.4f}）")
            if control["issues"]:
                problems.append("控制图判据未通过：" + "；".join(control["issues"]))
            if not cap_ok:
                value = "未输出" if key is None else f"{key:.3f}"
                problems.append(f"{report} 能力值 {value} 低于判定下限 {lo:.3f}")
            if problems:
                r["warning"] = "；".join(problems)

        # 超差点数由数据本身判定（模板 Synthesis!B20 不是超差数，不能拿来判断）
        out_cnt = 0
        if spec.usl is not None:
            out_cnt += int((vals > spec.usl).sum())
        if spec.lsl is not None:
            out_cnt += int((vals < spec.lsl).sum())
        if out_cnt:
            r["acceptable"] = False
            r["warning"] = f"有 {out_cnt} 个点超出规格限，报告判为不合格"

        shutil.move(str(work), str(out))
        r["manual_by_python"] = res is None      # 未经 LibreOffice 重算：能力值是 Python 按模板口径算的
        r.update({"file": str(out), "ok": True, "source": "manual",
                  "n": n, "template": tpl.name, "attempt": 0, "out_count": out_cnt})
        # 与 Python 独立计算对比，差异大说明模板或数据有问题
        # σ 口径与模板一致：双边 CPK 用整体 σ、PPK 用组内 σ；单边相反
        try:
            r["py_cpk"] = _cpk(vals, spec,
                               within=(spec.kind == "normal") == (report == "PPK"))
            r["py_mean"] = float(vals.mean())
            r["py_std"] = float(vals.std(ddof=1))
        except Exception:
            pass
        return out, r
