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
import os
import re
from typing import Any
from .quiet_failures import note as _note_quiet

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
_SINGLE_MONTH = re.compile(r"(?<![\d.\-/A-Za-z])(?:(\d{4})年|(去年|今年|前年))?(\d{1,2}|十一|十二|[一二三四五六七八九十])月(?:份|里|的|内|中(?!旬)|(?=做|干|聊|写|改|都|有|整|，|,|$))")
# 12月上旬 / 去年11月下旬 / 本月中旬 / 上个月下旬
_TEN_DAYS = re.compile(r"(?<![\d.\-/A-Za-z])(?:(?:(\d{4})年|(去年|今年|前年))?(\d{1,2}|十一|十二|[一二三四五六七八九十])月(?:份)?(?:的)?|(这个月|本月|上个月|上月)(?:的)?)\s*(上旬|中旬|下旬|月初|初|月底|底|末)")
_RELATIVE_DAY = {"大前天": 3, "前天": 2, "前晚": 2, "昨天": 1, "昨日": 1, "昨晚": 1, "昨夜": 1, "今天": 0, "今日": 0, "今晚": 0, "今早": 0}
_DAY_WORD = r"大前天|前天|前晚|昨天|昨日|昨晚|昨夜|今天|今晚|今早|今日(?!头条|报|新闻)"
_DAY_PAIR = re.compile(rf"({_DAY_WORD})\s*(?:和|、|跟|到|至|以及|与|，|,)?\s*({_DAY_WORD})")
_WEEK_DAY = re.compile(r"(上上个?|上个?|这个?|本)\s*(?:周|星期|礼拜)\s*([一二三四五六日天])(?![个期周年月])")
_YEAR_WORD = {"去年": -1, "今年": 0, "前年": -2, None: 0}


def _month_year(today: dt.date, month: int, year: str | None, word: str | None) -> int:
    if year:
        return int(year)
    if word:
        return today.year + _YEAR_WORD[word]
    return today.year if month <= today.month else today.year - 1


def _ten_days(t: str, today: dt.date) -> dict[str, Any] | None:
    for m in _TEN_DAYS.finditer(t):
        if m.group(4):
            first = today.replace(day=1)
            if m.group(4) in ("上个月", "上月"):
                first = (first - dt.timedelta(days=1)).replace(day=1)
        else:
            month = _num(m.group(3)) or 0
            if not 1 <= month <= 12:
                continue
            first = dt.date(_month_year(today, month, m.group(1), m.group(2)), month, 1)
        last = _month_end(first.year, first.month)
        start, end = {"上旬": (1, 10), "初": (1, 10), "月初": (1, 10), "中旬": (11, 20)}.get(m.group(5), (21, last.day))
        return {"start": first.replace(day=start).isoformat(), "end": first.replace(day=end).isoformat(), "expression": m.group(0)}
    return None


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
    found = _ten_days(t, today)
    if found:
        return found
    # Single month: 10月份 / 10月的 (avoid matching "10月15日" handled above)
    for m in _SINGLE_MONTH.finditer(t):
        if _DURATION_PREFIX.search(t[max(0, m.start() - 6):m.start()]):
            continue
        mo = _num(m.group(3)) or 0
        if 1 <= mo <= 12:
            year = _month_year(today, mo, m.group(1), m.group(2))
            return {"start": dt.date(year, mo, 1).isoformat(), "end": _month_end(year, mo).isoformat(), "expression": m.group(0)}

    monday = today - dt.timedelta(days=today.weekday())
    m = _DAY_PAIR.search(t)
    if m:
        back = [_RELATIVE_DAY[w] for w in m.groups()]
        return {"start": (today - dt.timedelta(days=max(back))).isoformat(),
                "end": (today - dt.timedelta(days=min(back))).isoformat(), "expression": m.group(0)}
    m = _WEEK_DAY.search(t)
    if m:
        weeks = 2 if m.group(1).startswith("上上") else 1 if m.group(1).startswith("上") else 0
        day = monday + dt.timedelta(days="一二三四五六日".index(m.group(2).replace("天", "日")) - 7 * weeks)
        if day <= today:
            return {"start": day.isoformat(), "end": day.isoformat(), "expression": m.group(0)}

    rel = [
        (r"大前天", lambda: (today - dt.timedelta(days=3),) * 2),
        (r"昨晚|昨夜", lambda: (today - dt.timedelta(days=1),) * 2),
        (r"前晚", lambda: (today - dt.timedelta(days=2),) * 2),
        (r"上上周|上上个?(?:星期|礼拜)", lambda: (monday - dt.timedelta(days=14), monday - dt.timedelta(days=8))),
        (r"今天|今日(?!头条|报|新闻)", lambda: (today, today)),
        (r"昨天|昨日", lambda: (today - dt.timedelta(days=1),) * 2),
        (r"前天", lambda: (today - dt.timedelta(days=2),) * 2),
        (r"本周|这周|这一周|这个星期|本星期", lambda: (today - dt.timedelta(days=today.weekday()), today)),
        (r"上周(?!期)|上一周|上个星期|上星期", lambda: (today - dt.timedelta(days=today.weekday() + 7), today - dt.timedelta(days=today.weekday() + 1))),
        (r"本月|这个月|这月", lambda: (today.replace(day=1), today)),
        (r"上上个?月", lambda: ((today.replace(day=1) - dt.timedelta(days=32)).replace(day=1), (today.replace(day=1) - dt.timedelta(days=1)).replace(day=1) - dt.timedelta(days=1))),
        (r"上个月|上月(?!球)", lambda: ((today.replace(day=1) - dt.timedelta(days=1)).replace(day=1), today.replace(day=1) - dt.timedelta(days=1))),
        (r"前年", lambda: (dt.date(today.year - 2, 1, 1), dt.date(today.year - 2, 12, 31))),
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
    half = re.search(r"(?:最近|近|过去|这)?半年(?:来|内|里|以来|之内)|(?:最近|近|过去|这)半年", t)
    if half and not m:
        return {"start": (today - dt.timedelta(days=182)).isoformat(), "end": today.isoformat(), "expression": half.group(0)}
    few = re.search(r"(?:最近|近|过去)?这?(?:两三|两|几)天(?!后|前|就|内能|时间)", t)
    if few and not m and re.search(r"最近|近|过去|这", few.group(0)):
        days = 3 if "三" in few.group(0) else 2 if "两" in few.group(0) else 7
        return {"start": (today - dt.timedelta(days=days)).isoformat(), "end": today.isoformat(), "expression": few.group(0)}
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
                "tool_result", "tool-result", "system-reminder", "uploaded_files")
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


# ---- 强路由门槛（"必须穷举检索"只给真正的盘点或时间段查全类提问）----
# 旧门槛"盘点词 + 历史词（做/工作/项目…）"会把"把所有项目改一下""全部做完吧"这类做事指令也判成盘点，
# 回放近 30 天真实提问约 5/6 是误判。新门槛要求同一句里有"盘点/枚举"与"过往活动"两个成分，
# 或"时间段 + 盘点动词 + 对象"，或会话定位问法；其余降为弱提示（建议而非必须）。
STRICT_ENV = "EVOLVING_PROFILE_COVERAGE_STRICT"
_SENT_SPLIT = re.compile(r"[。！？!?；;]+")
# 过往活动：问"做过/聊过什么"
_PAST_ACT = re.compile(r"做过|做了|干了|干过|聊过|聊了|谈过|讨论过|处理过|开发过|完成过|写过|提过|做的(?:事|工作|东西)|干的(?:事|活)")
_PAST_STATE = re.compile(r"工作内容|工作情况|进展|使用情况")
# 枚举/盘点成分
_ENUM = re.compile(r"哪些|哪几|什么|多少|一共|总共|共有|列出|罗列|列一下|列个|汇总|盘点|梳理|复盘|回顾|统计|清单|明细|全部|所有|全量|查全|找全|时间线|周报|月报|日报|都")
_ENUM_COLL = re.compile(r"哪些|哪几|多少|一共|总共|列出|罗列|列一下|列个|清单|明细|全部|所有|全量|查全|找全|时间线")
_ENUM_SET = re.compile(r"哪些|多少|清单|明细|名单")
_ENUM_VERB = re.compile(r"(?:梳理|盘点|汇总|复盘|回顾|统计(?!学院|学|局|表|数据|口径|方法)|列出|罗列|列一下|列个|总结|盘一下|查全|找全)(?![出了过好完的])")
_RECORD_OBJ = re.compile(r"工作|项目|会话|对话|session|聊天|记录|客户|任务|事情|进展|内容|做的|干的")
# 本机记忆/历史语境
_MEM_CUE = re.compile(r"EP|记忆|之前|以前|过去|历史|曾经|最近|这段时间|session|会话|对话|客户|(?<![A-Za-z])ep(?![A-Za-z])")
_MEM_STRONG = re.compile(r"EP|记忆|历史|session|会话|对话")
# 问数量：一共多少个会话/项目/客户
_COUNT_Q = re.compile(r"(?:一共|总共|共有?|有)(?:多少|几)(?:个|次|场|条|位|家)?(?:会话|对话|session|项目|客户|聊天|任务)")
# 盘点会话：所有/全部/哪些 会话
_SESSION_ENUM = re.compile(r"(?:所有|全部|哪些)(?:的)?\s*(?:会话|对话|session|Session|聊天)")
# 直接向记忆要全集："把EP里所有的车牌号和信息发过来"
_EP_NEAR = re.compile(r"(?:EP|(?<!无)记忆)(?:系统|知识库)?(?:里面|当中|里|中|种)")
_ALL_OF = re.compile(r"(?:所有|全部|全量)(?:的)?[^，。,；;]{0,6}?(?:信息|记录|内容|客户|项目|会话|对话|数据|资料|号码|清单|名单)|列出|罗列|汇总|查全|找全")
_ASK_AGENT = re.compile(r"[你它他]")


_LOCATOR_STRICT = re.compile(
    r"(哪个|哪一个|哪次|哪些|哪条)(对话|会话|聊天|窗口|线程|thread|session|Session)"
    r"|在哪(个|一个)?(对话|会话|窗口|宿主|agent|Agent)"
    r"|(之前|以前|上次)[^。？?!！\n]{0,16}(在哪|放哪|放在哪|存哪|存在哪)"
    r"|(什么时候|哪天)[^。？?!！\n]{0,8}(聊|做|说|讨论|提|写|改)过")


def _bare_duration(window: dict[str, Any] | None) -> bool:
    """"项目 7 天的待办"里的"7 天"是时长，不是要盘点的时间段；带最近/近/过去/本/上等锚点的不算。"""
    expr = str((window or {}).get("expression") or "")
    return bool(re.fullmatch(r"\s*(?:\d+|[一两二三四五六七八九十半])\s*(?:个)?\s*(?:天|日|周|星期|礼拜|月)\s*(?:的|内|以来|里|之内)?\s*", expr))


def _near(a: re.Pattern, b: re.Pattern, s: str, gap: int = 40) -> bool:
    for ma in a.finditer(s):
        for mb in b.finditer(s):
            if min(abs(ma.start() - mb.end()), abs(mb.start() - ma.end())) <= gap or (ma.start() < mb.end() and mb.start() < ma.end()):
                return True
    return False


def _strict_reason(t: str, now: dt.datetime | None) -> tuple[str, dict[str, Any] | None] | None:
    """返回 (命中类别, 时间窗口)；不满足强路由门槛返回 None。"""
    if _LOCATOR_STRICT.search(t):
        return "locator", resolve_window(t, now)
    for sentence in (x for x in _SENT_SPLIT.split(t) if x.strip()):
        window = resolve_window(sentence, now)
        has_cue = bool(_MEM_CUE.search(sentence))
        if _COUNT_Q.search(sentence) and (has_cue or window):
            return "count", window
        if _near(_EP_NEAR, _ALL_OF, sentence, gap=8):
            return "ep_all", window
        if _SESSION_ENUM.search(sentence) and (window or _MEM_STRONG.search(sentence)):
            return "sessions", window
        if window and _near(_ENUM_VERB, _RECORD_OBJ, sentence):
            return "window_inventory", window
        if window and not _bare_duration(window) and _near(_ENUM_SET, _RECORD_OBJ, sentence, gap=12):
            return "window_collection", window
        if window and not _bare_duration(window) and len(sentence.strip()) <= 30 and _ENUM_VERB.search(sentence):
            return "window_verb", window
        if window and _near(_ENUM, _PAST_STATE, sentence):
            return "window_state", window
        if _near(_ENUM, _PAST_ACT, sentence):
            # "你做了什么/它做了哪些"问的是 Agent 本轮的动作，不是用户的历史
            asks_agent = any(_ASK_AGENT.search(sentence[max(0, m.start() - 6):m.start()]) for m in _PAST_ACT.finditer(sentence))
            if window or _MEM_STRONG.search(sentence) or (has_cue and not asks_agent):
                return "past_activity", window
            # 没有时间窗口和记忆语境时，只有"集合型"枚举词（哪些/列出/全部…）才算；"什么/都"太泛
            if not asks_agent and _near(_ENUM_COLL, _PAST_ACT, sentence):
                return "past_activity", window
    return None


def _detect_loose(t: str, now: dt.datetime | None) -> dict[str, Any] | None:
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


def strict_enabled() -> bool:
    return str(os.environ.get(STRICT_ENV, "1")).strip().casefold() not in {"0", "off", "false", "no"}


def _fire(mechanism_id, changed=None, **kw):
    """触发计数（见 mechanism_fires）；拿不到模块就什么都不做。"""
    try:
        from lib.mechanism_fires import fire
        fire(mechanism_id, changed, **kw)
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("coverage_intent._fire", quiet_exc)


def _detect(t: str, now: dt.datetime | None) -> dict[str, Any] | None:
    loose = _detect_loose(t, now)
    if not strict_enabled():
        return loose
    hit = _strict_reason(t, now)
    if hit:
        kind, window = hit
        contract = loose or {"route": "exhaustive", "window": None, "inventory": bool(INVENTORY.search(t)),
                             "locator": bool(LOCATOR.search(t)), "time_zone": "Asia/Shanghai"}
        contract["strict_kind"] = kind
        if window and not contract.get("window"):
            contract["window"] = window
        _fire("coverage_route_strict", not loose)
        return contract
    if loose:  # 只有旧门槛命中、新门槛不命中的才是这道收紧真正改变的
        _fire("coverage_route_strict", True)
    # 旧门槛命中、新门槛不命中：降为弱提示（建议而非必须）
    return dict(loose, strength="weak", weak_source="loose") if loose else None


def detect(text: str, now: dt.datetime | None = None) -> dict[str, Any] | None:
    """Return a coverage contract when the prompt needs complete retrieval.

    契约里 strength="strong"：用户原话里满足盘点/时间段查全门槛，按"必须"级路由；
    strength="weak"：只给弱提示——(a) 触发文字只出现在被转述内容里（子智能体报告、粘贴、工具输出），
    或 (b) 用户原话里有盘点字样但不满足强门槛（weak_source="loose"）。"""
    t = " ".join(str(text or "").split())
    if not t:
        return None
    own, kinds = split_quoted(t)
    contract = _detect(own, now) if own else None
    if contract and contract.get("strength") != "weak":
        contract["strength"] = "strong"
        if kinds:
            contract["quoted_kinds"] = kinds
        return contract
    if contract:  # 用户原话里只达到弱门槛
        if kinds:
            contract["quoted_kinds"] = kinds
        return contract
    if not kinds:
        return None
    weak = _detect_loose(t, now)
    if not weak:
        return None
    weak.update(strength="weak", quoted_kinds=kinds)
    return weak


def weak_hint(contract: dict[str, Any]) -> str:
    w = contract.get("window") or {}
    where = f"（解析为 {w['start']} 至 {w['end']}）" if w else ""
    if contract.get("weak_source") == "loose":
        # 用户原话里有盘点字样但不像在问过往全集：只建议，不要求
        return ("提示：提问里有时间段或盘点字样" + where + "；要查全可先用 ep_exhaustive_search 看总数，再 user_recall 补细节。")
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
        args = {"group_by": "session", "start_date": w["start"], "end_date": w["end"], "group_limit": 100}
    # Page size defaults to 10 server-side; without these, an inventory over a month
    # takes hundreds of calls (a Doubao run made 411, ~36 min). Ask for big pages up front.
    args.update({"limit": 200, "max_output_chars": 60000})
    import json
    window_text = (f"时间段“{w['expression']}”按北京时间解析为 {w['start']} 至 {w['end']}。" if w else "")
    return (
        "这是需要查全的时间段/盘点类问题：必须先调用 ep_exhaustive_search（建议参数 "
        + json.dumps(args, ensure_ascii=False)
        + "，可再按 host、week 或 project 分组），以 total_matched 与 groups 作为覆盖范围；分组没列完（groups_truncated=true）时必须用 next_group_offset 继续取，直到列完，否则较早的日期会整段缺失；items 不够时按 next_offset 翻页，或用 sections 只取需要的分区。注意 limit 默认只有 10 条/页，必须像上面这样传 limit=200 和 max_output_chars=60000，一页最多拿 200 条，不要按默认值逐页翻（上千条会变成几百次调用）；盘点只需标题时用 group_by=session，不要拉全部 items。"
        + window_text
        + ("这是定位历史会话的问题：答案可能分布在多个宿主、多个会话里，把所有命中的会话按时间列出（宿主、日期、标题），不要只给语义最相近的一个；"
           if contract.get("locator") else "")
        + ("" if w else "没有时间段时，把问题里的对象名、客户名、项目名及其别名作为 keywords 传入。")
        + "之后再用 user_recall/user_research 补细节，用 read_source 核对关键原文。user_recall/user_research 是语义 Top-K，不能单独作为“已查全”的依据；回答时写明覆盖的宿主、总数和未读页。"
    )
