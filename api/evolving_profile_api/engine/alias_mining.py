"""Deterministic entity-alias mining (EP 7.0 M3 round 2, workflow D4).

Finds candidate aliases for existing entities from how the memories themselves name them. No
model is called. The recall side (``search/query_expansion.py``) reads ``entities.metadata.aliases``;
this module is how that list gets filled, in reviewable batches that can be rolled back.

Evidence, strongest first (confidence is a rule-based prior plus a small bonus per extra
supporting memory — it is a ranking aid for the operator, not a calibrated probability):

``declaration``  an explicit statement: ``X（简称Y）``, ``X，又称Y``, ``Y是X的简称``,
                 ``X (also known as Y)`` — 0.90
``variant``      two entity rows whose names differ only by case, spacing, hyphens, underscores,
                 dots or width (``Hindsight API`` / ``hindsight-api``) — 0.90 (Latin), 0.70 (CJK)
``initialism``   ``Evolving Profile (EP)`` where the capitals spell the initials — 0.85
``bilingual``    ``中文名（English Name）`` / ``English Name（中文名）`` — 0.80 when both sides are
                 entities, 0.60 when only one is

A candidate is kept only when at least one side is an existing entity's canonical name, the
other side looks like a name (no sentence punctuation, no ``的`` descriptors, 2-40 chars), and
no negation cue (``不同于``, ``区别于``, ``并非`` …) sits around the pair in that memory.

The write path (:func:`apply_batch`) merges into ``metadata.aliases`` and records every batch in
``metadata.alias_mining`` so :func:`rollback_batch` can remove exactly what it added.
"""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Iterable

HUB_MENTIONS = 2000
MAX_ALIAS_LEN = 40
BASE_CONFIDENCE = {"declaration": 0.90, "variant_latin": 0.90, "variant_cjk": 0.70, "initialism": 0.85}
BILINGUAL_BOTH = 0.70
BILINGUAL_ONE = 0.60
# A pair stated by n memories may involve a string found in at most DF_PER_SUPPORT * n memories.
DF_PER_SUPPORT = 150
SUPPORT_BONUS = 0.03
SUPPORT_BONUS_CAP = 0.10

_CJK = r"㐀-鿿豈-﫿"
_DECL = r"(?:简称|又称|亦称|也称为?|也叫|俗称|缩写为?|a\.k\.a\.?|aka|also known as|short for|abbreviated(?: as)?)"
_QUOTES = "“”\"'「」『』《》‘’`*"
_SENTENCE_PUNCT = re.compile(r"[。！？!?；;：:\n]")
_NEGATION = re.compile(r"(不同于|区别于|并非|不是|不等于|而非|不要把|不得将|不能把|!=|≠|different from|not the same)", re.I)
_STOP_ALIASES = {"简称", "全称", "缩写", "它", "他", "她", "其", "该", "本", "此", "这个", "那个", "俗称", "别名"}

# X（简称Y） — X is resolved from the text right before the opening bracket.
_PAREN_DECL = re.compile(rf"[（(]\s*{_DECL}\s*[:：为是]?\s*(?P<body>[^）)\n]{{1,80}})[）)]", re.I)
# X，简称Y / X又称“Y”: a quoted name, or the run up to the next clause break
_INLINE_DECL = re.compile(
    rf"{_DECL}\s*[:：为是]?\s*(?:[“\"「『](?P<q>[^”\"」』\n]{{1,40}})[”\"」』]|(?P<y>[^，,。；;）)\n、/{_QUOTES}]{{1,40}}))", re.I
)
# closed-class function characters: a name never contains them, a clause tail always does
_FUNCTION_CHARS = set("与和及或需须将把被在为的时后均并也都仅不则")
# Y是X的简称
_IS_SHORT = re.compile(
    rf"(?P<x>[^\s，,。；;：:、（）()“”\"「」『』]{{2,30}})是(?P<y>[^，,。；;：:、（）()“”\"「」『』\n]{{2,40}}?)的(?:简称|缩写|全称|别名|俗称)"
)
_INITIALISM = re.compile(
    r"(?P<full>(?:[A-Z][A-Za-z0-9]*[ \-]){1,5}[A-Z][A-Za-z0-9]*)\s*[（(]\s*(?P<abbr>[A-Z][A-Z0-9]{1,7})\s*[）)]"
)
_ZH_EN = re.compile(rf"(?P<zh>[{_CJK}][{_CJK}0-9]{{1,19}})\s*[（(]\s*(?P<en>[A-Za-z][A-Za-z0-9 .\-]{{1,30}}?)\s*[）)]")
_EN_ZH = re.compile(rf"(?P<en>[A-Za-z][A-Za-z0-9 .\-]{{1,30}}?)\s*[（(]\s*(?P<zh>[{_CJK}][{_CJK}0-9]{{1,19}})\s*[）)]")
_SQUASH = re.compile(r"[\s_\-.‐-―]+")


def norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").casefold().strip()


def squash(text: str) -> str:
    return _SQUASH.sub("", norm(text))


@dataclass
class EntityRow:
    id: str
    name: str
    mention_count: int = 0
    aliases: list[str] = field(default_factory=list)


@dataclass
class Candidate:
    entity_id: str
    entity_name: str
    alias: str
    pattern: str
    confidence: float
    support: list[str] = field(default_factory=list)  # memory ids (sample, max 5)
    support_count: int = 0
    other_entity_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


_WORD = re.compile(r"[a-z0-9]+")


_DOTTED_NUMBER = re.compile(r"\d+(?:\.\d+)+")


def _dotted_numbers(name: str) -> list[str]:
    return _DOTTED_NUMBER.findall(norm(name))


def _doc_freq(strings: set[str], texts: list[str]) -> dict[str, int]:
    """In how many texts each string occurs (a lone Latin word counts whole words only)."""
    lowered = [norm(t) for t in texts]
    words = [set(_WORD.findall(t)) for t in lowered]
    out: dict[str, int] = {}
    for needle in strings:
        key = norm(needle)
        if not key or key in out:
            continue
        if re.fullmatch(r"[a-z0-9]+", key):
            out[key] = sum(1 for w in words if key in w)
        else:
            out[key] = sum(1 for t in lowered if key in t)
    return out


class _EntityLookup:
    def __init__(self, entities: Iterable[EntityRow]):
        self.by_norm: dict[str, EntityRow] = {}
        for e in entities:
            key = norm(e.name)
            cur = self.by_norm.get(key)
            if cur is None or e.mention_count > cur.mention_count:
                self.by_norm[key] = e
        self.max_len = max((len(k) for k in self.by_norm), default=0)

    def exact(self, name: str) -> EntityRow | None:
        return self.by_norm.get(norm(name))

    def suffix(self, text: str, limit: int = 40) -> EntityRow | None:
        """The entity whose name ends ``text`` (longest wins)."""
        tail = norm(text.rstrip(" 　:：，,"))
        for n in range(min(limit, self.max_len, len(tail)), 1, -1):
            hit = self.by_norm.get(tail[-n:])
            if hit is None:
                continue
            start = len(tail) - n
            if start > 0 and tail[start - 1].isascii() and tail[start - 1].isalnum() and tail[start].isascii() and tail[start].isalnum():
                continue  # starts in the middle of a Latin word
            return hit
        return None


def clean_alias(raw: str) -> str | None:
    alias = raw.strip().strip(_QUOTES).strip(" ，,、.。")
    if not (2 <= len(alias) <= MAX_ALIAS_LEN) or alias in _STOP_ALIASES:
        return None
    if _SENTENCE_PUNCT.search(alias) or alias.isdigit() or alias[0] in _FUNCTION_CHARS:
        return None
    if "的" in alias and not re.fullmatch(r"[A-Za-z0-9 .\-_]+", alias):
        return None
    if len(alias.split()) > 5:
        return None
    return alias


def _name_head(raw: str) -> str:
    """The name at the start of ``raw``: cut at a space before CJK text and at the first function character."""
    raw = re.split(r"\s+(?=[\u3400-\u9fff])", raw.strip(), maxsplit=1)[0]
    if re.search(r"[\u3400-\u9fff]", raw):
        for i, ch in enumerate(raw):
            if ch in _FUNCTION_CHARS and i > 0:
                raw = raw[:i]
                break
    return raw


def _split_names(body: str) -> list[str]:
    parts = re.split(r"[、,，/或和及]|\bor\b|\band\b", body)
    return [p for p in parts if p.strip()]


def _vetoed(text: str, start: int, end: int) -> bool:
    return bool(_NEGATION.search(text[max(0, start - 15) : end + 15]))


class _Collector:
    def __init__(self, lookup: _EntityLookup):
        self.lookup = lookup
        self.found: dict[tuple[str, str], dict[str, Any]] = {}

    def add(self, entity: EntityRow, alias: str, pattern: str, base: float, unit_id: str | None, other: EntityRow | None = None):
        alias = alias.strip()
        if norm(alias) == norm(entity.name) or entity.mention_count > HUB_MENTIONS:
            return
        if any(norm(alias) == norm(a) for a in entity.aliases):
            return
        key = (entity.id, norm(alias))
        slot = self.found.get(key)
        if slot is None:
            slot = self.found[key] = {
                "entity": entity, "alias": alias, "pattern": pattern, "base": base,
                "units": [], "other": other.id if other else None,
            }
        elif base > slot["base"]:
            slot["pattern"], slot["base"] = pattern, base
        if unit_id is not None and unit_id not in slot["units"]:
            slot["units"].append(unit_id)

    def resolve(self, text: str) -> EntityRow | None:
        """The entity a written name denotes: the whole string, else the entity name ending it."""
        return self.lookup.exact(text) or self.lookup.suffix(text)

    def pair(self, a_name: str, b_name: str, pattern: str, base_both: float, base_one: float, unit_id: str | None):
        """Both orientations; the alias side may or may not be an entity."""
        a, b = self.resolve(a_name), self.resolve(b_name)
        if a is None and b is None:
            return
        # a resolved side is spelled as its entity name, an unresolved one as written
        a_name = a.name if a is not None else a_name
        b_name = b.name if b is not None else b_name
        base = base_both if (a is not None and b is not None) else base_one
        if a is not None:
            alias = clean_alias(b_name)
            if alias:
                self.add(a, alias, pattern, base, unit_id, b)
        if b is not None:
            alias = clean_alias(a_name)
            if alias:
                self.add(b, alias, pattern, base, unit_id, a)


def mine_candidates(
    units: Iterable[tuple[str, str]],
    entities: list[EntityRow],
    *,
    min_confidence: float = 0.0,
) -> list[Candidate]:
    """Candidate aliases from memory texts ``(id, text)`` and the entity rows. Pure and deterministic."""
    lookup = _EntityLookup(entities)
    col = _Collector(lookup)
    units = list(units)
    texts_for_freq = units

    # --- variants: names that differ only in case / spacing / punctuation
    by_squash: dict[str, list[EntityRow]] = defaultdict(list)
    for e in entities:
        key = squash(e.name)
        if len(key) >= 3 and not key.isdigit():
            by_squash[key].append(e)
    for key, group in by_squash.items():
        distinct = {norm(e.name): e for e in group}
        if len(distinct) < 2:
            continue
        latin = bool(re.fullmatch(r"[a-z0-9]+", key)) and len(key) >= 4
        base = BASE_CONFIDENCE["variant_latin" if latin else "variant_cjk"]
        members = sorted(distinct.values(), key=lambda e: (-e.mention_count, e.name))
        for target in members:
            for other in members:
                # dropping dots must not merge version numbers (V1.2 / V12)
                if other is not target and _dotted_numbers(target.name) == _dotted_numbers(other.name):
                    col.add(target, other.name, "variant", base, None, other)

    # --- statements in memory text
    for unit_id, text in units:
        if not text:
            continue
        for m in _PAREN_DECL.finditer(text):
            owner = lookup.suffix(text[: m.start()])
            if owner is None or _vetoed(text, m.start(), m.end()):
                continue
            for name in _split_names(m.group("body")):
                alias = clean_alias(_name_head(name))
                if alias:
                    other = lookup.exact(alias)
                    col.add(owner, alias, "declaration", BASE_CONFIDENCE["declaration"], unit_id, other)
                    if other is not None:
                        col.add(other, owner.name, "declaration", BASE_CONFIDENCE["declaration"], unit_id, owner)
        for m in re.finditer(_DECL, text, re.I):
            # inline form: only when not already the inside of a bracket handled above
            if m.start() > 0 and text[m.start() - 1] in "（(":
                continue
            owner = lookup.suffix(text[: m.start()])
            if owner is None:
                continue
            tail = _INLINE_DECL.match(text, m.start())
            if tail is None or _vetoed(text, m.start(), tail.end()):
                continue
            alias = clean_alias(_name_head(tail.group("q") or tail.group("y") or ""))
            if alias:
                other = lookup.exact(alias)
                col.add(owner, alias, "declaration", BASE_CONFIDENCE["declaration"], unit_id, other)
                if other is not None:
                    col.add(other, owner.name, "declaration", BASE_CONFIDENCE["declaration"], unit_id, owner)
        for m in _IS_SHORT.finditer(text):
            if not _vetoed(text, m.start(), m.end()):
                col.pair(m.group("x"), m.group("y"), "declaration",
                         BASE_CONFIDENCE["declaration"], BASE_CONFIDENCE["declaration"], unit_id)
        for m in _INITIALISM.finditer(text):
            words = re.split(r"[ \-]", m.group("full"))
            if "".join(w[0] for w in words) == m.group("abbr") and not _vetoed(text, m.start(), m.end()):
                col.pair(m.group("full"), m.group("abbr"), "initialism",
                         BASE_CONFIDENCE["initialism"], BASE_CONFIDENCE["initialism"], unit_id)
        for rx in (_ZH_EN, _EN_ZH):
            for m in rx.finditer(text):
                en, zh = m.group("en").strip(), m.group("zh")
                if re.match(r"v?\d", en) or len(en.split()) > 4 or _vetoed(text, m.start(), m.end()):
                    continue
                col.pair(zh, en, "bilingual", BILINGUAL_BOTH, BILINGUAL_ONE, unit_id)

    # Common words are poor evidence: a pair is believed only when neither side is far more
    # frequent in the corpus than the number of memories that state the pair can explain.
    statement_slots = [sl for sl in col.found.values() if sl["pattern"] != "variant"]
    freq = _doc_freq(
        {x for sl in statement_slots for x in (sl["entity"].name, sl["alias"])},
        [t for _i, t in texts_for_freq],
    ) if statement_slots else {}

    out: list[Candidate] = []
    for slot in col.found.values():
        n = len(slot["units"])
        if slot["pattern"] != "variant":
            # allowed frequency grows with support and with name length: a long specific name
            # is mentioned often without being a common word, a 2-character word is not
            sides = (slot["entity"].name, slot["alias"])
            if slot["pattern"] == "initialism":
                # the letters matching the initials is structural evidence; only the full name's
                # frequency says anything about whether it is a common phrase
                sides = (max(sides, key=len),)
            for side in sides:
                allowed = DF_PER_SUPPORT * max(1, n) * max(0.5, len(side) / 3)
                if freq.get(norm(side), 0) > allowed:
                    break
            else:
                allowed = None
            if allowed is not None:
                continue
            if slot["pattern"] == "bilingual" and (slot["other"] is None or n < 2):
                continue
        conf = slot["base"] + min(SUPPORT_BONUS_CAP, SUPPORT_BONUS * max(0, n - 1))
        conf = round(min(0.99, conf), 3)
        if conf < min_confidence:
            continue
        e: EntityRow = slot["entity"]
        out.append(Candidate(e.id, e.name, slot["alias"], slot["pattern"], conf, slot["units"][:5], n, slot["other"]))
    out.sort(key=lambda c: (-c.confidence, -c.support_count, c.entity_id, norm(c.alias)))
    return out


# ------------------------------------------------------------------ database side

async def load_entities(conn, bank_id: str, fq_entities: str) -> list[EntityRow]:
    rows = await conn.fetch(
        f"SELECT id::text AS id, canonical_name, mention_count, metadata->'aliases' AS aliases "
        f"FROM {fq_entities} WHERE bank_id = $1",
        bank_id,
    )
    out = []
    for r in rows:
        aliases = r["aliases"]
        if isinstance(aliases, str):
            try:
                aliases = json.loads(aliases)
            except ValueError:
                aliases = []
        out.append(EntityRow(r["id"], r["canonical_name"], int(r["mention_count"] or 0),
                             [a for a in (aliases or []) if isinstance(a, str)]))
    return out


async def iter_units(conn, bank_id: str, fq_units: str, page: int = 5000):
    """Memory ids and texts, keyset-paged so the scan holds no long cursor."""
    last = None
    while True:
        rows = await conn.fetch(
            f"SELECT id::text AS id, text FROM {fq_units} WHERE bank_id = $1 AND ($2::text IS NULL OR id::text > $2) "
            f"ORDER BY id::text LIMIT {int(page)}",
            bank_id,
            last,
        )
        if not rows:
            return
        for r in rows:
            yield r["id"], r["text"]
        last = rows[-1]["id"]


def new_batch_id() -> str:
    return f"alias-mining:{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}:{uuid.uuid4().hex[:6]}"


async def apply_batch(conn, fq_entities: str, bank_id: str, candidates: list[Candidate], batch_id: str) -> dict[str, Any]:
    """Merge the candidates into ``metadata.aliases`` in ONE transaction; record them under ``alias_mining``."""
    by_entity: dict[str, list[Candidate]] = defaultdict(list)
    for c in candidates:
        by_entity[c.entity_id].append(c)
    changed = 0
    added_total = 0
    now = datetime.now(UTC).isoformat()
    async with conn.transaction():
        for entity_id, cands in by_entity.items():
            row = await conn.fetchrow(
                f"SELECT metadata FROM {fq_entities} WHERE id = $1::uuid AND bank_id = $2 FOR UPDATE", entity_id, bank_id
            )
            if row is None:
                continue
            meta = row["metadata"]
            meta = json.loads(meta) if isinstance(meta, str) else dict(meta or {})
            aliases = [a for a in (meta.get("aliases") or []) if isinstance(a, str)]
            known = {norm(a) for a in aliases}
            added = []
            for c in cands:
                if norm(c.alias) not in known:
                    aliases.append(c.alias)
                    known.add(norm(c.alias))
                    added.append(c.alias)
            if not added:
                continue
            meta["aliases"] = aliases
            log = [x for x in (meta.get("alias_mining") or []) if isinstance(x, dict)]
            log.append({"batch": batch_id, "at": now, "added": added})
            meta["alias_mining"] = log
            await conn.execute(
                f"UPDATE {fq_entities} SET metadata = $1::jsonb WHERE id = $2::uuid AND bank_id = $3",
                json.dumps(meta, ensure_ascii=False), entity_id, bank_id,
            )
            changed += 1
            added_total += len(added)
    return {"batch": batch_id, "entities_changed": changed, "aliases_added": added_total}


async def rollback_batch(conn, fq_entities: str, bank_id: str, batch_id: str) -> dict[str, Any]:
    """Remove exactly the aliases one batch added; leaves aliases from any other source alone."""
    rows = await conn.fetch(
        f"SELECT id::text AS id, metadata FROM {fq_entities} WHERE bank_id = $1 "
        f"AND metadata->'alias_mining' @> $2::jsonb",
        bank_id,
        json.dumps([{"batch": batch_id}]),
    )
    restored = removed = 0
    async with conn.transaction():
        for r in rows:
            meta = r["metadata"]
            meta = json.loads(meta) if isinstance(meta, str) else dict(meta or {})
            log = [x for x in (meta.get("alias_mining") or []) if isinstance(x, dict)]
            mine = [x for x in log if x.get("batch") == batch_id]
            gone = {norm(a) for x in mine for a in x.get("added", [])}
            # an alias a LATER batch also added stays: it is owned by that batch's record too
            kept_by_others = {norm(a) for x in log if x.get("batch") != batch_id for a in x.get("added", [])}
            aliases = [a for a in (meta.get("aliases") or []) if norm(a) not in (gone - kept_by_others)]
            removed += len(meta.get("aliases") or []) - len(aliases)
            if aliases:
                meta["aliases"] = aliases
            else:
                meta.pop("aliases", None)
            remaining = [x for x in log if x.get("batch") != batch_id]
            if remaining:
                meta["alias_mining"] = remaining
            else:
                meta.pop("alias_mining", None)
            await conn.execute(
                f"UPDATE {fq_entities} SET metadata = $1::jsonb WHERE id = $2::uuid AND bank_id = $3",
                json.dumps(meta, ensure_ascii=False), r["id"], bank_id,
            )
            restored += 1
    return {"batch": batch_id, "entities_restored": restored, "aliases_removed": removed}
