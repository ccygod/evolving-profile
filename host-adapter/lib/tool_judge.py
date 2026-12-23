"""Memory tools: the local cross-encoder orders the candidates and says which ones answer the question.

A tool call returned about 43 candidates in search order, four in ten of them unrelated, and called 344 of
365 clearly related rows "low confidence" because that label only counts shared words. Nothing is
withheld here: every candidate is still returned, the ones it finds unrelated at the end, as an id, a date
and a short preview: about a fifth of the rows that do answer are labelled low (214 rows judged blind).

``score`` runs once per search and its scores travel with the research workspace, so every page agrees.
Each candidate is compared with the sub-question that found it. Without scores (model busy, too slow) the
search order and the word-based label stay. EVOLVING_PROFILE_TOOL_JUDGE: on (default) / off.

Measured 2026-12-23 on the 86 answerable questions of the first 90 in the golden dev group: answer first
37 -> 48, in the first three 61 -> 69, in the first six 68 -> 75, mean reciprocal rank 0.587 -> 0.689.
Mixing in the search rank was worse, and so was reading only the start of a long row.
"""
from __future__ import annotations

import os
from typing import Any, Callable

from . import relevance_judge as rj
from .recall_delivery import key_sentence_excerpt

ENV_KEY = "EVOLVING_PROFILE_TOOL_JUDGE"
MAX_ROWS = 60
HIGH, MEDIUM = 0.5, rj.MIN_SCORE
NOTE = "重排模型判断与问题关系不大，可能有漏判"


def enabled(env: dict[str, str] | None = None) -> bool:
    value = str((os.environ if env is None else env).get(ENV_KEY) or "on").strip().lower()
    return value not in ("0", "off", "false", "no")


def _ask(query: str, texts: list[str]) -> list[float] | None:
    return rj.ask_api(os.environ.get("EVOLVING_PROFILE_SOURCE_API_URL") or "http://127.0.0.1:12088", query, texts)


def score(ids: list[str], texts: dict[str, str], questions: dict[str, str], ask: Callable = _ask) -> dict[str, float]:
    """``{id: score}`` for the first ``MAX_ROWS`` candidates; empty when any of them could not be scored."""
    groups: dict[str, list[str]] = {}
    for mid in ids[:MAX_ROWS]:
        if texts.get(mid) and questions.get(mid):
            groups.setdefault(rj.question(questions[mid]), []).append(mid)
    scores: dict[str, float] = {}
    for query, members in groups.items():
        # A long row often answers in its second half: read its sentences closest to the question.
        found = ask(query, [key_sentence_excerpt(texts[mid], query, rj.DOC_CHARS, lead=False)[0] for mid in members])
        if found is None:
            return {}
        scores.update((mid, round(value, 4)) for mid, value in zip(members, found))
    return scores


def order(ids: list[str], scores: dict[str, float]) -> list[str]:
    """Scored candidates first, best first; the rest keep the search order."""
    return sorted((mid for mid in ids if mid in scores), key=lambda mid: -scores[mid]) + [mid for mid in ids if mid not in scores]


def label(row: dict[str, Any], scores: dict[str, float]) -> None:
    """Replace the word-overlap confidence of a scored row."""
    value = scores.get(str(row.get("id")))
    if value is None:
        return
    row["confidence"] = "high" if value >= HIGH else "medium" if value >= MEDIUM else "low"
    if value >= MEDIUM:
        row.pop("downgrade_reason", None)
    else:
        row["downgrade_reason"] = NOTE
