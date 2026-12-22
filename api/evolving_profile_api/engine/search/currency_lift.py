"""Lift the freshest related memories into view when the question asks how things are *now*.

Neither the fused order nor the head reranker weighs dates: 100 days are worth about 5% of a
score, so a value from three months ago outranks last night's replacement ("which port is the
console on now", "do we still use X"). Supersession marks do not help here -- they need the same
typed attribute on both rows, which 0.5% of new facts carry.

Re-sorting everything by date hurts questions whose old answer is still right, so the change is
bounded: for a question with an explicit "now" cue, the best ``KEEP`` results stay where they are
and at most ``LIFT`` recent results from the pool move up directly behind them. Nothing is dropped.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

KEEP = 3
LIFT = 2
POOL = 100
MAX_AGE_DAYS = 45.0
HALFLIFE_DAYS = 30.0
RRF_K = 60

_NOW_CUE = re.compile(
    r"现在|目前|当前|如今|眼下|现行|最新|还在(?:用|跑|运行|做)|还(?:用|能用|有效)(?:吗|不|么)?"
    r"|\b(?:now|currently|current|latest|nowadays|still)\b",
    re.IGNORECASE,
)


def asks_current_state(query: str | None) -> bool:
    return bool(_NOW_CUE.search(query or ""))


def _age_days(sr: Any, now: datetime) -> float | None:
    r = sr.retrieval
    when = r.occurred_start or r.mentioned_at or r.occurred_end
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (now - when).total_seconds() / 86400)


def lift_recent(scored_results: list, now: datetime) -> int:
    """Move up to ``LIFT`` recent results behind the first ``KEEP``, in place. Returns how many moved.

    Weights are handed out again in the new order (as ``head_rerank.apply_order`` does), so later
    stages that sort or cut by weight see it.
    """
    pool = scored_results[:POOL]
    if len(pool) <= KEEP + LIFT:
        return 0
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    recent = []
    for rank, sr in enumerate(pool):
        age = _age_days(sr, now)
        if rank >= KEEP and age is not None and age <= MAX_AGE_DAYS:
            recent.append(((0.5 + 0.5 ** (age / HALFLIFE_DAYS)) / (RRF_K + rank + 1), -rank))
    # Recent results already directly behind the head count as lifted: they need no move.
    already = {-r for _, r in recent if -r < KEEP + LIFT}
    picks = [-r for _, r in sorted(recent, reverse=True) if -r not in already][:LIFT]
    if not picks:
        return 0
    chosen = set(picks)
    order = list(range(KEEP)) + picks + [i for i in range(KEEP, len(pool)) if i not in chosen]
    weights = sorted((sr.weight for sr in pool), reverse=True)
    reordered = [pool[i] for i in order]
    for sr, weight in zip(reordered, weights):
        sr.weight = weight
    scored_results[: len(pool)] = reordered
    return len(picks)
