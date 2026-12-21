"""Low-confidence query rewriting (EP 7.0 M3 round 2, workflow D9).

Compensates for: questions worded very differently from the memory that answers them (a
paraphrase, an omitted subject, Chinese asked about English text), where neither the embedding
nor the keyword arm lands on the memory. A model restates the question 2-3 ways; each variant is
run through the same arms and the per-arm lists are merged before fusion.

It is a *constraint on the retrieval pipeline that spends model tokens*, so:

* off by default (``recall_query_rewrite``); with it off nothing here runs;
* only triggers when the first round looks weak (see :func:`assess_first_round`) — measured on
  the dev split it fires for roughly one question in six;
* the call goes through the API process's own budget-metered LLM wrapper (``llm_config.call``,
  scope ``recall_query_rewrite``) as FOREGROUND retrieval work (never ``set_background_work``),
  with a hard timeout and a per-day call cap; any failure just means "no variants";
* it never runs when the caller asked for a passthrough order (``interleave``).

No local model process is involved.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

SCOPE = "recall_query_rewrite"
MAX_COMPLETION_TOKENS = 160
AGREEMENT_DEPTH = 20  # top-N of the semantic and keyword arms compared for agreement
DENSE_AGREEMENT_DEPTH = 10  # top-N of the two dense arms compared, when the second one runs
DENSE_MIN_AGREEMENT = 2  # two dense models sharing fewer of their top 10 than this disagree

SYSTEM_PROMPT = (
    "You rewrite search queries for a personal memory store (facts, preferences, experiences) "
    "that mixes Chinese and English. The first search for the query below found weak evidence. "
    "Write {n} alternative queries that could match the stored wording: (1) different words for "
    "the same intent, (2) with an omitted subject or object made explicit (the speaker is usually "
    "'the user'), (3) key terms translated Chinese<->English. Keep each under 40 words, keep "
    "names, numbers and dates unchanged, do not answer the question, do not explain."
)


class RewriteResult(BaseModel):
    variants: list[str] = Field(default_factory=list, description="Alternative search queries")


@dataclass
class Decision:
    trigger: bool
    reasons: list[str] = field(default_factory=list)
    top_score: float | None = None
    agreement: int | None = None
    candidates: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "trigger": self.trigger,
            "reasons": list(self.reasons),
            "top_score": None if self.top_score is None else round(self.top_score, 4),
            "agreement": self.agreement,
            "candidates": self.candidates,
        }


def assess_first_round(
    semantic_ids: list[str],
    semantic_top_score: float | None,
    keyword_ids: list[str],
    distinct_candidates: int,
    *,
    min_top_score: float,
    min_agreement: int,
    min_candidates: int,
    semantic_v2_ids: list[str] | None = None,
) -> Decision:
    """Is the first round weak enough to justify a model call? Arguments are best-first lists.

    Independent signs of weakness, any one triggers: the best dense similarity is low;
    the dense and keyword arms (two independent kinds of evidence) agree on fewer than
    ``min_agreement`` of their top 20; there are very few candidates at all; and, when the
    second dense arm ran, the two embedding models share almost none of their top 10.
    """
    agreement = len(set(semantic_ids[:AGREEMENT_DEPTH]) & set(keyword_ids[:AGREEMENT_DEPTH]))
    reasons: list[str] = []
    if semantic_top_score is not None and semantic_top_score < min_top_score:
        reasons.append("low_top_score")
    if min_agreement > 0 and agreement < min_agreement:
        reasons.append("arms_disagree")
    if distinct_candidates < min_candidates:
        reasons.append("few_candidates")
    # Two dense models that barely overlap mean the query is ambiguous to embeddings: rewording it
    # is cheap insurance. Measured on the dev set: 4 more of the 18 misses get a rewrite this way.
    if semantic_v2_ids and semantic_ids:
        dense_overlap = len(set(semantic_ids[:DENSE_AGREEMENT_DEPTH]) & set(semantic_v2_ids[:DENSE_AGREEMENT_DEPTH]))
        if dense_overlap < DENSE_MIN_AGREEMENT:
            reasons.append("dense_disagree")
    return Decision(bool(reasons), reasons, semantic_top_score, agreement, distinct_candidates)


def build_messages(query: str, n: int) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT.format(n=n)},
        {"role": "user", "content": query},
    ]


def clean_variants(raw: list[str], query: str, n: int) -> list[str]:
    seen = {re.sub(r"\s+", "", query).casefold()}
    out: list[str] = []
    for item in raw or []:
        if not isinstance(item, str):
            continue
        text = item.strip().strip("\"'“”「」-•* ").strip()
        key = re.sub(r"\s+", "", text).casefold()
        if not text or len(text) > 400 or key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= n:
            break
    return out


def estimate_tokens(query: str, n: int, count_tokens=None) -> dict[str, int]:
    """Rough cost of one rewrite call: prompt (instruction + query) plus ~40 tokens per variant
    (a Chinese-heavy variant of ~40 words), never above the completion cap."""
    count = count_tokens or (lambda text: max(1, len(text) // 2))
    prompt = sum(count(m["content"]) for m in build_messages(query, n)) + 8
    completion = min(MAX_COMPLETION_TOKENS, n * 40 + 15)
    return {"prompt": prompt, "completion": completion, "total": prompt + completion}


class DailyCallCap:
    """In-process cap on rewrite calls per calendar day (0 disables the cap check = unlimited)."""

    def __init__(self) -> None:
        self._day: date | None = None
        self._count = 0

    def take(self, limit: int, today: date | None = None) -> bool:
        today = today or date.today()
        if self._day != today:
            self._day, self._count = today, 0
        if limit > 0 and self._count >= limit:
            return False
        self._count += 1
        return True

    def reset(self) -> None:
        self._day, self._count = None, 0


DAILY_CAP = DailyCallCap()


@dataclass
class RewriteOutcome:
    variants: list[str]
    status: str  # ok | over_daily_cap | timeout | error | empty
    seconds: float = 0.0
    tokens: int | None = None


async def rewrite_query(llm_config: Any, query: str, *, n: int, timeout: float, daily_limit: int) -> RewriteOutcome:
    """Ask the model for ``n`` variants. Never raises; the status says what happened."""
    if n <= 0 or not query.strip():
        return RewriteOutcome([], "empty")
    if not DAILY_CAP.take(daily_limit):
        return RewriteOutcome([], "over_daily_cap")
    started = time.monotonic()
    try:
        result, usage = await asyncio.wait_for(
            llm_config.call(
                messages=build_messages(query, n),
                response_format=RewriteResult,
                temperature=0.0,
                scope=SCOPE,
                max_completion_tokens=MAX_COMPLETION_TOKENS,
                max_retries=1,
                return_usage=True,
            ),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        return RewriteOutcome([], "timeout", time.monotonic() - started)
    except Exception as exc:  # budget pause, provider error, bad output: retrieval goes on without
        logger.warning("[RECALL] query rewrite failed: %s", exc)
        return RewriteOutcome([], "error", time.monotonic() - started)
    if isinstance(result, RewriteResult):
        raw = result.variants
    elif isinstance(result, dict):
        raw = result.get("variants", [])
    else:
        raw = []
    variants = clean_variants(raw, query, n)
    tokens = getattr(usage, "total_tokens", None)
    return RewriteOutcome(variants, "ok" if variants else "empty", time.monotonic() - started, tokens)


RRF_K = 60


def merge_arm_lists(
    base: list[Any], extras: list[list[Any]], score_attr: str, mode: str, limit: int, base_weight: float = 1.0
) -> list[Any]:
    """Merge one arm's ranked lists (original query first, then each variant's), best first.

    ``mode="max"``: scores share a scale (dense cosine similarity) — keep each memory's best.
    ``mode="rrf"``: scores do not (keyword rank, graph activation, value rank) — sum 1/(k+rank)
    over the lists; the sum is written back to ``score_attr`` so every later sort sees one scale.
    Ties break toward rows the original query had (by its rank), then by id. Truncated to ``limit``
    (0 = keep all).

    ``base_weight`` scales the original query's votes in ``rrf`` mode. With the default 1.0 every
    variant counts as much as the original, so three variants that agree can push the original
    query's own top hit out of the response. Callers pass the number of variant lists so that the
    original query weighs as much as all variants together. When ``base_weight`` is above 1 the
    original query's first hit is also pinned to the first place (a tie or a close vote count must
    not push it down: the rewrite is there to add candidates, not to replace the user's own best hit).
    """
    lists = [lst for lst in [base, *extras] if lst]
    if not lists:
        return []
    if mode == "max":
        best: dict[str, Any] = {}
        for lst in lists:
            for item in lst:
                cur = best.get(item.id)
                if cur is None or (getattr(item, score_attr) or 0.0) > (getattr(cur, score_attr) or 0.0):
                    best[item.id] = item
        merged = sorted(best.values(), key=lambda r: (-(getattr(r, score_attr) or 0.0), r.id))
    else:
        votes: dict[str, float] = {}
        keep: dict[str, Any] = {}
        for lst in lists:
            weight = base_weight if base and lst is base else 1.0
            for rank, item in enumerate(lst, start=1):
                votes[item.id] = votes.get(item.id, 0.0) + weight / (RRF_K + rank)
                keep.setdefault(item.id, item)
        base_rank = {item.id: rank for rank, item in enumerate(base or [])}
        merged = sorted(keep.values(), key=lambda r: (-votes[r.id], base_rank.get(r.id, len(base_rank) + 1), r.id))
        if base and base_weight > 1.0 and merged[0].id != base[0].id:
            top_hit = next(item for item in merged if item.id == base[0].id)
            merged.remove(top_hit)
            merged.insert(0, top_hit)
            votes[top_hit.id] = max(votes[top_hit.id], votes[merged[1].id])  # written-back scores stay consistent with the order
        for item in merged:
            setattr(item, score_attr, votes[item.id])
    return merged[:limit] if limit > 0 else merged
