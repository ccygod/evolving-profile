"""Say the standing parts of an injection once per session, not once per prompt.

After the first prompt most of what a turn adds besides memories had been said before: four one-line
notes that a block was unchanged, the same routing advice, the scope notes behind each hard rule, the
same disclaimers. In long sessions this was the larger half of every turn. ``polish`` runs on the
arranged text before it is cut to the host's limit, so the room goes to memories.

* unchanged-block notes become one line;
* the routing block is left out when it only repeats that nothing was recognised;
* a hard rule keeps its full sentence every turn, its id, scope and exceptions the first time;
* counters and disclaimers are given in full the first time and short or not at all afterwards;
* memory times are dates.

"First time" is per session and starts over after a compaction or ``REDELIVER_AFTER_PROMPTS`` prompts,
like the other standing blocks (same ledger). ``EVOLVING_PROFILE_INJECTION_SLIM=0`` turns it off.
"""
from __future__ import annotations

import hashlib
import re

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
_CLAIM_TIME = re.compile(r"(｜时间=\d{4}-\d{2}-\d{2})[T ][0-9:.]+(?:Z|[+-]\d{2}:?\d{2})?")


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
    return _CLAIM_TIME.sub(r"\1", body)
