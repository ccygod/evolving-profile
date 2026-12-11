"""Source-role-aware ordering of official recall candidates.

Who said a memory matters for how much it can carry: a user's own words are
first-hand, an assistant's self-report ("I fixed it", "tests pass") is a claim
nobody confirmed, and an inferred projection is a model's synthesis of other
memories. Retention records this as ``metadata.source_role`` (``user`` /
``assistant`` / ``inferred_projection``); rows retained before source
attribution have no role and are left neutral, except the legacy assistant
markers below, which were the only role signal those rows got.

The multipliers are deliberately mild. The API's final score already encodes
relevance; adjacent candidates usually differ by ~1%, so a few percent moves a
user statement past an equally relevant assistant report without letting an
off-topic user sentence outrank an on-topic answer. The order is only a
presentation order: nothing is dropped, and admission still runs afterwards.

This is the one definition of the role weights. ``v6/reranker.py`` loads this
file instead of keeping its own copy.
"""
from __future__ import annotations

from typing import Any, Iterable

ROLE_MULTIPLIERS = {
    "user": 1.06,
    "inferred_projection": 0.97,
    "assistant": 0.94,
}
LEGACY_ASSISTANT_PREFIXES = ("Assistant statement (not user-confirmed)", "【助手·未确认")


def source_role(item: dict[str, Any]) -> str | None:
    """The recorded speaker role of a candidate, or None when it was never recorded."""
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    role = metadata.get("source_role") or item.get("source_role")
    if role in ROLE_MULTIPLIERS:
        return role
    if role:
        return None  # an unknown role is not evidence of either speaker
    trust = metadata.get("trust_level") or item.get("trust_level")
    if trust == "assistant_unconfirmed" or str(item.get("text") or "").lstrip().startswith(LEGACY_ASSISTANT_PREFIXES):
        return "assistant"
    return None


def role_multiplier(item: dict[str, Any]) -> float:
    return ROLE_MULTIPLIERS.get(source_role(item), 1.0)


def _base_scores(rows: list[dict[str, Any]]) -> list[float]:
    finals = []
    for row in rows:
        scores = row.get("scores") if isinstance(row.get("scores"), dict) else {}
        value = scores.get("final")
        finals.append(float(value) if isinstance(value, (int, float)) else None)
    if rows and all(value is not None for value in finals):
        return finals
    # Without a complete score column, fall back to the upstream rank so a
    # missing score never sorts a row to the top or bottom by accident.
    n = len(rows)
    return [1.0 - 0.5 * i / max(1, n - 1) for i in range(n)]


def rerank_by_source_role(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return rows re-ordered by upstream score x role multiplier (stable on ties)."""
    rows = list(rows)
    base = _base_scores(rows)
    keyed = [(base[i] * role_multiplier(row), -i, row) for i, row in enumerate(rows)]
    keyed.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [row for _, _, row in keyed]
