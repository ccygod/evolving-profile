"""Entity alias expansion for the keyword and value arms (EP 7.0 M3 round 2, workflow D4).

An entity row can carry other names in ``metadata.aliases`` (a JSON list of strings): spelling
variants, abbreviations, translations. Nothing used to read them. With
``recall_alias_expansion`` on, a recall loads the bank's alias groups, finds the entity names
the query mentions, and appends the *other* names of those entities to the text the lexical
arms (CJK/word keyword arm, typed-value arm) see. The query embedding is untouched: it was
computed from the user's own words, and the semantic arm needs no help with synonyms.

Deterministic, no model, no extra round trip once the (small, cached) alias index is loaded:
only entities that actually have aliases are loaded.

Mentions are matched on a normalised form (NFKC, case-folded). Latin forms must sit on word
boundaries; forms shorter than 2 characters (CJK) / 3 characters (Latin) never match. A second
pass on a "squashed" form (spaces, hyphens, underscores and dots removed) catches ``Qwen 3.7``
vs ``qwen3.7``. Entities mentioned more than ``HUB_MENTIONS`` times (the user, the assistant)
are skipped: their aliases would add noise to almost every query.
"""

from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

HUB_MENTIONS = 2000
INDEX_TTL_SECONDS = 300.0
MIN_CJK_FORM = 2
MIN_LATIN_FORM = 3
MIN_SQUASHED_FORM = 5

_CJK_RE = re.compile(r"[㐀-鿿豈-﫿]")
_WORDCHAR_RE = re.compile(r"[a-z0-9]")
_SQUASH_RE = re.compile(r"[\s_\-.‐-―]+")


# The names appended to a recall's keyword arms. A context variable (like the lifecycle view and the
# embedding guard) so the keyword arm, the typed-value arm and the rewrite variants all read the
# same terms without threading a parameter through the store interface.
_alias_terms: ContextVar[tuple[str, ...]] = ContextVar("ep_recall_alias_terms", default=())


def current_alias_terms() -> tuple[str, ...]:
    return _alias_terms.get()


def set_alias_terms(terms: list[str] | tuple[str, ...]):
    return _alias_terms.set(tuple(terms))


def reset_alias_terms(token) -> None:
    _alias_terms.reset(token)


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").casefold().strip()


def squash(text: str) -> str:
    return _SQUASH_RE.sub("", normalize(text))


def _min_len(form: str) -> int:
    return MIN_CJK_FORM if _CJK_RE.search(form) else MIN_LATIN_FORM


@dataclass(frozen=True)
class AliasGroup:
    """One entity's names: the canonical name first, then its aliases."""

    entity_id: str
    forms: tuple[str, ...]
    mention_count: int = 0


@dataclass
class AliasIndex:
    groups: list[AliasGroup] = field(default_factory=list)
    loaded_at: float = 0.0

    def __post_init__(self) -> None:
        self._entries: list[tuple[str, str, int]] = []  # (normalised form, squashed form, group index)
        for gi, group in enumerate(self.groups):
            if group.mention_count > HUB_MENTIONS or len(group.forms) < 2:
                continue
            for form in group.forms:
                norm = normalize(form)
                if len(norm) >= _min_len(norm):
                    self._entries.append((norm, squash(form), gi))

    def __len__(self) -> int:
        return len(self.groups)

    def mentions(self, query: str) -> list[int]:
        """Indexes of the groups whose names appear in ``query``, longest match first."""
        q_norm = normalize(query)
        q_squash = squash(query)
        hits: dict[int, int] = {}
        for norm, sq, gi in self._entries:
            length = 0
            if _in_text(norm, q_norm):
                length = len(norm)
            elif len(sq) >= MIN_SQUASHED_FORM and sq in q_squash:
                length = len(sq)
            if length and length > hits.get(gi, 0):
                hits[gi] = length
        return sorted(hits, key=lambda gi: (-hits[gi], -self.groups[gi].mention_count, self.groups[gi].entity_id))

    def expand(self, query: str, *, max_terms: int = 12) -> list[str]:
        """Names of the mentioned entities that the query does not already contain."""
        if max_terms <= 0 or not self._entries:
            return []
        q_norm = normalize(query)
        extra: list[str] = []
        seen: set[str] = set()
        for gi in self.mentions(query):
            for form in self.groups[gi].forms:
                norm = normalize(form)
                if not norm or norm in seen or _in_text(norm, q_norm):
                    continue
                seen.add(norm)
                extra.append(form)
                if len(extra) >= max_terms:
                    return extra
        return extra


def _in_text(form: str, text: str) -> bool:
    """Substring match; Latin forms must not be glued to other letters or digits."""
    start = text.find(form)
    if start < 0:
        return False
    if _CJK_RE.search(form):
        return True
    while start >= 0:
        before = text[start - 1] if start > 0 else ""
        end = start + len(form)
        after = text[end] if end < len(text) else ""
        first, last = form[0], form[-1]
        left_ok = not (before and _WORDCHAR_RE.match(before) and _WORDCHAR_RE.match(first))
        right_ok = not (after and _WORDCHAR_RE.match(after) and _WORDCHAR_RE.match(last))
        if left_ok and right_ok:
            return True
        start = text.find(form, start + 1)
    return False


def _alias_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if isinstance(raw, list):
        return [a for a in raw if isinstance(a, str) and a.strip()]
    return []


def build_index(rows: list[Any]) -> AliasIndex:
    """Build an index from ``(id, canonical_name, aliases, mention_count)`` rows."""
    groups: list[AliasGroup] = []
    for row in rows:
        aliases = _alias_list(row["aliases"])
        if not aliases:
            continue
        forms: list[str] = [row["canonical_name"]]
        for alias in aliases:
            if all(normalize(alias) != normalize(f) for f in forms):
                forms.append(alias)
        if len(forms) >= 2:
            groups.append(AliasGroup(str(row["id"]), tuple(forms), int(row["mention_count"] or 0)))
    return AliasIndex(groups=groups, loaded_at=time.monotonic())


_INDEX_CACHE: dict[str, AliasIndex] = {}


def reset_alias_cache() -> None:
    _INDEX_CACHE.clear()


async def load_alias_index(conn, bank_id: str, fq_entities: str, *, ttl: float = INDEX_TTL_SECONDS) -> AliasIndex:
    """The bank's alias index, cached for ``ttl`` seconds. Never raises: an empty index on error."""
    cached = _INDEX_CACHE.get(bank_id)
    if cached is not None and time.monotonic() - cached.loaded_at < ttl:
        return cached
    try:
        rows = await conn.fetch(
            f"SELECT id, canonical_name, metadata->'aliases' AS aliases, mention_count "
            f"FROM {fq_entities} WHERE bank_id = $1 AND metadata ? 'aliases'",
            bank_id,
        )
        index = build_index(list(rows))
    except Exception:
        logger.warning("alias index load failed; query not expanded", exc_info=True)
        index = AliasIndex(groups=[], loaded_at=time.monotonic())
    _INDEX_CACHE[bank_id] = index
    return index
