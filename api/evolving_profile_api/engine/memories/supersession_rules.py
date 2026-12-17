"""Deterministic pre-screen and final decision rule for memory supersession (EP 7.0 M2, E1).

Supersession is "the same subject, the same attribute, mutually exclusive values": a project's
total price, a trip's date, a product's current version, a team's head-count. It is NOT a
detail added to an earlier fact, and NOT two events that were each true at their own time
("did A last week, B this week"). Getting this wrong hides a true memory, so the rule is
conservative and explainable:

1. **Pre-screen (here, no model).** Pull typed claims out of the text — only when an attribute
   keyword AND a typed value (money with a unit, a calendar date, a dotted version, a count with
   a unit) are both present, and only when the text holds exactly one value of that type (a text
   that already says "from 45 to 50" describes the change itself). A pair is a candidate when the
   two rows share a non-hub subject entity, carry a claim for the same attribute, and the values
   differ.
2. **Adjudication (model, budget-guarded, see ``supersession_pass``).** The model answers
   supersede / conflict / coexist for the pair.
3. **Authority gate (here).** A model "supersede" is downgraded to "conflict" when the newer
   statement has lower source authority than the older one (an assistant's claim never
   overturns the user's statement) or when it is not actually newer. "Unsure" is a conflict:
   both rows stay visible, each annotated with the other.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .source_authority import AUTHORITY_RANK, may_supersede

# --------------------------------------------------------------------------- attribute slots

#: attribute -> (value kind, keyword alternation). Keywords are matched case-insensitively.
ATTRIBUTE_SLOTS: dict[str, tuple[str, str]] = {
    "price": (
        "money",
        r"总价|总额|总金额|报价|价格|预算|金额|费用|合同额|合同金额|总费用|成本|售价|单价|收费|price|budget|cost|quote|fee",
    ),
    "date": (
        "date",
        r"日期|出发|启程|行程|到达|抵达|返程|回程|航班|入住|截止|(?:会议|上线|发布|交付|验收|开会)(?:时间|日期)|改期|延期到|推迟到|提前到|deadline|departure|arrival|flight|due date|rescheduled",
    ),
    "version": ("version", r"版本|version|release|发版|升级到|升级为"),
    "count": ("count", r"人数|在线|并发|规模|名额|座位|headcount|online users|concurrent|seats"),
}

_MONEY_UNITS = {
    "亿": 1e8,
    "千万": 1e7,
    "百万": 1e6,
    "万": 1e4,
    "w": 1e4,
    "千": 1e3,
    "k": 1e3,
    "元": 1.0,
    "块": 1.0,
    "rmb": 1.0,
    "美元": 1.0,
    "美金": 1.0,
    "usd": 1.0,
}
_MONEY_CURRENCY = {"美元": "usd", "美金": "usd", "usd": "usd", "$": "usd"}
_MONEY_RE = re.compile(
    r"(?P<pre>[¥$])?\s*(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
    r"(?P<unit>亿|千万|百万|万|千|元|块|美元|美金|rmb|usd|(?<=\d)w\b|(?<=\d)k\b)?(?P<unit2>元|美元)?",
    re.IGNORECASE,
)
_DATE_FULL_RE = re.compile(r"(?P<y>20\d{2})\s*[-/.年]\s*(?P<m>\d{1,2})\s*[-/.月]\s*(?P<d>\d{1,2})\s*[日号]?")
_DATE_CN_RE = re.compile(r"(?<!\d)(?P<m>\d{1,2})\s*月\s*(?P<d>\d{1,2})\s*[日号]")
_DATE_MD_RE = re.compile(r"(?<![\d/.])(?P<m>\d{1,2})/(?P<d>\d{1,2})(?![\d/])")
_VERSION_RE = re.compile(r"(?<![\w.])(?:v|V|版本\s*)(?P<ver>\d+(?:\.\d+){1,2})(?![\w.])|(?<![\w.])(?P<ver2>\d+\.\d+\.\d+)(?![\w.])")
_COUNT_RE = re.compile(r"(?P<num>\d+)\s*(?:个人|人|位|名|台|个用户|users?\b|people\b)", re.IGNORECASE)

_KEYWORD_RES = {attr: re.compile(kw, re.IGNORECASE) for attr, (_k, kw) in ATTRIBUTE_SLOTS.items()}


@dataclass(frozen=True)
class Claim:
    attribute: str
    kind: str
    value: str  # normalised, comparable
    raw: str  # the matched span, for the explanation
    #: what the value is *of*, read from its immediate neighbourhood (see :func:`claim_role`):
    #: ``rate`` (per unit), ``bound`` (a limit, not a value), ``total`` / ``sub`` (sum vs. line
    #: item) or ``""`` when nothing marks it. Two claims with different roles are different
    #: attributes even when the keyword matches.
    role: str = ""


def _money_values(text: str) -> list[tuple[str, str, int]]:
    out: list[tuple[str, str, int]] = []
    for m in _MONEY_RE.finditer(text):
        unit = (m.group("unit") or "").lower()
        unit2 = (m.group("unit2") or "").lower()
        pre = m.group("pre") or ""
        if not unit and not unit2 and not pre:
            continue  # a bare number is not a money amount
        try:
            amount = float(m.group("num").replace(",", ""))
        except ValueError:
            continue
        amount *= _MONEY_UNITS.get(unit, 1.0)
        currency = _MONEY_CURRENCY.get(unit2) or _MONEY_CURRENCY.get(unit) or _MONEY_CURRENCY.get(pre) or "cny"
        out.append((f"{currency}:{amount:.2f}", m.group(0).strip(), m.start()))
    return out


def _date_values(text: str) -> list[tuple[str, str, int]]:
    out: list[tuple[str, str, int]] = []
    taken: list[tuple[int, int]] = []
    for m in _DATE_FULL_RE.finditer(text):
        mo, d = int(m.group("m")), int(m.group("d"))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            out.append((f"{int(m.group('y')):04d}-{mo:02d}-{d:02d}", m.group(0).strip(), m.start()))
            taken.append(m.span())
    for rx in (_DATE_CN_RE, _DATE_MD_RE):
        for m in rx.finditer(text):
            if any(a <= m.start() < b for a, b in taken):
                continue
            mo, d = int(m.group("m")), int(m.group("d"))
            if 1 <= mo <= 12 and 1 <= d <= 31:
                out.append((f"--{mo:02d}-{d:02d}", m.group(0).strip(), m.start()))
                taken.append(m.span())
    return out


def _version_values(text: str) -> list[tuple[str, str, int]]:
    out = []
    for m in _VERSION_RE.finditer(text):
        ver = m.group("ver") or m.group("ver2")
        if ver:
            out.append((ver, m.group(0).strip(), m.start()))
    return out


def _count_values(text: str) -> list[tuple[str, str, int]]:
    return [(str(int(m.group("num"))), m.group(0).strip(), m.start()) for m in _COUNT_RE.finditer(text)]


_EXTRACTORS = {"money": _money_values, "date": _date_values, "version": _version_values, "count": _count_values}


#: Retain appends structured annotations (" | When: ...", " | Involving: ...") whose dates and
#: names are not the fact's own attribute values.
_ANNOTATION_RE = re.compile(r"\s\|\s*(?:When|Involving|Where|Who|Why|How)\s*:.*$", re.IGNORECASE | re.DOTALL)
#: A value only counts when it sits this close (characters) to an attribute keyword.
KEYWORD_PROXIMITY = 16


# --------------------------------------------------------------------------- claim roles
#
# Cheap second screen (E3, 2026-12-17). Sampling the bank-wide candidates showed many pairs that
# share a keyword but not an attribute: a unit rate against a total ("1.2万元/人月" vs "合计46万
# 元"), a limit against a value ("不得超过20万元" vs "预算45万元"), a line item against the sum
# ("模块20万元" vs "合计50万元"). Each such pair costs a model call that can only say coexist.
# Only rate and bound are screened (see ``_INCOMPATIBLE_ROLES``); total/sub are recorded on the
# claim for the prompt and for later use.
# The roles are read from a few characters around the value; a claim with no marker has role
# "" and is compatible with everything, so the screen only removes pairs with *opposite*
# markers — when unsure it keeps the pair for the model.

_RATE_AFTER_RE = re.compile(r"^\s*(?:/|每|一)\s*(?:人月|人天|月|年|台|套|个|人|次|小时|天|件|点|节|课时|间)|^\s*/")
_RATE_BEFORE_RE = re.compile(r"(?:单价|单套|人月单价|每(?:人|台|套|月|年|个)?|月费|年费|/)\s*[:：]?\s*$")
_BOUND_AFTER_RE = re.compile(r"^\s*(?:以上|以下|以内|上限|下限|封顶|起步)")
_BOUND_BEFORE_RE = re.compile(
    r"(?:不超过|不得超过|不高于|不低于|不得低于|低于|高于|超过|至少|最多|最高|最低|上限|控制在|少于|大于|小于)\s*[:：]?\s*$"
)
_TOTAL_BEFORE_RE = re.compile(
    r"(?:合计|总计|总额|总价|总投资|总预算|总金额|总费用|总成本|共计|一共|总共|total)\s*(?:为|是|约|调整为|改为|:|：)?\s*$",
    re.IGNORECASE,
)
_SUB_BEFORE_RE = re.compile(r"(?:费|模块|单项|其中|分别|各|子项|明细|小计|首年|次年)\s*(?:为|是|约|:|：)?\s*$")


def claim_role(kind: str, body: str, start: int, end: int) -> str:
    """The role of the value at ``body[start:end]`` (``""`` when nothing marks it)."""
    before = body[max(0, start - 10) : start]
    after = body[end : end + 6]
    if _BOUND_AFTER_RE.search(after) or _BOUND_BEFORE_RE.search(before):
        return "bound"
    if kind == "money":
        if _RATE_AFTER_RE.search(after) or _RATE_BEFORE_RE.search(before):
            return "rate"
        if _TOTAL_BEFORE_RE.search(before):
            return "total"
        if _SUB_BEFORE_RE.search(before):
            return "sub"
    return ""


#: Pairs of roles that are never the same attribute. ``""`` is compatible with everything.
_INCOMPATIBLE_ROLES = {
    frozenset({"rate", ""}): "rate_vs_total",
    frozenset({"rate", "total"}): "rate_vs_total",
    frozenset({"rate", "sub"}): "rate_vs_total",
    frozenset({"bound", ""}): "bound_vs_value",
    frozenset({"bound", "total"}): "bound_vs_value",
    frozenset({"bound", "sub"}): "bound_vs_value",
    frozenset({"bound", "rate"}): "bound_vs_value",
    # total vs. line item is NOT screened: on the real bank most such pairs were two versions of
    # the same budget whose *totals* changed while the extractor caught a line item on one side —
    # rows that do supersede each other. The model sees them.
}


def roles_incompatible(a: "Claim", b: "Claim") -> str | None:
    """Why two claims of the same attribute cannot be about the same value, or None."""
    if a.role == b.role:
        return None
    return _INCOMPATIBLE_ROLES.get(frozenset({a.role, b.role}))


#: Entities that name a conversational role, not a subject: "the user's budget" and "the
#: assistant's version" are not one attribute of one thing. Compared case-insensitively.
GENERIC_SUBJECTS = frozenset(
    {"用户", "助手", "user", "assistant", "agent", "智能体", "我", "你", "the user", "the assistant", "ai", "ai助手", "模型"}
)


def is_generic_subject(name: str | None) -> bool:
    return str(name or "").strip().lower() in GENERIC_SUBJECTS


def claim_body(text: str | None) -> str:
    return _ANNOTATION_RE.sub("", str(text or "")).strip()


def extract_claims(text: str | None) -> list[Claim]:
    """Typed attribute claims in ``text`` (at most one per attribute).

    A claim needs an attribute keyword with a typed value within ``KEYWORD_PROXIMITY``
    characters of it, and exactly one distinct such value; two or more distinct values mean the
    text itself narrates a change or a comparison, which is not a single current value.
    """
    body = claim_body(text)
    if not body:
        return []
    claims: list[Claim] = []
    for attribute, (kind, _kw) in ATTRIBUTE_SLOTS.items():
        spans = [m.span() for m in _KEYWORD_RES[attribute].finditer(body)]
        if not spans:
            continue
        values = [
            (value, raw, pos)
            for value, raw, pos in _EXTRACTORS[kind](body)
            if any(a - KEYWORD_PROXIMITY <= pos <= b + KEYWORD_PROXIMITY for a, b in spans)
        ]
        distinct = {v for v, _raw, _pos in values}
        if len(distinct) != 1:
            continue
        value, raw, pos = values[0]
        role = claim_role(kind, body, pos, pos + len(raw))
        claims.append(Claim(attribute=attribute, kind=kind, value=value, raw=raw, role=role))
    return claims


def attribute_keyword_regex(attributes: list[str] | None = None) -> str:
    """Postgres ``~*`` pattern matching any keyword of ``attributes`` (all slots when None)."""
    attrs = attributes or list(ATTRIBUTE_SLOTS)
    return "|".join(ATTRIBUTE_SLOTS[a][1] for a in attrs if a in ATTRIBUTE_SLOTS)


def values_differ(kind: str, a: str, b: str) -> bool:
    if kind == "date":
        # A year-less date compares on month-day only.
        if a.startswith("--") or b.startswith("--"):
            return a[-5:] != b[-5:]
    return a != b


# --------------------------------------------------------------------------- when known

META_LAST_AFFIRMED_AT = "ep_last_affirmed_at"


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def effective_known_at(mentioned_at: Any, created_at: Any, metadata: dict[str, Any] | None) -> datetime | None:
    """When a value was last stated: ``COALESCE(mentioned_at, created_at)``, moved forward to the
    keeper's ``ep_last_affirmed_at`` when a later copy from another session restated it (A2)."""
    base = _parse_ts(mentioned_at) or _parse_ts(created_at)
    affirmed = _parse_ts((metadata or {}).get(META_LAST_AFFIRMED_AT))
    if affirmed is not None and (base is None or affirmed > base):
        return affirmed
    return base


# --------------------------------------------------------------------------- candidate pairs


@dataclass
class MemoryRow:
    """The fields the rule needs from a ``memory_units`` row."""

    id: str
    text: str
    fact_type: str
    known_at: datetime | None
    authority: str
    metadata: dict[str, Any] = field(default_factory=dict)
    occurred_start: datetime | None = None


@dataclass
class CandidatePair:
    old: MemoryRow
    new: MemoryRow
    attribute: str
    old_value: str
    new_value: str
    shared_subjects: list[str]

    def basis(self) -> str:
        subj = ",".join(sorted(self.shared_subjects)[:3])
        return f"subject={subj}; attribute={self.attribute}; {self.old_value} -> {self.new_value}"


def orient(a: MemoryRow, b: MemoryRow) -> tuple[MemoryRow, MemoryRow]:
    """(older, newer) by when each was known; ties keep the given order."""
    ta, tb = a.known_at, b.known_at
    if ta is not None and tb is not None and tb < ta:
        return b, a
    return a, b


def candidate_pair(
    a: MemoryRow, b: MemoryRow, shared_subjects: list[str], drops: dict[str, int] | None = None
) -> CandidatePair | None:
    """The deterministic pre-screen: same subject, same attribute, same role, different value.

    ``drops`` (optional) counts the pairs the role screen removed, by reason.
    """
    shared_subjects = [s for s in shared_subjects if not is_generic_subject(s)]
    if not shared_subjects or a.id == b.id:
        return None
    if a.fact_type == "observation" or b.fact_type == "observation":
        return None  # derived rows are re-derived, not superseded (see E7)
    if a.text.strip() == b.text.strip():
        return None  # exact duplicates are handled by the duplicate rule, not here
    claims_a = {c.attribute: c for c in extract_claims(a.text)}
    claims_b = {c.attribute: c for c in extract_claims(b.text)}
    for attribute in ATTRIBUTE_SLOTS:
        ca, cb = claims_a.get(attribute), claims_b.get(attribute)
        if ca is None or cb is None or ca.kind != cb.kind:
            continue
        if not values_differ(ca.kind, ca.value, cb.value):
            continue
        why = roles_incompatible(ca, cb)
        if why is not None:
            if drops is not None:
                drops[why] = drops.get(why, 0) + 1
            continue
        old, new = orient(a, b)
        old_c, new_c = (ca, cb) if old is a else (cb, ca)
        return CandidatePair(
            old=old,
            new=new,
            attribute=attribute,
            old_value=old_c.raw,
            new_value=new_c.raw,
            shared_subjects=list(shared_subjects),
        )
    return None


# --------------------------------------------------------------------------- final decision

SUPERSEDE = "supersede"
CONFLICT = "conflict"
COEXIST = "coexist"
VERDICTS = (SUPERSEDE, CONFLICT, COEXIST)


@dataclass(frozen=True)
class Decision:
    action: str  # supersede | conflict | none
    reason: str


ENV_PARTIAL_COVER = "EVOLVING_PROFILE_API_SUPERSESSION_PARTIAL_COVER_CONFLICT"
#: The older text counts as "clearly longer" when its body is at least this many times the
#: newer one's AND at least ``_LONGER_MIN_EXTRA`` characters longer.
_LONGER_RATIO = 1.6
_LONGER_MIN_EXTRA = 12


def partial_cover_guard_enabled() -> bool:
    return os.environ.get(ENV_PARTIAL_COVER, "1").strip().lower() not in ("0", "false", "no", "off")


def uncovered_content(old_text: str | None, new_text: str | None, attribute: str | None = None) -> str | None:
    """Why superseding ``old_text`` with ``new_text`` would hide something still valid, or None.

    A3 (review 2026-12-17): a supersede hides the WHOLE older row. When that row also states an
    attribute the newer one does not mention ("total 450k, delivery March 1" vs. "total now
    500k"), or is clearly longer (other content the extractor did not type), hiding it would take
    the still-valid part out of default recall. Such a pair is kept as a conflict instead.
    """
    old_claims = {c.attribute for c in extract_claims(old_text)}
    new_claims = {c.attribute for c in extract_claims(new_text)}
    extra = sorted(a for a in old_claims - new_claims if a != attribute)
    if extra:
        return f"older row also states {','.join(extra)} not covered by the newer one"
    old_body, new_body = claim_body(old_text), claim_body(new_text)
    if len(old_body) >= _LONGER_RATIO * len(new_body) and len(old_body) - len(new_body) >= _LONGER_MIN_EXTRA:
        return f"older row is much longer ({len(old_body)} vs {len(new_body)} chars)"
    return None


def decide(pair: CandidatePair, verdict: str | None, model_reason: str = "") -> Decision:
    """Combine the model's verdict with the authority, recency and coverage gates."""
    verdict = (verdict or "").strip().lower()
    if verdict == COEXIST:
        return Decision("none", f"coexist: {model_reason}".strip())
    if verdict not in (SUPERSEDE, CONFLICT):
        return Decision(CONFLICT, f"unsure verdict={verdict or 'missing'}: {model_reason}".strip())
    if verdict == CONFLICT:
        return Decision(CONFLICT, model_reason or "model: conflicting values")
    # verdict == supersede
    if not may_supersede(pair.new.authority, pair.old.authority):
        return Decision(
            CONFLICT,
            f"authority: newer {pair.new.authority} (rank {AUTHORITY_RANK.get(pair.new.authority)}) cannot "
            f"supersede older {pair.old.authority} (rank {AUTHORITY_RANK.get(pair.old.authority)})",
        )
    if pair.old.known_at is not None and pair.new.known_at is not None and pair.new.known_at <= pair.old.known_at:
        return Decision(CONFLICT, "recency: superseding statement is not newer")
    if partial_cover_guard_enabled():
        why = uncovered_content(pair.old.text, pair.new.text, pair.attribute)
        if why is not None:
            return Decision(CONFLICT, f"partial cover: {why}; model said supersede: {model_reason}".strip())
    return Decision(SUPERSEDE, model_reason or "model: same subject and attribute, newer value")
