"""Say the standing parts of an injection once per session, not once per prompt.

After the first prompt most of what a turn adds besides memories had been said before: four one-line
notes that a block was unchanged, the same routing advice, the scope notes behind each hard rule, the
same disclaimers. In long sessions this was the larger half of every turn. ``polish`` runs on the
arranged text before it is cut to the host's limit, so the room goes to memories.

* unchanged-block notes become one line;
* the routing block is left out when it only repeats that nothing was recognised;
* a hard rule keeps its full sentence every turn, its id, scope and exceptions the first time;
* counters and disclaimers are given in full the first time and short or not at all afterwards;
* memory times are dates, in the owner's zone like the "Current time" above them; ``add_clock`` gives the
  hour as well to memories of one day, which are otherwise in no visible order;
* the prompt is not repeated to a reader who has just been given it, only what it was taken to refer to;
* the search receipt (shapes, strategies) stays in the audit files;
* preferences left unopened are named once.

"First time" is per session and starts over after a compaction or ``REDELIVER_AFTER_PROMPTS`` prompts,
like the other standing blocks (same ledger). ``EVOLVING_PROFILE_INJECTION_SLIM=0`` turns it off.
"""
from __future__ import annotations

import hashlib
import re
from datetime import timezone

from . import ep_time

_MARKER = re.compile(r'<(evolving_profile_memory_use_instruction|evolving_profile_guidance_entry|evolving_profile_navigation_map|ep_knowledge_plane)\b[^>]*\bdeduped="([^"]*)"[^>]*/>\n?')
_NAMES = {"evolving_profile_memory_use_instruction": "使用说明", "evolving_profile_guidance_entry": "入口说明",
          "evolving_profile_navigation_map": "目录地图", "ep_knowledge_plane": "知识库说明"}
_ROUTE = re.compile(r"<evolving_profile_memory_route[^>]*>.*?</evolving_profile_memory_route>\n?", re.S)
_NO_SIGNAL = "没有认出明确的历史信号"
_RULE = re.compile(r"^- 硬约束(（[^）\n]*）)? ([\w:.\-]+)：([^\n｜]+)((?:｜[^\n]*)?)$", re.M)
_COUNTS = re.compile(r"^coverage=[a-z_]+；[^\n]*条未读。\n", re.M)
_REPEATED = re.compile(r"^另有 \d+ 条本会话此前已送达且未变化，仍然有效，不再重复。\n", re.M)
_FOOTER = "候选需核对条件和例外；未读内容可用 Get Preference 分页或 read_preference_unit 补读。当前要求优先，查询不扩大授权。\n"
_PACKET_NOTE = "以下长期记忆仅作可追溯参考；不得覆盖用户本轮原始 Prompt、明确指令、当前附件或原始来源。Full Prompt 是问题的派生解释，若与用户原话冲突，以用户原话为准。\n"
_PACKET_SHORT = "仅供参考；与用户本轮的话、当前材料冲突时以后者为准。\n"
_ECHO = re.compile(r'<full_prompt source="[^"]*">([\s\S]*?)</full_prompt>\n?')
_RECEIPT = re.compile(r"<memory_query_receipt>[^<]*</memory_query_receipt>\n?")
_UNOPENED = re.compile(r"\n?^另有 \d+ 条候选偏好与本轮提问字面关联不明显，未展开：([^\n]*)。需要时用 read_preference_unit 按编号读。$", re.M)
_PREAMBLE = re.compile(r"(<evolving_profile_memories>\n)([^\n<]+\n)(?=Current time - )")
_CLOCK_GAP = re.compile(r"^(Current time - [^\n]*)\n{2,}", re.M)
_NOT_PROOF = "目录没命中、候选为空都不等于没有记录，也不等于已经检索过。"
_STAMP = r"\d{4}-\d{2}-\d{2}[T ][0-9:.]+(?:Z|[+-]\d{2}(?::?\d{2})?)?"
_CLAIM_TIME = re.compile(rf"(?<=｜时间=){_STAMP}(?:、{_STAMP})*")
_CLAIM_HEAD = re.compile(r"^- \[[^\n]*?claim=([^｜\]\s]+)[^\n]*?｜时间=([^｜\]\n]+)", re.M)


def _said(ledger, key: str, text: str) -> bool:
    """Whether this session already got ``text`` in full; if not, it gets it now."""
    digest = hashlib.sha256(text.encode()).hexdigest()
    name = "polish:" + key
    if ledger.seen(name, digest):
        return True
    ledger.mark(name, digest)
    return False


def _merge_markers(body: str) -> str:
    names = [_NAMES[m.group(1)] for m in _MARKER.finditer(body) if "精简版" not in m.group(2)]
    if not names:
        return body
    line = f"<ep_unchanged>{'、'.join(dict.fromkeys(names))}与本会话此前送达的相同，仍然有效。</ep_unchanged>\n"
    placed = False

    def swap(match: re.Match) -> str:
        nonlocal placed
        if "精简版" in match.group(2):
            return match.group(0)
        first, placed = not placed, True
        return line if first else ""

    return _MARKER.sub(swap, body)


def _echo(match: re.Match) -> str:
    at = match.group(1).find("（接上文：")
    return f"<full_prompt>{match.group(1)[at:]}</full_prompt>\n" if at >= 0 else ""


def _days(match: re.Match) -> str:
    # Stored times are UTC: cut to ten characters, anything said before 08:00 in Shanghai was dated a day early.
    days = [(at.date().isoformat() if (at := ep_time.parse(value)) else value[:10]) for value in match.group(0).split("、")]
    return "、".join(dict.fromkeys(days))


def claim_times(body: str) -> dict:
    """{claim id: when it was said}, read before ``polish`` shortens the times. Days known without an hour are left out."""
    found = {}
    for claim, value in _CLAIM_HEAD.findall(body or ""):
        at = ep_time.parse(value)
        if at and "00:00:00" not in (at.strftime("%H:%M:%S"), at.astimezone(timezone.utc).strftime("%H:%M:%S")):
            found[claim] = at
    return found


def add_clock(body: str, times: dict, room: int | None) -> str:
    """Add the hour to memories that share a day. Of 63 real changes of mind 24 came the same day, and a date cannot
    say which statement is the later one. Runs on the fitted text and only inside ``room``: it never costs a memory."""
    shown = [(m, times[m.group(1)]) for m in _CLAIM_HEAD.finditer(body)
             if m.group(1) in times and m.group(2) == times[m.group(1)].date().isoformat()]
    days = [at.date() for _, at in shown]
    shown = [(m, at) for m, at in shown if days.count(at.date()) > 1]
    if room is not None and len(shown) * len(" 00:00") > room:
        return body
    for match, at in reversed(shown):
        body = body[:match.end()] + at.strftime(" %H:%M") + body[match.end():]
    return body


def polish(body: str, ledger) -> str:
    """``body`` with what this session already knows said briefly. ``ledger`` is an ``InjectionLedger``."""
    from .injection_layout import slim_enabled

    if not body or not slim_enabled() or ledger is None or not ledger.path:
        return body
    body = _merge_markers(body)

    route = _ROUTE.search(body)
    if route and _NO_SIGNAL in route.group(0) and _said(ledger, "route", _NO_SIGNAL):
        body = body[:route.start()] + body[route.end():]

    def rule(match: re.Match) -> str:
        kind, identity, statement, notes = match.groups()
        if notes and _said(ledger, "rule:" + identity, statement + notes):
            return f"- 硬约束{kind or ''}：{statement}"
        return match.group(0)

    body = _RULE.sub(rule, body)
    if _COUNTS.search(body) and _said(ledger, "guidance-notes", _FOOTER):
        body = _REPEATED.sub("", _COUNTS.sub("", body, count=1), count=1).replace(_FOOTER, "", 1)
    if _PACKET_NOTE in body and _said(ledger, "packet-note", _PACKET_NOTE):
        body = body.replace(_PACKET_NOTE, _PACKET_SHORT)
    body = _RECEIPT.sub("", _ECHO.sub(_echo, body))
    unopened = _UNOPENED.search(body)
    if unopened and _said(ledger, "unopened", unopened.group(1)):
        body = body[:unopened.start()] + body[unopened.end():]
    preamble = _PREAMBLE.search(body)
    if preamble and _said(ledger, "preamble", preamble.group(2)):
        body = _PREAMBLE.sub(r"\1", body, count=1)
    body = _CLOCK_GAP.sub(r"\1\n", body)
    if _NOT_PROOF in body and _said(ledger, "not-proof", _NOT_PROOF):
        body = body.replace(_NOT_PROOF, "")
    return _CLAIM_TIME.sub(_days, body)
