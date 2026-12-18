"""节点到期提醒：把「N 天内到期 / 已逾期」的开发节点推到群机器人或微信推送服务。

只做单向、低耦合的 webhook：不依赖任何第三方 SDK，也不读取门户账号。

每天最多三条，按「早 / 中 / 晚」三个时段各发一条，额度用在刀刃上：
  08:30 今日必办   —— 已逾期 + 今天到期，早上把当天必须处理的摆到眼前；
  13:30 临期与变化 —— 1~3 天内到期，午休后处理“马上就到”的节点；
  17:00 收尾预排   —— 4~7 天内到期，下班前把本周剩余排期过一遍。
同一条节点当天只出现一次；某一时段没有新内容就不发，绝不空耗额度。
记录写在数据目录的 `_推送记录.json`，重复启动软件不会重复刷屏。

配置项在 settings.json（设置 → 到期提醒）：
  reminder_enabled   是否开启（默认 False）
  reminder_kind      wecom / dingtalk / pushplus / serverchan（默认 wecom）
  reminder_webhook   机器人 webhook 完整地址；pushplus 填 token；serverchan 填 SendKey
  reminder_days      提前几天提醒（默认 3，含逾期项）
  reminder_muted     静音开关：开启时暂停自动推送（手动「发送测试」不受影响）

渠道说明见 docs/推送配置说明.md：
  wecom / dingtalk  群机器人，免费，适合电脑/手机都装企业微信或钉钉的人；
  pushplus          普通微信收消息（关注公众号即可），单人使用最省事；
  serverchan        普通微信收消息（Server酱），等价方案。
个人微信号没有官方的机器人接口，任何“直接发到个人微信”的工具都走第三方协议，
有封号风险，本软件不采用。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime

from .dashboard import build_dashboard
from .jsonstore import dump_json, file_lock, load_json

RECORD_FILE = "_推送记录.json"
_MAX_ITEMS = 20

SLOTS = (
    ("morning", 8, 30, "今日必办"),
    ("noon", 13, 30, "临期与变化"),
    ("evening", 17, 0, "收尾预排"),
)
SLOT_LABEL = {key: label for key, _h, _m, label in SLOTS}

KINDS = {
    "wecom": "企业微信群机器人",
    "dingtalk": "钉钉群机器人",
    "pushplus": "PushPlus（微信）",
    "serverchan": "Server酱（微信）",
}


# ---------------------------------------------------------------- 取数

def collect(projects, settings, today: date | None = None) -> list[dict]:
    """收集要推送的节点：未完成、且剩余天数 ≤ reminder_days（含逾期）。"""
    try:
        days = int(settings.get("reminder_days", 3))
    except (TypeError, ValueError):
        days = 3
    days = max(0, min(days, 60))
    dash = build_dashboard(projects, [], today)
    out = []
    for m in dash.milestones:
        if m.get("done"):
            continue
        dl = m.get("days_left")
        if dl is None or dl > days:
            continue
        out.append(m)
    return out


def _nodes_for_slot(slot: str, projects, settings, today: date) -> list[dict]:
    """按时段挑节点：早=逾期/今天，午=1~3 天，晚=4~7 天（互不重叠）。"""
    try:
        days = int(settings.get("reminder_days", 3))
    except (TypeError, ValueError):
        days = 3
    days = max(0, min(days, 60))
    dash = build_dashboard(projects, [], today)
    out = []
    for m in dash.milestones:
        if m.get("done"):
            continue
        dl = m.get("days_left")
        if dl is None:
            continue
        # reminder_days 是上限：午间 1~3、晚间 4~7 都不得超过它（晚间原有
        # days>7 时放宽到 days 的行为保留）；早间逾期/今天不受上限影响。
        if slot == "morning" and dl <= 0:
            out.append(m)
        elif slot == "noon" and 1 <= dl <= min(3, days):
            out.append(m)
        elif slot == "evening" and 4 <= dl <= max(7, days) and dl <= days:
            out.append(m)
    return out


def _node_key(m: dict) -> str:
    return f"{m.get('project', '')}|{m.get('name', '')}|{m.get('plan_date', '')}"


def format_text(nodes: list[dict], today: date | None = None) -> str:
    """企业微信 / 钉钉都吃 markdown。"""
    today = today or date.today()
    if not nodes:
        return ""
    lines = [f"### PMWorkbench 节点提醒（{today:%Y-%m-%d}）"]
    for m in nodes[:_MAX_ITEMS]:
        dl = m.get("days_left")
        if dl is None:
            when = m.get("plan_date", "")
        elif dl < 0:
            when = f"逾期 {abs(dl)} 天"
        elif dl == 0:
            when = "今天到期"
        else:
            when = f"{dl} 天后到期"
        note = f"（{m['note']}）" if m.get("note") else ""
        lines.append(f"- {m.get('project', '')} · {m.get('name', '')}{note}　{m.get('plan_date', '')}　{when}")
    if len(nodes) > _MAX_ITEMS:
        lines.append(f"- 其余 {len(nodes) - _MAX_ITEMS} 项略")
    return "\n".join(lines)


def format_slot(slot: str, nodes: list[dict], today: date | None = None) -> str:
    """按时段生成消息：标题带时段，正文按「逾期优先」排序，最多 8 条。"""
    today = today or date.today()
    if not nodes:
        return ""
    label = SLOT_LABEL.get(slot, "节点提醒")
    ordered = sorted(nodes, key=lambda m: (m.get("days_left") is None,
                                           m.get("days_left") or 0))
    overdue = sum(1 for m in ordered if (m.get("days_left") or 0) < 0)
    lines = [f"### PMWorkbench · {label}（{today:%m-%d}）"]
    if overdue:
        lines.append(f"> 逾期 {overdue} 项，建议先处理。")
    for m in ordered[:8]:
        dl = m.get("days_left")
        if dl is None:
            when = m.get("plan_date", "")
        elif dl < 0:
            when = f"**逾期 {abs(dl)} 天**"
        elif dl == 0:
            when = "**今天到期**"
        elif dl == 1:
            when = "明天到期"
        else:
            when = f"{dl} 天后到期"
        lines.append(f"- {m.get('project', '')} · {m.get('name', '')}　"
                     f"{m.get('plan_date', '')}　{when}")
    if len(ordered) > 8:
        lines.append(f"- 其余 {len(ordered) - 8} 项见软件内看板")
    return "\n".join(lines)


# ---------------------------------------------------------------- 发送

def send(kind: str, url: str, text: str, timeout: float = 10.0) -> tuple[bool, str]:
    """发到对应渠道。返回 (是否成功, 失败原因或空串)。网络失败不抛异常。"""
    url = (url or "").strip()
    if not url:
        return False, "没有填写地址 / token"
    if kind == "pushplus":
        # PushPlus：普通微信关注公众号即可收消息；url 填 token
        token = url.rsplit("/", 1)[-1] if "/" in url else url
        body = json.dumps({"token": token, "title": "PMWorkbench 节点提醒",
                           "content": text, "template": "markdown"},
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            "https://www.pushplus.plus/send", data=body, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"})
        _parse = _parse_pushplus
    elif kind == "serverchan":
        # Server酱：普通微信关注「方糖」服务号即可收消息；url 填 SendKey
        key = url.rsplit("/", 1)[-1].replace(".send", "") if "/" in url else url
        body = urllib.parse.urlencode({"title": "PMWorkbench 节点提醒", "desp": text}).encode("utf-8")
        req = urllib.request.Request(
            f"https://sctapi.ftqq.com/{key}.send", data=body, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"})
        _parse = _parse_serverchan
    else:
        if kind == "dingtalk":
            payload = {"msgtype": "markdown",
                       "markdown": {"title": "PMWorkbench 节点提醒", "text": text}}
        else:
            payload = {"msgtype": "markdown", "markdown": {"content": text}}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json; charset=utf-8"})
        _parse = _parse_bot
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(4096).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return False, f"服务器返回 HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, f"网络不通：{exc}"
    return _parse(raw)


def _parse_bot(raw: str) -> tuple[bool, str]:
    """企业微信 / 钉钉在 HTTP 200 里用 errcode 表示业务错误。

    非 JSON、非对象或缺状态码都判失败：无法确认送达时不能当成功，
    否则会记成已推、当天不再重试。
    """
    try:
        data = json.loads(raw)
    except ValueError:
        return False, "推送服务返回的不是有效 JSON"
    if not isinstance(data, dict) or ("errcode" not in data and "errCode" not in data):
        return False, "推送服务响应缺少状态码"
    code = data.get("errcode", data.get("errCode"))
    if code not in (0, "0"):
        return False, str(data.get("errmsg") or data.get("errMsg") or f"errcode={code}")
    return True, ""


def _parse_pushplus(raw: str) -> tuple[bool, str]:
    try:
        data = json.loads(raw)
    except ValueError:
        return False, "PushPlus 返回的不是有效 JSON"
    if not isinstance(data, dict) or "code" not in data:
        return False, "PushPlus 响应缺少状态码"
    if data.get("code") not in (200, "200"):
        return False, str(data.get("msg") or f"code={data.get('code')}")
    return True, ""


def _parse_serverchan(raw: str) -> tuple[bool, str]:
    try:
        data = json.loads(raw)
    except ValueError:
        return False, "Server酱返回的不是有效 JSON"
    if not isinstance(data, dict) or "code" not in data:
        return False, "Server酱响应缺少状态码"
    if data.get("code") not in (0, "0"):
        return False, str(data.get("message") or f"code={data.get('code')}")
    return True, ""


# ---------------------------------------------------------------- 调度

def _record_path(root):
    return root / RECORD_FILE


def _load_record(root, today: date) -> dict:
    """读今天的推送记录；旧格式（只有 date/count）按「早间已推」兼容。"""
    data, _err = load_json(_record_path(root), {}, label="推送记录",
                           check=lambda v: isinstance(v, dict))
    if str(data.get("date") or "") != today.isoformat():
        return {"date": today.isoformat(), "slots": {}}
    if "slots" not in data:
        return {"date": today.isoformat(),
                "slots": {"morning": {"ids": [], "at": str(data.get("count") or "")}}}
    return data


def _sent_ids(record: dict) -> set[str]:
    out: set[str] = set()
    for slot in (record.get("slots") or {}).values():
        for i in (slot or {}).get("ids") or []:
            out.add(str(i))
    return out


def push_due(root, settings, today: date | None = None, now: datetime | None = None,
             force: bool = False) -> tuple[int, str]:
    """按时段推送到期节点；返回 (本次发出的消息条数, 失败原因)。

    - 每天最多三条：早 08:30 / 午 13:30 / 晚 17:00，已发过的时段不重复；
    - 同一条节点当天只出现一次（三个时段共用去重集合）；
    - 某时段没有新内容就不发，把额度留给真正有用的信息；
    - 网络失败立即返回原因，下一次定时检查会重试该时段。
    """
    if not force and not settings.get("reminder_enabled", False):
        return 0, ""
    if not force and settings.get("reminder_muted", False):
        return 0, ""                     # 静音期间不自动刷屏，手动测试仍可发
    kind = str(settings.get("reminder_kind", "wecom") or "wecom")
    url = str(settings.get("reminder_webhook", "") or "")
    if not url:
        return 0, "已开启到期提醒，但没有填写 webhook 地址"

    now = now or datetime.now()
    today = today or now.date()
    record = _load_record(root, today)
    slots = record.setdefault("slots", {})
    sent_today = _sent_ids(record)
    try:
        from .database import ProjectDatabase
        db = ProjectDatabase(root)
        try:
            projects = db.list_projects()
        finally:
            db.close()
    except Exception as exc:                     # noqa: BLE001  提醒失败不能影响启动
        return 0, f"读取项目失败：{exc}"

    sent = 0
    for key, hh, mm, _label in SLOTS:
        if key in slots:
            continue                          # 该时段今天已经处理过
        if not force and not settings.get(f"reminder_{key}", True):
            continue
        if not force and (now.hour, now.minute) < (hh, mm):
            continue
        nodes = [m for m in _nodes_for_slot(key, projects, settings, today)
                 if _node_key(m) not in sent_today]
        if not nodes:
            continue                          # 空时段不标记，稍后出现节点仍可发
        ok, err = send(kind, url, format_slot(key, nodes, today))
        if not ok:
            return sent, f"{SLOT_LABEL[key]}推送失败：{err}"
        ids = [_node_key(m) for m in nodes]
        sent_today.update(ids)
        slots[key] = {"ids": ids, "at": now.strftime("%H:%M")}
        sent += 1
        # 每时段成功即落盘：后续时段失败提前返回时，已发的不会重复发送。
        # 落盘前在跨进程锁内重读合并：另一个实例刚写入的时段不能被本实例的
        # 旧记录覆盖掉（否则对方已发的时段会被重复推送）。
        try:
            with file_lock(_record_path(root)):
                fresh = _load_record(root, today)
                fresh_slots = fresh.setdefault("slots", {})
                for slot_key, slot_val in slots.items():
                    fresh_slots.setdefault(slot_key, slot_val)
                record = fresh
                slots = fresh_slots
                dump_json(_record_path(root), record)
        except OSError:
            pass                              # 记录写不进去最多下次再补推

    return sent, ""


def send_test(settings) -> tuple[bool, str]:
    """发送一条固定内容的测试消息，验证渠道配置是否可用。

    与 push_due 的区别：不依赖「有没有到期节点」、不看总开关，收到消息即代表
    webhook/token 正确。返回 (是否成功, 失败原因)。
    """
    kind = str(settings.get("reminder_kind", "wecom") or "wecom")
    url = str(settings.get("reminder_webhook", "") or "").strip()
    if not url:
        return False, "还没有填写机器人地址或 token"
    text = ("【PMWorkbench 推送测试】\n"
            "收到这条消息，说明推送配置正确。\n"
            f"渠道：{kind}　时间：{datetime.now():%Y-%m-%d %H:%M}")
    ok, err = send(kind, url, text)
    if not ok:
        return False, err or "发送失败"
    return True, ""
