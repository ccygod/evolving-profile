"""Write side of the memory lifecycle: supersede, conflict, review marks, and batch rollback.

Every write here obeys the same discipline (PRD principles 5 and "irreversible must be
reversible"):

* the raw layer is append-only — no row is deleted and no ``text`` is rewritten;
* the only things written are ``superseded_by_id`` / ``supersession_scope`` (when previously
  NULL), ``proof_count`` on a duplicate keeper, and ``ep_*`` keys in ``metadata``;
* every write carries a batch id in the row itself, so :func:`rollback_batch` can undo one
  batch from the database alone — no side journal is needed (a journal file is still written
  by the backfill tool, for audit);
* ``updated_at`` is NOT touched: it drives the mental-model delta refresh, and a lifecycle mark
  is not new content.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .lifecycle import (
    META_CONFLICT_REASON,
    META_CONFLICT_WITH,
    META_NEEDS_REVIEW,
    META_NEEDS_REVIEW_REASON,
    META_NEEDS_REVIEW_SINCE,
    META_SUPERSEDED_AT,
    META_SUPERSEDED_BY,
    META_SUPERSEDES,
    META_SUPERSEDES_AT,
    META_SUPERSESSION_BASIS,
    META_SUPERSESSION_BATCH,
    META_SUPERSESSION_DECIDED_BY,
    META_SUPERSESSION_REASON,
    META_VALID_TO,
    iso_or_none,
)

logger = logging.getLogger(__name__)

META_SUPERSESSION_RECORDED_AT = "ep_supersession_recorded_at"
META_SUPERSESSION_SCOPE = "ep_supersession_scope"
META_SUPERSEDES_LOG = "ep_supersedes_log"  # "old_id@batch,..." on the newer row
META_CONFLICT_LOG = "ep_conflict_log"  # "other_id@batch,..."
META_NEEDS_REVIEW_BATCH = "ep_needs_review_batch"
META_PROOF_MERGE_LOG = "ep_proof_merge_log"  # "batch:before_count,..." on a duplicate keeper
META_SUPERSESSION_CHECKED_AT = "ep_supersession_checked_at"
#: B8 (review 2026-12-17): per-entry side records, so a rollback can rebuild the derived keys
#: from what is left instead of leaving the rolled-back batch's values behind. Each is a JSON
#: object (stored as a string: metadata values are flat strings) keyed by the log entry
#: (``other_id@batch``).
META_CONFLICT_REASONS = "ep_conflict_reasons"
META_SUPERSEDES_TIMES = "ep_supersedes_times"
#: B8: a value of ``ep_valid_to`` that was on the row before this module superseded it.
META_VALID_TO_PREV = "ep_valid_to_prev"
#: A2: on a duplicate keeper, the latest time an equally authoritative copy from another
#: session restated it (``batch|copy_id|iso`` entries, newest wins). Readers that order values
#: by "when known" use it (see :func:`.supersession_rules.effective_known_at`).
META_LAST_AFFIRMED_AT = "ep_last_affirmed_at"
META_AFFIRMED_LOG = "ep_affirmed_log"
#: B4: an unconsolidated raw fact the consolidator skipped because it was superseded; the value
#: is the supersession batch. A rollback of that batch makes the fact consolidatable again.
META_CONSOLIDATION_SKIPPED = "ep_consolidation_skipped_superseded"
#: "other_id@batch,..." — a model looked at this pair and found both values true (backlog
#: adjudication only; it is what makes a re-run skip the pair without another model call).
META_COEXIST_LOG = "ep_coexist_log"

SCOPE_VALUE = "value"
SCOPE_DUPLICATE = "duplicate"
#: E5 (consolidation is append-only): an observation the consolidator withdrew without naming a
#: successor. ``superseded_by_id`` points at the row itself so every reader that already filters
#: ``superseded_by_id IS NULL`` hides it; nothing follows the chain, so the self-reference is safe.
SCOPE_RETRACTED = "retracted"
#: E5: an observation folded into another by semantic dedup; ``superseded_by_id`` = the keeper.
SCOPE_MERGED = "merged"
META_RETIRED_REASON = "ep_retired_reason"

_SUPERSESSION_KEYS = (
    "ep_retired_reason",
    META_VALID_TO,
    META_SUPERSEDED_AT,
    META_SUPERSEDED_BY,
    META_SUPERSESSION_REASON,
    META_SUPERSESSION_BASIS,
    META_SUPERSESSION_DECIDED_BY,
    META_SUPERSESSION_BATCH,
    META_SUPERSESSION_RECORDED_AT,
    META_SUPERSESSION_SCOPE,
)


def new_batch_id(prefix: str) -> str:
    return f"{prefix}:{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}:{uuid.uuid4().hex[:8]}"


def _meta(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _split(value: Any) -> list[str]:
    return [p for p in str(value or "").split(",") if p]


def _json_map(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        return {str(k): str(v) for k, v in value.items()}
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return {str(k): str(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}
    return {}


def _dump_map(value: dict[str, str]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _log_ids(log: list[str]) -> str:
    seen: list[str] = []
    for entry in log:
        ident = entry.split("@", 1)[0]
        if ident and ident not in seen:
            seen.append(ident)
    return ",".join(seen)


@dataclass
class WriteResult:
    applied: bool
    reason: str = ""
    touched_ids: list[str] = field(default_factory=list)


async def _lock_rows(conn, fq_table, bank_id: str, ids: list[str]) -> dict[str, Any]:
    rows = await conn.fetch(
        f"SELECT id, superseded_by_id, supersession_scope, proof_count, metadata, fact_type "
        f"FROM {fq_table('memory_units')} WHERE bank_id = $1 AND id = ANY($2::uuid[]) ORDER BY id FOR UPDATE",
        bank_id,
        [uuid.UUID(str(i)) for i in ids],
    )
    return {str(r["id"]): r for r in rows}


async def _merge_meta(conn, fq_table, bank_id: str, unit_id: str, patch: dict[str, Any], remove: list[str] | None = None):
    remove = remove or []
    await conn.execute(
        f"UPDATE {fq_table('memory_units')} SET metadata = (COALESCE(metadata, '{{}}'::jsonb) - $3::text[]) || $4::jsonb "
        f"WHERE bank_id = $1 AND id = $2",
        bank_id,
        uuid.UUID(unit_id),
        remove,
        json.dumps(patch, ensure_ascii=False),
    )


async def apply_supersession(
    conn,
    fq_table,
    *,
    bank_id: str,
    old_id: str,
    new_id: str,
    new_known_at: datetime | None,
    reason: str,
    basis: str,
    decided_by: str,
    batch_id: str,
    scope: str = SCOPE_VALUE,
    merge_proof: str | None = None,
    affirmed_at: datetime | None = None,
) -> WriteResult:
    """Mark ``old_id`` superseded by ``new_id``. Run inside the caller's transaction.

    ``merge_proof`` (duplicates only): ``"max"`` keeps the keeper's proof_count at the larger of
    the two (a re-import is not new evidence), ``"sum"`` adds them (independent mentions).
    ``affirmed_at`` (duplicates only): the copy restated the keeper at that time; recorded on the
    keeper as ``ep_last_affirmed_at`` when later than what it already has.

    The successor is always a current row (A4, review 2026-12-17). When ``new_id`` has itself
    been superseded since the verdict was made, its chain is followed to the current tail and
    ``old_id`` is attached THERE (the value moved on; pointing at a hidden row would leave the
    value with no visible bearer). The walk refuses when it meets ``old_id`` (any cycle length),
    a withdrawn row (self reference), a loop, or more than :data:`CHAIN_WALK_LIMIT` links.
    Because ``old_id`` must be current too, every write keeps the chain a forest whose roots are
    the current values, so no cycle can be formed here.
    """
    if str(old_id) == str(new_id):
        return WriteResult(False, "self")
    rows = await _lock_rows(conn, fq_table, bank_id, [old_id, new_id])
    old, new = rows.get(str(old_id)), rows.get(str(new_id))
    if old is None or new is None:
        return WriteResult(False, "missing_row")
    if old["superseded_by_id"] is not None:
        return WriteResult(False, "already_superseded")
    if new["superseded_by_id"] is not None:
        tail, why = await _chain_tail(conn, fq_table, bank_id, str(new_id), avoid=str(old_id))
        if tail is None:
            return WriteResult(False, why)
        tail_rows = await _lock_rows(conn, fq_table, bank_id, [tail])
        new = tail_rows.get(tail)
        if new is None or new["superseded_by_id"] is not None:
            return WriteResult(False, "chain_moved")
        reason = f"via superseded {new_id}: {reason}"
        new_id = tail
    when = iso_or_none(new_known_at) or datetime.now(UTC).isoformat()
    now = datetime.now(UTC).isoformat()
    old_meta = _meta(old["metadata"])
    await conn.execute(
        f"UPDATE {fq_table('memory_units')} SET superseded_by_id = $3, supersession_scope = $4 "
        f"WHERE bank_id = $1 AND id = $2 AND superseded_by_id IS NULL",
        bank_id,
        uuid.UUID(str(old_id)),
        uuid.UUID(str(new_id)),
        scope,
    )
    await _merge_meta(
        conn,
        fq_table,
        bank_id,
        str(old_id),
        {
            META_VALID_TO: when,
            META_SUPERSEDED_AT: when,
            META_SUPERSEDED_BY: str(new_id),
            META_SUPERSESSION_REASON: reason[:500],
            META_SUPERSESSION_BASIS: basis[:500],
            META_SUPERSESSION_DECIDED_BY: decided_by,
            META_SUPERSESSION_BATCH: batch_id,
            META_SUPERSESSION_RECORDED_AT: now,
            META_SUPERSESSION_SCOPE: scope,
            **({META_VALID_TO_PREV: str(old_meta[META_VALID_TO])} if old_meta.get(META_VALID_TO) else {}),
        },
    )
    new_meta = _meta(new["metadata"])
    entry = f"{old_id}@{batch_id}"
    log = _split(new_meta.get(META_SUPERSEDES_LOG)) + [entry]
    times = _json_map(new_meta.get(META_SUPERSEDES_TIMES))
    times[entry] = when
    patch = {
        META_SUPERSEDES_LOG: ",".join(log),
        META_SUPERSEDES: _log_ids(log),
        META_SUPERSEDES_AT: when,
        META_SUPERSEDES_TIMES: _dump_map(times),
    }
    if affirmed_at is not None:
        stamp = iso_or_none(affirmed_at)
        alog = [e for e in str(new_meta.get(META_AFFIRMED_LOG) or "").split(",") if e]
        alog.append(f"{batch_id}|{old_id}|{stamp}")
        patch[META_AFFIRMED_LOG] = ",".join(alog)
        patch[META_LAST_AFFIRMED_AT] = _latest_affirmed(alog)
    if merge_proof in ("max", "sum"):
        before = int(new["proof_count"] or 1)
        add = int(old["proof_count"] or 1)
        after = max(before, add) if merge_proof == "max" else before + add
        if after != before:
            plog = _split(new_meta.get(META_PROOF_MERGE_LOG)) + [f"{batch_id}:{old_id}:{after - before}"]
            patch[META_PROOF_MERGE_LOG] = ",".join(plog)
            await conn.execute(
                f"UPDATE {fq_table('memory_units')} SET proof_count = $3 WHERE bank_id = $1 AND id = $2",
                bank_id,
                uuid.UUID(str(new_id)),
                after,
            )
    await _merge_meta(conn, fq_table, bank_id, str(new_id), patch)
    return WriteResult(True, "superseded", [str(old_id), str(new_id)])


def _latest_affirmed(alog: list[str]) -> str:
    stamps = [e.rsplit("|", 1)[-1] for e in alog if e.count("|") >= 2]
    return max(stamps, key=_sortable_ts) if stamps else ""


def _sortable_ts(value: str) -> datetime:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


#: Longest successor chain :func:`apply_supersession` follows to find the current tail.
CHAIN_WALK_LIMIT = 50


async def _chain_tail(conn, fq_table, bank_id: str, start: str, *, avoid: str) -> tuple[str | None, str]:
    """The current (unsuperseded) end of ``start``'s successor chain, or ``(None, reason)``."""
    cur, seen = start, {start}
    for _ in range(CHAIN_WALK_LIMIT):
        nxt = await conn.fetchval(
            f"SELECT superseded_by_id FROM {fq_table('memory_units')} WHERE bank_id = $1 AND id = $2",
            bank_id,
            uuid.UUID(cur),
        )
        if nxt is None:
            return cur, ""
        nxt = str(nxt)
        if nxt == avoid:
            return None, "would_cycle"
        if nxt == cur:
            return None, "successor_withdrawn"
        if nxt in seen:
            return None, "chain_cycle"
        seen.add(nxt)
        cur = nxt
    return None, "chain_too_long"


async def apply_conflict(
    conn, fq_table, *, bank_id: str, a_id: str, b_id: str, reason: str, batch_id: str
) -> WriteResult:
    """Annotate two rows as conflicting with each other. Both stay visible."""
    rows = await _lock_rows(conn, fq_table, bank_id, [a_id, b_id])
    if str(a_id) not in rows or str(b_id) not in rows:
        return WriteResult(False, "missing_row")
    wrote = False
    for me, other in ((str(a_id), str(b_id)), (str(b_id), str(a_id))):
        meta = _meta(rows[me]["metadata"])
        log = _split(meta.get(META_CONFLICT_LOG))
        if any(e.split("@", 1)[0] == other for e in log):
            continue
        wrote = True
        entry = f"{other}@{batch_id}"
        log.append(entry)
        reasons = _json_map(meta.get(META_CONFLICT_REASONS))
        reasons[entry] = reason[:500]
        await _merge_meta(
            conn,
            fq_table,
            bank_id,
            me,
            {
                META_CONFLICT_LOG: ",".join(log),
                META_CONFLICT_WITH: _log_ids(log),
                META_CONFLICT_REASON: reason[:500],
                META_CONFLICT_REASONS: _dump_map(reasons),
            },
        )
    if not wrote:
        return WriteResult(False, "already_conflicting")
    return WriteResult(True, "conflict", [str(a_id), str(b_id)])


async def retire_observation(
    conn,
    fq_table,
    *,
    bank_id: str,
    observation_id: str,
    superseded_by_id: str | None,
    reason: str,
    decided_by: str = "consolidation",
) -> WriteResult:
    """E5: withdraw an observation by marking it, instead of deleting it (and its history).

    With a successor the row is ``merged`` into it; without one it is ``retracted`` (self
    reference, see :data:`SCOPE_RETRACTED`). The batch id written lets
    :func:`rollback_batch` bring the observation back.
    """
    scope = SCOPE_MERGED if superseded_by_id else SCOPE_RETRACTED
    target = str(superseded_by_id or observation_id)
    batch_id = new_batch_id(f"consolidation-{scope}")
    now = datetime.now(UTC).isoformat()
    patch = {
        META_VALID_TO: now,
        META_SUPERSEDED_AT: now,
        META_SUPERSEDED_BY: target,
        META_SUPERSESSION_REASON: str(reason or "")[:500],
        META_SUPERSESSION_BASIS: f"consolidation {scope}",
        META_SUPERSESSION_DECIDED_BY: decided_by,
        META_SUPERSESSION_BATCH: batch_id,
        META_SUPERSESSION_RECORDED_AT: now,
        META_SUPERSESSION_SCOPE: scope,
        META_RETIRED_REASON: str(reason or "")[:500],
    }
    row = await conn.fetchrow(
        f"UPDATE {fq_table('memory_units')} SET superseded_by_id = $3, supersession_scope = $4, "
        f"metadata = COALESCE(metadata, '{{}}'::jsonb) || $5::jsonb "
        f"WHERE bank_id = $1 AND id = $2 AND fact_type = 'observation' AND superseded_by_id IS NULL RETURNING id",
        bank_id,
        uuid.UUID(str(observation_id)),
        uuid.UUID(target),
        scope,
        json.dumps(patch, ensure_ascii=False),
    )
    if row is None:
        return WriteResult(False, "missing_or_already_superseded")
    if superseded_by_id:
        keeper = await conn.fetchrow(
            f"SELECT metadata FROM {fq_table('memory_units')} WHERE bank_id = $1 AND id = $2 FOR UPDATE",
            bank_id,
            uuid.UUID(target),
        )
        if keeper is not None:
            log = _split(_meta(keeper["metadata"]).get(META_SUPERSEDES_LOG)) + [f"{observation_id}@{batch_id}"]
            await _merge_meta(
                conn,
                fq_table,
                bank_id,
                target,
                {META_SUPERSEDES_LOG: ",".join(log), META_SUPERSEDES: _log_ids(log), META_SUPERSEDES_AT: now},
            )
    await mark_mental_model_entries_for_review(
        conn, fq_table, bank_id=bank_id, superseded_ids=[str(observation_id)], batch_id=batch_id
    )
    return WriteResult(True, scope, [str(observation_id), target])


async def apply_coexist(conn, fq_table, *, bank_id: str, a_id: str, b_id: str, batch_id: str) -> WriteResult:
    """Record that a pair was adjudicated "coexist" (nothing else changes; both stay current)."""
    rows = await _lock_rows(conn, fq_table, bank_id, [a_id, b_id])
    if str(a_id) not in rows or str(b_id) not in rows:
        return WriteResult(False, "missing_row")
    wrote = False
    for me, other in ((str(a_id), str(b_id)), (str(b_id), str(a_id))):
        log = _split(_meta(rows[me]["metadata"]).get(META_COEXIST_LOG))
        if any(e.split("@", 1)[0] == other for e in log):
            continue
        wrote = True
        log.append(f"{other}@{batch_id}")
        await _merge_meta(conn, fq_table, bank_id, me, {META_COEXIST_LOG: ",".join(log)})
    return WriteResult(wrote, "coexist" if wrote else "already_coexist", [str(a_id), str(b_id)])


def already_adjudicated(meta_a: dict[str, Any], id_a: str, meta_b: dict[str, Any], id_b: str) -> str | None:
    """Whether a pair already carries a verdict: ``conflict`` / ``coexist`` / None."""
    for meta, other in ((meta_a, id_b), (meta_b, id_a)):
        if other in _split(meta.get(META_CONFLICT_WITH)) or other in [
            e.split("@", 1)[0] for e in _split(meta.get(META_CONFLICT_LOG))
        ]:
            return "conflict"
    for meta, other in ((meta_a, id_b), (meta_b, id_a)):
        if other in [e.split("@", 1)[0] for e in _split(meta.get(META_COEXIST_LOG))]:
            return "coexist"
    return None


#: How deep :func:`mark_dependents_for_review` follows observations built on observations.
REVIEW_CLOSURE_MAX_DEPTH = 10


async def mark_dependents_for_review(
    conn, fq_table, *, bank_id: str, superseded_ids: list[str], batch_id: str
) -> list[str]:
    """E7: flag observations derived from a superseded source as needing review.

    Transitive (acceptance E7, 2026-12-17): an observation built on a flagged observation is
    flagged too, down to :data:`REVIEW_CLOSURE_MAX_DEPTH` levels. The walk goes THROUGH
    observations that already carry a review mark (their dependents still depend on the stale
    value) but only rows without an existing mark are written, so rollback (which removes the
    keys for this batch) restores exactly the previous state.
    """
    if not superseded_ids:
        return []
    now = datetime.now(UTC).isoformat()
    reason = "source superseded: " + ",".join(str(i) for i in superseded_ids[:5])
    mu = fq_table("memory_units")
    rows = await conn.fetch(
        f"""
        WITH RECURSIVE dep(id, depth) AS (
            SELECT id, 1 FROM {mu}
            WHERE bank_id = $1 AND fact_type = 'observation' AND source_memory_ids && $2::uuid[]
            UNION
            SELECT o.id, dep.depth + 1 FROM {mu} o JOIN dep ON o.source_memory_ids @> ARRAY[dep.id]
            WHERE o.bank_id = $1 AND o.fact_type = 'observation' AND dep.depth < $6
        )
        UPDATE {mu} SET metadata = COALESCE(metadata, '{{}}'::jsonb) ||
            jsonb_build_object('{META_NEEDS_REVIEW}', 'true', '{META_NEEDS_REVIEW_REASON}', $3::text,
                               '{META_NEEDS_REVIEW_SINCE}', $4::text, '{META_NEEDS_REVIEW_BATCH}', $5::text)
        WHERE bank_id = $1 AND id IN (SELECT id FROM dep)
          AND NOT (id = ANY($2::uuid[]))
          AND NOT (COALESCE(metadata, '{{}}'::jsonb) ? '{META_NEEDS_REVIEW}')
        RETURNING id
        """,
        bank_id,
        [uuid.UUID(str(i)) for i in superseded_ids],
        reason[:500],
        now,
        batch_id,
        REVIEW_CLOSURE_MAX_DEPTH,
    )
    return [str(r["id"]) for r in rows]


async def stamp_superseded_unconsolidated(conn, fq_table, *, bank_id: str) -> int:
    """B4: stamp superseded raw facts that were never consolidated as consolidated, so the
    consolidator neither folds them nor keeps counting them as pending. The supersession batch
    is recorded (``ep_consolidation_skipped_superseded``) so :func:`rollback_batch` re-opens them.
    ``updated_at`` is left alone (bookkeeping, like ``mark_consolidated``)."""
    rows = await conn.fetch(
        f"UPDATE {fq_table('memory_units')} SET consolidated_at = now(), "
        f"metadata = COALESCE(metadata, '{{}}'::jsonb) || jsonb_build_object('{META_CONSOLIDATION_SKIPPED}', "
        f"COALESCE(metadata->>'{META_SUPERSESSION_BATCH}', 'unknown')) "
        f"WHERE bank_id = $1 AND consolidated_at IS NULL AND consolidation_failed_at IS NULL "
        f"AND fact_type IN ('experience', 'world') AND superseded_by_id IS NOT NULL RETURNING id",
        bank_id,
    )
    return len(rows)


async def mark_mental_model_entries_for_review(
    conn, fq_table, *, bank_id: str, superseded_ids: list[str], batch_id: str
) -> int:
    """E4/E7: flag mental-model entries whose ``sources`` cite a superseded memory.

    Only ``structured_content`` changes (the entry's ``review``); the rendered markdown and the
    refresh watermark are left alone. Undone by :func:`rollback_batch`. Returns entries flagged.
    """
    if not superseded_ids:
        return 0
    from ..reflect.mm_pages import mark_entries_for_review
    from ..reflect.structured_doc import StructuredDocument

    rows = await conn.fetch(
        f"SELECT id, structured_content FROM {fq_table('mental_models')} "
        f"WHERE bank_id = $1 AND structured_content IS NOT NULL "
        f"AND structured_content::text LIKE ANY($2::text[]) FOR UPDATE",
        bank_id,
        [f"%{i}%" for i in superseded_ids],
    )
    flagged = 0
    for row in rows:
        try:
            doc = StructuredDocument.model_validate(_meta(row["structured_content"]))
        except Exception:  # an unreadable structure is rebuilt on the next refresh
            continue
        ids = mark_entries_for_review(
            doc, {str(i) for i in superseded_ids}, f"source superseded: {','.join(map(str, superseded_ids[:3]))}@{batch_id}"
        )
        if ids:
            flagged += len(ids)
            await conn.execute(
                f"UPDATE {fq_table('mental_models')} SET structured_content = $3::jsonb WHERE bank_id = $1 AND id = $2",
                bank_id,
                row["id"],
                doc.model_dump_json(),
            )
    return flagged


async def mark_checked(conn, fq_table, *, bank_id: str, unit_ids: list[str]) -> None:
    """Record that the online pass looked at these rows (so it does not re-adjudicate them)."""
    if not unit_ids:
        return
    await conn.execute(
        f"UPDATE {fq_table('memory_units')} SET metadata = COALESCE(metadata, '{{}}'::jsonb) || "
        f"jsonb_build_object('{META_SUPERSESSION_CHECKED_AT}', $3::text) WHERE bank_id = $1 AND id = ANY($2::uuid[])",
        bank_id,
        [uuid.UUID(str(i)) for i in unit_ids],
        datetime.now(UTC).isoformat(),
    )


@dataclass
class RollbackReport:
    batch_id: str
    unsuperseded: int = 0
    supersedes_cleaned: int = 0
    proof_restored: int = 0
    conflicts_cleaned: int = 0
    coexist_cleaned: int = 0
    reviews_cleared: int = 0
    mm_entries_cleared: int = 0
    skipped: list[str] = field(default_factory=list)


async def rollback_batch(conn, fq_table, *, bank_id: str, batch_id: str) -> RollbackReport:
    """Undo every lifecycle write tagged with ``batch_id``. Run inside a transaction."""
    rep = RollbackReport(batch_id)
    mu = fq_table("memory_units")
    # 1. superseded rows of this batch
    olds = await conn.fetch(
        f"SELECT id, superseded_by_id, metadata FROM {mu} WHERE bank_id = $1 "
        f"AND metadata->>'{META_SUPERSESSION_BATCH}' = $2 FOR UPDATE",
        bank_id,
        batch_id,
    )
    for row in olds:
        meta = _meta(row["metadata"])
        if row["superseded_by_id"] is not None and str(row["superseded_by_id"]) != str(meta.get(META_SUPERSEDED_BY)):
            rep.skipped.append(f"{row['id']}:superseded_by changed since batch")
            continue
        # B4: a fact the consolidator skipped because of this batch becomes consolidatable again.
        reopen = meta.get(META_CONSOLIDATION_SKIPPED) == batch_id
        await conn.execute(
            f"UPDATE {mu} SET superseded_by_id = NULL, supersession_scope = NULL"
            + (", consolidated_at = NULL" if reopen else "")
            + " WHERE bank_id = $1 AND id = $2",
            bank_id,
            row["id"],
        )
        restore: dict[str, Any] = {}
        if meta.get(META_VALID_TO_PREV):  # B8: a validity end that predates this batch comes back
            restore[META_VALID_TO] = meta[META_VALID_TO_PREV]
        remove = [*_SUPERSESSION_KEYS, META_VALID_TO_PREV, META_SUPERSESSION_CHECKED_AT]
        if reopen:
            remove.append(META_CONSOLIDATION_SKIPPED)
        await _merge_meta(conn, fq_table, bank_id, str(row["id"]), restore, remove=remove)
        rep.unsuperseded += 1
    # 2. newer rows that recorded "supersedes" entries / proof merges in this batch
    tag = f"@{batch_id}"
    news = await conn.fetch(
        f"SELECT id, proof_count, metadata FROM {mu} WHERE bank_id = $1 AND (strpos(metadata->>'{META_SUPERSEDES_LOG}', $2) > 0 "
        f"OR strpos(metadata->>'{META_PROOF_MERGE_LOG}', $3) > 0) FOR UPDATE",
        bank_id,
        tag,
        f"{batch_id}:",
    )
    for row in news:
        meta = _meta(row["metadata"])
        log = [e for e in _split(meta.get(META_SUPERSEDES_LOG)) if not e.endswith(tag)]
        patch: dict[str, Any] = {}
        remove: list[str] = [META_SUPERSESSION_CHECKED_AT]
        times = {k: v for k, v in _json_map(meta.get(META_SUPERSEDES_TIMES)).items() if not k.endswith(tag)}
        if log:
            patch[META_SUPERSEDES_LOG] = ",".join(log)
            patch[META_SUPERSEDES] = _log_ids(log)
            # B8: the "supersedes at" of the entry that is now last (older entries have no time
            # recorded; then the current value stays, as before).
            if times.get(log[-1]):
                patch[META_SUPERSEDES_AT] = times[log[-1]]
        else:
            remove += [META_SUPERSEDES_LOG, META_SUPERSEDES, META_SUPERSEDES_AT]
        if times:
            patch[META_SUPERSEDES_TIMES] = _dump_map(times)
        elif META_SUPERSEDES_TIMES in meta:
            remove.append(META_SUPERSEDES_TIMES)
        alog_all = [e for e in str(meta.get(META_AFFIRMED_LOG) or "").split(",") if e]
        alog = [e for e in alog_all if not e.startswith(f"{batch_id}|")]
        if alog != alog_all:
            if alog:
                patch[META_AFFIRMED_LOG] = ",".join(alog)
                patch[META_LAST_AFFIRMED_AT] = _latest_affirmed(alog)
            else:
                remove += [META_AFFIRMED_LOG, META_LAST_AFFIRMED_AT]
        plog = _split(meta.get(META_PROOF_MERGE_LOG))
        delta = 0
        kept = []
        for entry in plog:
            if entry.startswith(f"{batch_id}:"):
                try:
                    delta += int(entry.rsplit(":", 1)[1])
                except ValueError:
                    pass
            else:
                kept.append(entry)
        if delta:
            await conn.execute(
                f"UPDATE {mu} SET proof_count = GREATEST(1, COALESCE(proof_count, 1) - $3) WHERE bank_id = $1 AND id = $2",
                bank_id,
                row["id"],
                delta,
            )
            rep.proof_restored += 1
        if kept:
            patch[META_PROOF_MERGE_LOG] = ",".join(kept)
        elif plog:
            remove.append(META_PROOF_MERGE_LOG)
        await _merge_meta(conn, fq_table, bank_id, str(row["id"]), patch, remove=remove)
        rep.supersedes_cleaned += 1
    # 3. conflicts
    confs = await conn.fetch(
        f"SELECT id, metadata FROM {mu} WHERE bank_id = $1 AND strpos(metadata->>'{META_CONFLICT_LOG}', $2) > 0 FOR UPDATE",
        bank_id,
        tag,
    )
    for row in confs:
        meta = _meta(row["metadata"])
        log = [e for e in _split(meta.get(META_CONFLICT_LOG)) if not e.endswith(tag)]
        reasons = {k: v for k, v in _json_map(meta.get(META_CONFLICT_REASONS)).items() if not k.endswith(tag)}
        if log:
            patch = {META_CONFLICT_LOG: ",".join(log), META_CONFLICT_WITH: _log_ids(log)}
            remove = [META_SUPERSESSION_CHECKED_AT]
            # B8: the reason of the entry that is now last (entries written before reasons were
            # recorded keep the current reason, as before).
            if reasons.get(log[-1]):
                patch[META_CONFLICT_REASON] = reasons[log[-1]]
            if reasons:
                patch[META_CONFLICT_REASONS] = _dump_map(reasons)
            elif META_CONFLICT_REASONS in meta:
                remove.append(META_CONFLICT_REASONS)
            await _merge_meta(conn, fq_table, bank_id, str(row["id"]), patch, remove=remove)
        else:
            await _merge_meta(
                conn,
                fq_table,
                bank_id,
                str(row["id"]),
                {},
                remove=[META_CONFLICT_LOG, META_CONFLICT_WITH, META_CONFLICT_REASON, META_CONFLICT_REASONS, META_SUPERSESSION_CHECKED_AT],
            )
        rep.conflicts_cleaned += 1
    # 3b. coexist records (backlog adjudication)
    coex = await conn.fetch(
        f"SELECT id, metadata FROM {mu} WHERE bank_id = $1 AND strpos(metadata->>'{META_COEXIST_LOG}', $2) > 0 FOR UPDATE",
        bank_id,
        tag,
    )
    for row in coex:
        log = [e for e in _split(_meta(row["metadata"]).get(META_COEXIST_LOG)) if not e.endswith(tag)]
        if log:
            await _merge_meta(
                conn, fq_table, bank_id, str(row["id"]), {META_COEXIST_LOG: ",".join(log)}, remove=[META_SUPERSESSION_CHECKED_AT]
            )
        else:
            await _merge_meta(conn, fq_table, bank_id, str(row["id"]), {}, remove=[META_COEXIST_LOG, META_SUPERSESSION_CHECKED_AT])
        rep.coexist_cleaned += 1
    # 4. review marks
    res = await conn.fetch(
        f"UPDATE {mu} SET metadata = metadata - ARRAY['{META_NEEDS_REVIEW}','{META_NEEDS_REVIEW_REASON}',"
        f"'{META_NEEDS_REVIEW_SINCE}','{META_NEEDS_REVIEW_BATCH}']::text[] "
        f"WHERE bank_id = $1 AND metadata->>'{META_NEEDS_REVIEW_BATCH}' = $2 RETURNING id",
        bank_id,
        batch_id,
    )
    rep.reviews_cleared = len(res)
    # 5. mental-model entries flagged by this batch
    mms = await conn.fetch(
        f"SELECT id, structured_content FROM {fq_table('mental_models')} WHERE bank_id = $1 "
        f"AND strpos(structured_content::text, $2) > 0 FOR UPDATE",
        bank_id,
        tag,
    )
    if mms:
        from ..reflect.mm_pages import clear_review_batch
        from ..reflect.structured_doc import StructuredDocument

        for row in mms:
            try:
                doc = StructuredDocument.model_validate(_meta(row["structured_content"]))
            except Exception:
                continue
            n = clear_review_batch(doc, batch_id)
            if n:
                rep.mm_entries_cleared += n
                await conn.execute(
                    f"UPDATE {fq_table('mental_models')} SET structured_content = $3::jsonb WHERE bank_id = $1 AND id = $2",
                    bank_id,
                    row["id"],
                    doc.model_dump_json(),
                )
    return rep
