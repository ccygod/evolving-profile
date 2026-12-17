"""Detect prompts that need complete (exhaustive) coverage instead of Top-K recall.

Semantic recall/research return a bounded candidate set, so a question such as
"梳理我这个月的工作" answered from them silently looks complete while it is not.
This module recognises time-window and inventory questions and resolves relative
time expressions to concrete dates in the user's time zone (Asia/Shanghai), so
the hook can route the Agent to ``ep_exhaustive_search`` first.

Pure functions, no I/O; safe to call on every prompt.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

TZ = dt.timezone(dt.timedelta(hours=8), "Asia/Shanghai")

_CN_NUM = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
           "十一": 11, "十二": 12, "半": 0}

INVENTORY = re.compile(r"梳理|盘点|汇总|全部|所有|全量|查全|列出|罗列|回顾|复盘|时间线|做过哪些|做了哪些|做了什么|干了什么|都做了|都聊了|有哪些(工作|项目|会话|内容|事)|工作情况|周报|月报|日报")
HISTORY = re.compile(r"做|工作|项目|会话|对话|聊|讨论|处理|任务|进展|记录|内容|客户|方案|历史|写了|改了|修了")
# "Which conversation was X in / where did I put X": the answer is one or more
# sessions, and Top-K recall routinely returns only the most similar one.
LOCATOR = re.compile(
    r"(哪个|哪一个|哪次|哪些|哪条)(对话|会话|聊天|窗口|线程|thread|session)"
    r"|在哪(个|一个)?(对话|会话|窗口|宿主|agent|Agent)"
    r"|(之前|以前|上次|原来|先前|早先)[^。？?!！\n]{0,24}(在哪|放哪|放在哪|存哪|哪里|哪儿|哪个|哪次)"
    r"|(什么时候|哪天)[^。？?!！\n]{0,8}(聊|做|说|讨论|提|写|改)过"
    r"|找(一下|找|到)?(之前|以前|上次)"
)


def _num(token: str) -> int | None:
    if token.isdigit():
        return int(token)
    return _CN_NUM.get(token)


def _day_bounds(start: dt.date, end: dt.date) -> tuple[str, str]:
    return start.isoformat(), end.isoformat()


def _month_end(year: int, month: int) -> dt.date:
    nxt = dt.date(year + (month == 12), 1 if month == 12 else month + 1, 1)
    return nxt - dt.timedelta(days=1)


# ---- 日期与非日期的判别（线上误判："重写 1.4–1.9 秒"被读成 1 月 4 日到 1 月 9 日）----
# 后面紧跟计量单位：数字区间是量，不是日期
_UNIT_AFTER = re.compile(
    r"\s*(?:秒|毫秒|微秒|ms\b|sec\b|s\b|分钟|分(?!钟)|min\b|小时|时(?![间候])|h\b|倍|万|千|亿|元|块|刀|美元|%|％|‰|"
    r"GB|MB|KB|TB|G\b|M\b|K\b|k\b|题|条|个|次|版|级|行|页|轮|名|人|台|张|度|像素|px|x\b|×|折|段|项|份|套|只|位|岁|"
    r"公里|米|cm|mm|kg|斤|吨|天|周|年|月(?![份初末底内])|星期|token|tokens|字|分段|帧|fps|qps)", re.I)
# 日期介词（紧挨在表达式前）、日期名词（紧跟在表达式后）
_DATE_PREP_BEFORE = re.compile(r"(?:从|自|自从|于|在|截至|截止|到|至|期间|since|from|between|until|during|on)\s*$", re.I)
_DATE_NOUN_AFTER = re.compile(r"\s*(?:之间|期间|这段|前后|当天|那天|的(?:会话|对话|记录|工作|进展|情况|内容|聊天|日志|提交))")
_YEAR_IN_SENTENCE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_SENTENCE_BREAK = re.compile(r"[。！？!?；;\n]")
# 单日"M月D号"后面接的是名词（3号楼/3号线），不是日期
_HAO_NOUN = re.compile(r"[号](?:楼|线|机|店|仓|院|门|库|柜|口|位|桌|箱|窗|包|馆|厅|室|井)")
# "近3月内/最近3月的"是时长，不是"3 月份"
_DURATION_ONLY_PREFIX = re.compile(r"(?:用了|花了|历时|约|共|持续|大概|差不多|每|第|隔|整整|满|超过|不到|将近|需要|耗时|等了|跑了|才|仅|只)\s*$")
_DURATION_PREFIX = re.compile(r"(?:最近|近|过去|前|后|这|未来|持续|共|用了|花了|历时|约|大概|差不多|每|第|隔|整整|满|超过|不到|将近)\s*$")


def _sentence_has_year(t: str, start: int, end: int) -> bool:
    left = max((m.end() for m in _SENTENCE_BREAK.finditer(t, 0, start)), default=0)
    right = _SENTENCE_BREAK.search(t, end)
    segment = t[left:start] + " " + t[end:right.start() if right else len(t)]
    return bool(_YEAR_IN_SENTENCE.search(segment))


def _has_date_context(t: str, start: int, end: int) -> bool:
    """表达式前后有明确的日期语境：日期介词、日期名词，或同句有年份。"""
    return bool(_DATE_PREP_BEFORE.search(t[max(0, start - 8):start]) or _DATE_NOUN_AFTER.match(t, end)
                or _sentence_has_year(t, start, end))


_RANGE_SEP = r"(?:到|至|~|～|—|-|–)"
_EXPLICIT_RANGE = re.compile(
    r"(?<![\d.\-/A-Za-z])(?:(\d{4})[-/.年])?(\d{1,2})([-/.月])(\d{1,2})([日号]?)\s*(" + _RANGE_SEP + r")\s*"
    r"(?:(\d{4})[-/.年])?(?:(\d{1,2})([-/.月]))?(\d{1,2})([日号]?)(?![\d]|[.\-/]\d)")


def _explicit_range(t: str, today: dt.date) -> dict[str, Any] | None:
    """2026-11-15 到 2026-11-21 / 11-15到11-21 / 11月15日到21日。
    小数区间（1.4–1.9 秒）、版本号、比例（3/5）不是日期：见 _UNIT_AFTER 与下面的语境要求。"""
    for m in _EXPLICIT_RANGE.finditer(t):
        marker = m.group(3) == "月" or bool(m.group(5)) or bool(m.group(8)) == "月" or m.group(9) == "月" or bool(m.group(11))
        explicit_marker = "月" in (m.group(3) or "") or "月" in (m.group(9) or "") or bool(m.group(5)) or bool(m.group(11))
        has_year = bool(m.group(1) or m.group(7))
        if _UNIT_AFTER.match(t, m.end()) and not explicit_marker:
            continue
        if not explicit_marker:
            seps = {m.group(3)} | ({m.group(9)} if m.group(9) else set())
            if "." in seps:
                # 点号小数写法：必须有明确日期语境（介词/日期名词/同句年份）或带年份
                if not (has_year or _has_date_context(t, m.start(), m.end())):
                    continue
            else:
                # - 或 /：要么有语境，要么是"到/至/~"连接的两端都带月份的完整写法（12-17到12-20）
                # 12-17到12-20：两端都带月份，且某个"日"大于 12（排除 3-1到5-2、3/5到4/5 这类比分、比例）
                full_both = (bool(m.group(8)) and m.group(6) in ("到", "至", "~", "～")
                             and max(int(m.group(4)), int(m.group(10))) > 12)
                if not (has_year or full_both or _has_date_context(t, m.start(), m.end())):
                    continue
        y1 = int(m.group(1) or today.year); mo1 = int(m.group(2)); d1 = int(m.group(4))
        y2 = int(m.group(7) or y1); mo2 = int(m.group(8) or mo1); d2 = int(m.group(10))
        try:
            s, e = dt.date(y1, mo1, d1), dt.date(y2, mo2, d2)
        except ValueError:
            continue
        if s <= e:
            return {"start": s.isoformat(), "end": e.isoformat(), "expression": m.group(0)}
    return None


_MONTH_RANGE = re.compile(r"(?<![\d.\-/A-Za-z])(\d{1,2})\s*月?\s*(?:到|至|~|～|—|-|–)\s*(\d{1,2})\s*月(?![活薪均供付租费息收销])")
_SINGLE_DATE = re.compile(
    r"(?<![\d.\-/A-Za-z])(?:(\d{4})[-/.年])?(\d{1,2})月(\d{1,2})[日号]|(?<![\d.\-/A-Za-z])((?:19|20)\d{2})-(\d{1,2})-(\d{1,2})(?![\d]|[.\-/]\d)")
_SINGLE_MONTH = re.compile(r"(?<![\d.\-/A-Za-z])(?:(\d{4})年)?(\d{1,2}|十一|十二|[一二三四五六七八九十])月(?:份|里|的|内|中)")


def resolve_window(text: str, now: dt.datetime | None = None) -> dict[str, Any] | None:
    """Return {start, end, expression} for the first time expression found, else None."""
    now = (now or dt.datetime.now(TZ)).astimezone(TZ)
    today = now.date()
    t = text or ""

    found = _explicit_range(t, today)
    if found:
        return found
    # Month ranges: 8–10月 / 8月到10月
    for m in _MONTH_RANGE.finditer(t):
        a, b = int(m.group(1)), int(m.group(2))
        if 1 <= a <= b <= 12:
            year = today.year if b <= today.month else today.year - 1
            s, e = dt.date(year, a, 1), _month_end(year, b)
            return {"start": s.isoformat(), "end": e.isoformat(), "expression": m.group(0)}
    # Single explicit date
    for m in _SINGLE_DATE.finditer(t):
        if _HAO_NOUN.match(t, m.end() - 1) or (m.group(3) and _UNIT_AFTER.match(t, m.end()) and not t[m.end() - 1] in "日号"):
            continue
        try:
            if m.group(4):
                d = dt.date(int(m.group(4)), int(m.group(5)), int(m.group(6)))
            else:
                d = dt.date(int(m.group(1) or today.year), int(m.group(2)), int(m.group(3)))
        except ValueError:
            continue
        # "11月1号到现在 / 11月1日至今 / 11月1号以来 / 从11月1号开始": open-ended, runs to today.
        open_end = re.match(r"\s*(?:(?:一直)?(?:到|至|截至|截止)(?:现在|目前|今天|今日|此刻|当前|如今|今)|至今|迄今|以来|以后|之后|开始|起)", t[m.end():])
        if d <= today and open_end:
            return {"start": d.isoformat(), "end": today.isoformat(), "expression": t[m.start():m.end() + open_end.end()]}
        return {"start": d.isoformat(), "end": d.isoformat(), "expression": m.group(0)}
    # Single month: 10月份 / 10月的 (avoid matching "10月15日" handled above)
    for m in _SINGLE_MONTH.finditer(t):
        if _DURATION_PREFIX.search(t[max(0, m.start() - 6):m.start()]):
            continue
        mo = _num(m.group(2)) or 0
        if 1 <= mo <= 12:
            year = int(m.group(1)) if m.group(1) else (today.year if mo <= today.month else today.year - 1)
            return {"start": dt.date(year, mo, 1).isoformat(), "end": _month_end(year, mo).isoformat(), "expression": m.group(0)}

    rel = [
        (r"今天|今日(?!头条|报|新闻)", lambda: (today, today)),
        (r"昨天|昨日", lambda: (today - dt.timedelta(days=1),) * 2),
        (r"前天", lambda: (today - dt.timedelta(days=2),) * 2),
        (r"本周|这周|这一周|这个星期|本星期", lambda: (today - dt.timedelta(days=today.weekday()), today)),
        (r"上周(?!期)|上一周|上个星期|上星期", lambda: (today - dt.timedelta(days=today.weekday() + 7), today - dt.timedelta(days=today.weekday() + 1))),
        (r"本月|这个月|这月", lambda: (today.replace(day=1), today)),
        (r"上个月|上月(?!球)", lambda: ((today.replace(day=1) - dt.timedelta(days=1)).replace(day=1), today.replace(day=1) - dt.timedelta(days=1))),
        (r"今年|本年", lambda: (dt.date(today.year, 1, 1), today)),
        (r"去年", lambda: (dt.date(today.year - 1, 1, 1), dt.date(today.year - 1, 12, 31))),
    ]
    m = re.search(r"(?:最近|近|过去|最新)\s*(\d+|[一两二三四五六七八九十]|半)\s*(?:个)?\s*(天|日|周|星期|礼拜|月)", t)
    if not m:
        # "3 个月的/3 天内"：必须带"的/内/以来/里"，且不是"用了/花了/每/第…"这类时长说法
        for pattern in (r"(?<![\d.])(\d+|[一两二三四五六七八九十]|半)\s*个\s*(月|星期|礼拜)(?:的|内|以来|里|之内)",
                        r"(?<![\d.])(\d+|[一两二三四五六七八九十])\s*(天|周)(?:的|内|以来|里|之内)"):
            for cand in re.finditer(pattern, t):
                if not _DURATION_ONLY_PREFIX.search(t[max(0, cand.start() - 6):cand.start()]):
                    m = cand
                    break
            if m:
                break
    if m:
        n = _num(m.group(1))
        unit = m.group(2)
        days = (n or 0) * (1 if unit in "天日" else 7 if unit in ("周", "星期", "礼拜") else 30)
        if m.group(1) == "半" and unit == "月":
            days = 15
        if days > 0:
            return {"start": (today - dt.timedelta(days=days - 1)).isoformat(), "end": today.isoformat(), "expression": m.group(0)}
    for pattern, fn in rel:
        mm = re.search(pattern, t)
        if mm:
            s, e = fn()
            return {"start": s.isoformat(), "end": e.isoformat(), "expression": mm.group(0)}
    if re.search(r"最近(?!邻|似|点|公里|距离|路径|的(?:一[个家条]|那[个家]|地铁|车站|医院|餐|店|加油站))|近期|这段时间|这阵子", t):
        return {"start": (today - dt.timedelta(days=13)).isoformat(), "end": today.isoformat(), "expression": "最近（默认 14 天）"}
    return None


# ---- 被转述内容（工具输出、他人转述、粘贴）不当用户意图 ----
# 这些包装标签说明里面的文字不是用户本轮亲手写的：子智能体回传、后台任务通知、终端输出、粘贴内容、宿主注入。
# cross-session-message（用户另一会话发来的话）不在此列：拿不准时按用户原话对待。
_QUOTED_TAGS = ("agent-message", "task-notification", "side-sessions-event", "pasted_content", "bash-input", "bash-stdout",
                "bash-stderr", "local-command-stdout", "local-command-stderr", "local-command-caveat", "function_results",
                "tool_result", "tool-result", "system-reminder")
_QUOTED_BLOCK = re.compile(
    r"<(?P<tag>" + "|".join(re.escape(t) for t in _QUOTED_TAGS) + r")\b[^>]*>[\s\S]*?(?:</(?P=tag)\b[^>]*>|\Z)")
_LONG_FENCE = re.compile(r"(```|~~~)[\s\S]{300,}?\1")
_SUBAGENT_MARK = re.compile(r"\[Subagent hand-back\]|This is the final report of a subagent")


def split_quoted(text: str) -> tuple[str, list[str]]:
    """把提问切成 (用户原话, 被转述内容的类别列表)。只认带来源标记的包装块与长围栏代码块；
    认不准的一律留在用户原话里。"""
    t = str(text or "")
    kinds: list[str] = []

    def drop(m):
        tag = m.groupdict().get("tag")
        kinds.append(tag or "fenced_block")
        return " "

    out = _QUOTED_BLOCK.sub(drop, t)
    out = _LONG_FENCE.sub(drop, out)
    if _SUBAGENT_MARK.search(t) and not kinds:
        kinds.append("subagent_report")
    return " ".join(out.split()), kinds


def _detect(t: str, now: dt.datetime | None) -> dict[str, Any] | None:
    inventory = bool(INVENTORY.search(t))
    history = bool(HISTORY.search(t))
    locator = bool(LOCATOR.search(t))
    window = resolve_window(t, now)
    if not ((window and (inventory or history)) or (inventory and history) or locator):
        return None
    return {
        "route": "exhaustive",
        "window": window,
        "inventory": inventory,
        "locator": locator,
        "time_zone": "Asia/Shanghai",
    }


def detect(text: str, now: dt.datetime | None = None) -> dict[str, Any] | None:
    """Return a coverage contract when the prompt needs complete retrieval.

    契约里 strength="strong"：触发文字来自用户原话，按"必须"级路由；
    strength="weak"：触发文字只出现在被转述内容里（子智能体报告、粘贴、工具输出），只给弱提示。"""
    t = " ".join(str(text or "").split())
    if not t:
        return None
    own, kinds = split_quoted(t)
    contract = _detect(own, now) if own else None
    if contract:
        contract["strength"] = "strong"
        if kinds:
            contract["quoted_kinds"] = kinds
        return contract
    if not kinds:
        return None
    weak = _detect(t, now)
    if not weak:
        return None
    weak.update(strength="weak", quoted_kinds=kinds)
    return weak


def weak_hint(contract: dict[str, Any]) -> str:
    w = contract.get("window") or {}
    where = f"（解析为 {w['start']} 至 {w['end']}）" if w else ""
    return ("提示：本轮提问里被转述的内容（" + "、".join(contract.get("quoted_kinds") or ["转述内容"])
            + "）提到了时间段或盘点字样" + where
            + "，这不是用户本轮的要求，不要据此强制穷举；用户本人若确实要盘点某个时间段，会在自己的话里说。")


def instruction(contract: dict[str, Any]) -> str:
    w = contract.get("window") or {}
    args = {"group_by": "project"}
    if contract.get("locator"):
        # Locating a past conversation: list every matching session, not the best match.
        args = {"group_by": "session", "keywords": ["<对象名>", "<别名>"], "sections": ["work_ledger", "summaries"], "group_limit": 40}
        if w:
            args.update({"start_date": w["start"], "end_date": w["end"]})
    elif w:
        # A time-window inventory reads best as one titled row per session.
        args = {"group_by": "session", "start_date": w["start"], "end_date": w["end"], "group_limit": 60}
    # Page size defaults to 10 server-side; without these, an inventory over a month
    # takes hundreds of calls (a Doubao run made 411, ~36 min). Ask for big pages up front.
    args.update({"limit": 200, "max_output_chars": 60000})
    import json
    window_text = (f"时间段“{w['expression']}”按北京时间解析为 {w['start']} 至 {w['end']}。" if w else "")
    return (
        "这是需要查全的时间段/盘点类问题：必须先调用 ep_exhaustive_search（建议参数 "
        + json.dumps(args, ensure_ascii=False)
        + "，可再按 host、week 或 project 分组），以 total_matched 与 groups 作为覆盖范围；items 不够时按 next_offset 翻页，或用 sections 只取需要的分区。注意 limit 默认只有 10 条/页，必须像上面这样传 limit=200 和 max_output_chars=60000，一页最多拿 200 条，不要按默认值逐页翻（上千条会变成几百次调用）；盘点只需标题时用 group_by=session，不要拉全部 items。"
        + window_text
        + ("这是定位历史会话的问题：答案可能分布在多个宿主、多个会话里，把所有命中的会话按时间列出（宿主、日期、标题），不要只给语义最相近的一个；"
           if contract.get("locator") else "")
        + ("" if w else "没有时间段时，把问题里的对象名、客户名、项目名及其别名作为 keywords 传入。")
        + "之后再用 user_recall/user_research 补细节，用 read_source 核对关键原文。user_recall/user_research 是语义 Top-K，不能单独作为“已查全”的依据；回答时写明覆盖的宿主、总数和未读页。"
    )
