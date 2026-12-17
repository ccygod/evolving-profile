"""Online supersession pass (EP 7.0 M2, E1/E7): find, adjudicate and record superseded values.

Runs at the end of a consolidation job, when ``memory_supersession_enabled`` is on. That is
deliberate: a consolidation job is already background work under the daily token guard
(``set_background_work(True)`` in the task runner, so the model router pauses it at the
``downgrade`` tier) and every call through its ``llm_config`` is metered in ``llm_requests``.
Nothing here talks to a model endpoint directly.

Per pass it looks at a bounded number of recent raw facts that have not been checked yet:

1. deterministic pre-screen (:mod:`.supersession_rules`) — typed claims, shared non-hub
   subject entity, same attribute, different value; facts without a claim are marked checked
   and cost nothing;
2. one model call per surviving pair (capped per fact and per pass), structured output
   supersede / conflict / coexist;
3. the authority + recency gate, then :mod:`.supersession_store` writes;
4. derived observations of a superseded fact are marked ``ep_needs_review`` (E7).
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from .source_authority import classify_source_authority
from .supersession_rules import (
    CandidatePair,
    MemoryRow,
    attribute_keyword_regex,
    candidate_pair,
    decide,
    effective_known_at,
    extract_claims,
)
from .supersession_store import (
    META_SUPERSESSION_CHECKED_AT,
    apply_coexist,
    apply_conflict,
    apply_supersession,
    mark_checked,
    mark_dependents_for_review,
    mark_mental_model_entries_for_review,
    new_batch_id,
)

logger = logging.getLogger(__name__)

DEFAULT_PASS_LIMIT = 50  # facts examined per pass
DEFAULT_LOOKBACK_DAYS = 14  # the online pass only looks at recent facts; the backlog is E3's
DEFAULT_HUB_MENTIONS = 1000  # entities mentioned more often than this do not identify a subject
DEFAULT_PAIRS_PER_FACT = 3
DEFAULT_MODEL_CALLS_PER_PASS = 30


class SupersessionVerdict(BaseModel):
    verdict: Literal["supersede", "conflict", "coexist"] = Field(
        description="supersede: B replaces A as the current value of the same attribute of the same subject. "
        "conflict: same subject and attribute, values contradict, and it is unclear which is current. "
        "coexist: different subjects/attributes, B adds detail, or both were true at their own times."
    )
    reason: str = Field(default="", description="One short sentence.")


ADJUDICATION_PROMPT = """You check whether a newer memory REPLACES an older one.

Older memory A (known at {old_at}, source: {old_auth}):
{old_text}

Newer memory B (known at {new_at}, source: {new_auth}):
{new_text}

A deterministic check found that both mention the same subject ({subjects}) and the same
attribute ({attribute}) with different values ({old_value} vs {new_value}).

Answer:
- "supersede" only if A and B state the value of the SAME attribute of the SAME subject, the
  values cannot both be current, and B is the later/updated value (e.g. a revised total price,
  a rescheduled date, a newer current version).
- "coexist" if they are about different subjects, different attributes, if B merely adds
  detail, or if each was true at its own time (separate events, history, plans vs. outcomes).
- "conflict" if they clash but you cannot tell which one is current.
If A also contains other information that B does not cover and that is still valid (another
attribute, another item, more context), answer "coexist": replacing A would hide that part.
Return JSON with "verdict" and a one-sentence "reason"."""


@dataclass
class PassStats:
    batch_id: str
    examined: int = 0
    with_claims: int = 0
    candidate_pairs: int = 0
    model_calls: int = 0
    superseded: int = 0
    conflicts: int = 0
    coexist: int = 0
    reviews_marked: int = 0
    errors: int = 0
    decisions: list[dict[str, Any]] = field(default_factory=list)


def _meta(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def row_to_memory(row: Any) -> MemoryRow:
    meta = _meta(row["metadata"])
    level, _basis = classify_source_authority(row["text"], meta, row["fact_type"])
    known = effective_known_at(row["mentioned_at"], row["created_at"], meta)
    return MemoryRow(
        id=str(row["id"]),
        text=row["text"] or "",
        fact_type=row["fact_type"],
        known_at=known,
        authority=level,
        metadata=meta,
        occurred_start=row.get("occurred_start") if hasattr(row, "get") else None,
    )


_ROW_COLS = "mu.id, mu.text, mu.fact_type, mu.metadata, mu.mentioned_at, mu.created_at, mu.occurred_start"


async def find_candidate_pairs(
    conn, fq_table, *, bank_id: str, fact: MemoryRow, hub_mentions: int = DEFAULT_HUB_MENTIONS, limit: int = 40
) -> list[CandidatePair]:
    """Older-or-newer live raw facts that pass the deterministic pre-screen against ``fact``."""
    claims = extract_claims(fact.text)
    if not claims:
        return []
    pattern = attribute_keyword_regex([c.attribute for c in claims])
    rows = await conn.fetch(
        f"""
        SELECT {_ROW_COLS}, array_agg(DISTINCT e.canonical_name) AS subjects
        FROM {fq_table("unit_entities")} ue_self
        JOIN {fq_table("entities")} e ON e.id = ue_self.entity_id AND e.mention_count <= $3
        JOIN {fq_table("unit_entities")} ue ON ue.entity_id = ue_self.entity_id AND ue.unit_id <> ue_self.unit_id
        JOIN {fq_table("memory_units")} mu ON mu.id = ue.unit_id
        WHERE ue_self.unit_id = $1 AND mu.bank_id = $2
          AND mu.fact_type IN ('world', 'experience')
          AND mu.superseded_by_id IS NULL
          AND mu.text ~* $4
        GROUP BY mu.id
        ORDER BY COALESCE(mu.mentioned_at, mu.created_at) DESC
        LIMIT $5
        """,
        uuid.UUID(fact.id),
        bank_id,
        hub_mentions,
        pattern,
        limit,
    )
    pairs: list[CandidatePair] = []
    for row in rows:
        other = row_to_memory(row)
        pair = candidate_pair(fact, other, list(row["subjects"] or []))
        if pair is not None:
            pairs.append(pair)
    return pairs


def adjudication_prompt(pair: CandidatePair) -> str:
    """The exact prompt the online pass and the backlog adjudicator send (one template)."""
    return ADJUDICATION_PROMPT.format(
        old_at=pair.old.known_at,
        old_auth=pair.old.authority,
        old_text=pair.old.text[:1200],
        new_at=pair.new.known_at,
        new_auth=pair.new.authority,
        new_text=pair.new.text[:1200],
        subjects=", ".join(pair.shared_subjects[:3]),
        attribute=pair.attribute,
        old_value=pair.old_value,
        new_value=pair.new_value,
    )


async def adjudicate(llm_config: Any, pair: CandidatePair, *, raise_errors: bool = False) -> SupersessionVerdict | None:
    """One budget-metered model call; None when the call fails (the fact is retried later).

    ``raise_errors=True`` (backlog adjudication) lets provider/budget exceptions through, so
    the caller can tell "budget paused, stop and resume later" from "this pair failed".
    An unparseable answer is still ``None`` either way.
    """
    prompt = adjudication_prompt(pair)
    try:
        result = await llm_config.call(
            messages=[{"role": "user", "content": prompt}],
            response_format=SupersessionVerdict,
            temperature=0.0,
            scope="supersession_adjudication",
            max_completion_tokens=200,
        )
    except Exception as exc:
        logger.warning("[SUPERSESSION] adjudication failed for %s -> %s: %s", pair.old.id, pair.new.id, exc)
        if raise_errors:
            raise
        return None
    if isinstance(result, SupersessionVerdict):
        return result
    if isinstance(result, dict):
        try:
            return SupersessionVerdict.model_validate(result)
        except Exception:
            return None
    return None


async def record_decision(
    conn,
    fq_table,
    *,
    bank_id: str,
    pair: CandidatePair,
    verdict: str | None,
    model_reason: str,
    decided_by: str,
    batch_id: str,
    stats: PassStats,
    record_coexist: bool = False,
) -> str:
    """Gate the verdict (:func:`decide`) and write it. ``record_coexist`` also stores a coexist
    verdict on both rows (backlog adjudication, so a re-run does not ask again)."""
    decision = decide(pair, verdict, model_reason)
    stats.decisions.append(
        {"old": pair.old.id, "new": pair.new.id, "attribute": pair.attribute, "action": decision.action, "reason": decision.reason}
    )
    if decision.action == "supersede":
        res = await apply_supersession(
            conn,
            fq_table,
            bank_id=bank_id,
            old_id=pair.old.id,
            new_id=pair.new.id,
            new_known_at=pair.new.known_at,
            reason=decision.reason,
            basis=pair.basis(),
            decided_by=decided_by,
            batch_id=batch_id,
        )
        chained_from: str | None = None
        if not res.applied and res.reason == "already_superseded" and chain_follow_enabled():
            # Same batch, A -> B already written and the verdict says C replaces A too: the value
            # moved on again, so B -> C is the missing link (A keeps its direct successor B).
            res, chained_from = await _follow_chain(
                conn, fq_table, bank_id=bank_id, pair=pair, reason=decision.reason, decided_by=decided_by, batch_id=batch_id
            )
        if res.applied:
            stats.superseded += 1
            stale_id = chained_from or pair.old.id
            stats.reviews_marked += len(
                await mark_dependents_for_review(conn, fq_table, bank_id=bank_id, superseded_ids=[stale_id], batch_id=batch_id)
            )
            stats.reviews_marked += await mark_mental_model_entries_for_review(
                conn, fq_table, bank_id=bank_id, superseded_ids=[stale_id], batch_id=batch_id
            )
        else:
            return _not_written(stats, res.reason, "supersede")
    elif decision.action == "conflict":
        res = await apply_conflict(
            conn, fq_table, bank_id=bank_id, a_id=pair.old.id, b_id=pair.new.id, reason=decision.reason, batch_id=batch_id
        )
        if res.applied:
            stats.conflicts += 1
        else:
            return _not_written(stats, res.reason, "conflict")
    else:
        stats.coexist += 1
        if record_coexist:
            await apply_coexist(conn, fq_table, bank_id=bank_id, a_id=pair.old.id, b_id=pair.new.id, batch_id=batch_id)
    return decision.action


def chain_follow_enabled() -> bool:
    import os

    return os.environ.get("EVOLVING_PROFILE_API_SUPERSESSION_CHAIN", "1").strip().lower() not in ("0", "false", "no", "off")


def honest_actions_enabled() -> bool:
    import os

    return os.environ.get("EVOLVING_PROFILE_API_SUPERSESSION_HONEST_ACTION", "1").strip().lower() not in ("0", "false", "no", "off")


def _not_written(stats: PassStats, reason: str, intended: str) -> str:
    """The verdict said ``intended`` but nothing was written: say so in the record, not ``intended``."""
    if not honest_actions_enabled():
        return intended
    if stats.decisions:
        stats.decisions[-1].update(action=f"skipped:{reason}", intended=intended, written=False)
    return f"skipped:{reason}"


async def _follow_chain(conn, fq_table, *, bank_id: str, pair, reason: str, decided_by: str, batch_id: str):
    """Walk ``pair.old``'s successors to the tail; link the tail to ``pair.new`` when it is older.

    Returns ``(WriteResult, tail_id | None)``; a result that is not applied carries the reason the
    chain was not extended (``already_chained`` when the tail already is ``pair.new``).
    """
    from .supersession_store import WriteResult

    mu = fq_table("memory_units")
    cur = str(pair.old.id)
    seen = {cur}
    for _ in range(25):
        row = await conn.fetchrow(
            f"SELECT id, superseded_by_id, mentioned_at, created_at, metadata FROM {mu} WHERE bank_id = $1 AND id = $2",
            bank_id,
            uuid.UUID(cur),
        )
        if row is None:
            return WriteResult(False, "chain_broken"), None
        nxt = row["superseded_by_id"]
        if nxt is None:
            tail, tail_known = cur, effective_known_at(row["mentioned_at"], row["created_at"], _meta(row["metadata"]))
            break
        nxt = str(nxt)
        if nxt in seen:  # self reference = retracted, or a cycle: nothing to extend
            return WriteResult(False, "already_superseded"), None
        if nxt == str(pair.new.id):
            return WriteResult(False, "already_chained"), None
        seen.add(nxt)
        cur = nxt
    else:
        return WriteResult(False, "chain_too_long"), None
    if tail == str(pair.new.id):
        return WriteResult(False, "already_chained"), None
    if tail_known is not None and pair.new.known_at is not None and pair.new.known_at <= tail_known:
        return WriteResult(False, "already_superseded"), None
    res = await apply_supersession(
        conn,
        fq_table,
        bank_id=bank_id,
        old_id=tail,
        new_id=pair.new.id,
        new_known_at=pair.new.known_at,
        reason=f"chain via {pair.old.id}: {reason}"[:500],
        basis=pair.basis(),
        decided_by=decided_by,
        batch_id=batch_id,
    )
    return res, (tail if res.applied else None)


def _already_conflicting(pair: CandidatePair) -> bool:
    """A pair already annotated as conflicting is not re-adjudicated (no repeated model calls)."""
    from .lifecycle import META_CONFLICT_WITH

    old_c = str(pair.old.metadata.get(META_CONFLICT_WITH) or "").split(",")
    new_c = str(pair.new.metadata.get(META_CONFLICT_WITH) or "").split(",")
    return pair.new.id in old_c or pair.old.id in new_c


async def run_supersession_pass(
    pool: Any,
    fq_table,
    *,
    bank_id: str,
    llm_config: Any,
    limit: int = DEFAULT_PASS_LIMIT,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    hub_mentions: int = DEFAULT_HUB_MENTIONS,
    pairs_per_fact: int = DEFAULT_PAIRS_PER_FACT,
    max_model_calls: int = DEFAULT_MODEL_CALLS_PER_PASS,
) -> PassStats:
    stats = PassStats(batch_id=new_batch_id("online"))
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT {_ROW_COLS} FROM {fq_table("memory_units")} mu
            WHERE mu.bank_id = $1 AND mu.fact_type IN ('world', 'experience')
              AND mu.superseded_by_id IS NULL
              AND NOT (COALESCE(mu.metadata, '{{}}'::jsonb) ? '{META_SUPERSESSION_CHECKED_AT}')
              AND mu.created_at >= now() - make_interval(days => $2)
            ORDER BY mu.created_at
            LIMIT $3
            """,
            bank_id,
            lookback_days,
            limit,
        )
    for row in rows:
        fact = row_to_memory(row)
        retry_later = False
        try:
            async with pool.acquire() as conn:
                # A4: the list is a snapshot from the start of the pass; an earlier verdict of this
                # pass may have superseded this fact since. A hidden fact is not a successor.
                if await conn.fetchval(
                    f"SELECT superseded_by_id FROM {fq_table('memory_units')} WHERE bank_id = $1 AND id = $2",
                    bank_id,
                    uuid.UUID(fact.id),
                ) is not None:
                    continue
                stats.examined += 1
                pairs = await find_candidate_pairs(conn, fq_table, bank_id=bank_id, fact=fact, hub_mentions=hub_mentions)
            if pairs:
                stats.with_claims += 1
            pairs = [p for p in pairs if not _already_conflicting(p)]
            for pair in pairs[:pairs_per_fact]:
                stats.candidate_pairs += 1
                if stats.model_calls >= max_model_calls:
                    retry_later = True
                    break
                stats.model_calls += 1
                verdict = await adjudicate(llm_config, pair)
                if verdict is None:
                    retry_later = True  # budget paused / provider error: look again next pass
                    break
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        await record_decision(
                            conn,
                            fq_table,
                            bank_id=bank_id,
                            pair=pair,
                            verdict=verdict.verdict,
                            model_reason=verdict.reason,
                            decided_by="model:supersession_adjudication",
                            batch_id=stats.batch_id,
                            stats=stats,
                        )
        except Exception as exc:
            stats.errors += 1
            retry_later = True
            logger.warning("[SUPERSESSION] fact %s skipped: %s", fact.id, exc)
        if not retry_later:
            async with pool.acquire() as conn:
                await mark_checked(conn, fq_table, bank_id=bank_id, unit_ids=[fact.id])
        if stats.model_calls >= max_model_calls and retry_later:
            break
    logger.info(
        "[SUPERSESSION] bank=%s batch=%s examined=%d pairs=%d calls=%d superseded=%d conflicts=%d coexist=%d reviews=%d errors=%d",
        bank_id,
        stats.batch_id,
        stats.examined,
        stats.candidate_pairs,
        stats.model_calls,
        stats.superseded,
        stats.conflicts,
        stats.coexist,
        stats.reviews_marked,
        stats.errors,
    )
    return stats


def known_at(row: Any) -> datetime | None:
    return row["mentioned_at"] or row["created_at"]
