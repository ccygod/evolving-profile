"""Detect prompts that need complete (exhaustive) coverage instead of Top-K recall.

Semantic recall/research return a bounded candidate set, so a question such as
"梳理我这个月的工作" answered from them silently looks complete while it is not.
This module recognises time-window and inventory questions, with the dates they mean
(lib/time_phrases.py) in the user's time zone (Asia/Shanghai), so the hook can route
the Agent to ``ep_exhaustive_search`` first.

Pure functions, no I/O; safe to call on every prompt.
"""
from __future__ import annotations

import datetime as dt
import os
import re
from typing import Any
from . import time_phrases
from .quiet_failures import note as _note_quiet

TZ = dt.timezone(dt.timedelta(hours=8), "Asia/Shanghai")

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


def resolve_window(text: str, now: dt.datetime | None = None) -> dict[str, Any] | None:
    """The past days the question asks about as {start, end, expression}, both ends included, or None.

    lib/time_phrases.py decides what the words mean. An inventory lists what already happened, so a period that
    is still running ends today and a relative time ahead of us (明天, 下周) is no window here.
    """
    now = (now or dt.datetime.now(TZ)).astimezone(TZ)
    today = now.date()
    found = time_phrases.window(text or "", now, direction="past")
    if found is None or (found.first > today and found.relative):
        return None
    last = today if found.first <= today < found.last else found.last
    said = "最近（默认 14 天）" if found.vague else (text or "")[found.start:found.end].strip()
    return {"start": found.first.isoformat(), "end": last.isoformat(), "expression": said}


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
