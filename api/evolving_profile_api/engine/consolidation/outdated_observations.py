"""Observations that rest on a replaced fact are rewritten by the ordinary consolidation run.

Supersession marks them (``ep_needs_review``) and nothing ever took the mark up: the observation went on
stating the old value next to the new fact. No queue of its own is added. At the start of a consolidation
the current end of each replaced source is handed back to the consolidator (``consolidated_at = NULL``);
the batch that folds it is shown the outdated observation and which fact replaced which; the UPDATE it
answers with drops the replaced sources and the mark. Each set of replacements is handed back once, so an
observation the model decides to leave alone keeps its mark (readers are told) and costs nothing more.

Switch: ``EVOLVING_PROFILE_API_OUTDATED_OBSERVATION_REBUILD`` (default off: marks are written, not acted on).
"""

from __future__ import annotations

import logging
import os
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..memories.lifecycle import META_NEEDS_REVIEW, META_NEEDS_REVIEW_REASON, META_NEEDS_REVIEW_SINCE
from ..memories.source_changes import META_SOURCES_REPLACED_AT, _rows, classify, current_successors, metadata_dict
from ..memories.supersession_store import (
    META_NEEDS_REVIEW_BATCH,
    META_SUPERSESSION_BATCH,
    SCOPE_DUPLICATE,
    _merge_meta,
    mark_dependents_for_review,
)

logger = logging.getLogger(__name__)

ENV_SWITCH = "EVOLVING_PROFILE_API_OUTDATED_OBSERVATION_REBUILD"
#: On the observation: the facts handed back for it, comma-joined. The same set is not handed back twice.
META_REBUILD_QUEUED = "ep_rebuild_queued"
#: On the observation: the replaced sources its rewrites have dropped (its history keeps the old text).
META_REPLACED_SOURCES = "ep_replaced_sources"
#: Observations handed back per consolidation, newest replacement first; the rest wait for the next one.
REBUILD_LIMIT = 40

_REVIEW_KEYS = (META_NEEDS_REVIEW, META_NEEDS_REVIEW_REASON, META_NEEDS_REVIEW_SINCE, META_NEEDS_REVIEW_BATCH)


def enabled() -> bool:
    return os.environ.get(ENV_SWITCH, "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Outdated:
    """One marked observation: ``replaced`` maps each replaced source to ``(its text, current fact)``."""

    row: Any
    replaced: dict[str, tuple[str, Any]] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return str(self.row["id"])


async def _marked(conn: Any, fq_table: Callable[[str], str], bank_id: str, *, queued_for: list[str] | None) -> list[Outdated]:
    """Marked, current observations with their replaced sources (all, or those handed ``queued_for`` facts)."""
    rows = await conn.fetch(
        f"SELECT id, text, tags, source_memory_ids, occurred_start, occurred_end, mentioned_at, metadata "
        f"FROM {fq_table('memory_units')} WHERE bank_id = $1 AND fact_type = 'observation' "
        f"AND superseded_by_id IS NULL AND metadata ? '{META_NEEDS_REVIEW}' "
        f"AND ($2::text[] IS NULL OR string_to_array(metadata->>'{META_REBUILD_QUEUED}', ',') && $2::text[]) "
        f"ORDER BY metadata->>'{META_NEEDS_REVIEW_SINCE}' DESC, id",
        bank_id,
        queued_for,
    )
    sources = await _rows(conn, fq_table, bank_id, {str(s) for r in rows for s in r["source_memory_ids"] or []})
    replaced = {i: r for i, r in sources.items() if classify(r, since=None) in ("replaced", "merged")}
    ends = await current_successors(conn, fq_table, bank_id, replaced.values())
    found = []
    for row in rows:
        ids = [str(s) for s in row["source_memory_ids"] or []]
        found.append(Outdated(row, {i: (replaced[i]["text"], ends[i]) for i in ids if i in ends}))
    return [item for item in found if item.replaced]


async def _mark_unmarked(conn: Any, fq_table: Callable[[str], str], bank_id: str) -> int:
    """Mark the dependents of every replaced memory, whoever replaced it (a rollback of the batch unmarks)."""
    rows = await conn.fetch(
        f"SELECT id, metadata->>'{META_SUPERSESSION_BATCH}' AS batch FROM {fq_table('memory_units')} "
        f"WHERE bank_id = $1 AND superseded_by_id IS NOT NULL AND supersession_scope IS DISTINCT FROM $2",
        bank_id,
        SCOPE_DUPLICATE,
    )
    by_batch: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        by_batch[row["batch"] or "source-scan"].append(str(row["id"]))
    marked = 0
    for batch, ids in by_batch.items():
        marked += len(await mark_dependents_for_review(conn, fq_table, bank_id=bank_id, superseded_ids=ids, batch_id=batch))
    return marked


async def hand_back_replacements(conn: Any, fq_table: Callable[[str], str], bank_id: str) -> int:
    """Return the facts that replaced a source of a marked observation to the consolidator. How many."""
    async with conn.transaction():
        marked = await _mark_unmarked(conn, fq_table, bank_id)
        facts: set[str] = set()
        handled = 0
        for item in await _marked(conn, fq_table, bank_id, queued_for=None):
            wanted = sorted({str(end["id"]) for _, end in item.replaced.values()})
            done = str(metadata_dict(item.row["metadata"]).get(META_REBUILD_QUEUED) or "").split(",")
            if set(wanted) <= set(done):
                continue
            if handled == REBUILD_LIMIT:
                logger.info("[CONSOLIDATION] bank=%s more outdated observations wait for the next run", bank_id)
                break
            handled += 1
            facts.update(wanted)
            await _merge_meta(conn, fq_table, bank_id, item.id, {META_REBUILD_QUEUED: ",".join(wanted)})
        if facts:
            # Bookkeeping, like every requeue: ``updated_at`` stays.
            await conn.execute(
                f"UPDATE {fq_table('memory_units')} SET consolidated_at = NULL "
                f"WHERE bank_id = $1 AND id = ANY($2::uuid[]) AND fact_type IN ('experience', 'world')",
                bank_id,
                [uuid.UUID(f) for f in facts],
            )
    if marked or facts:
        logger.info(
            "[CONSOLIDATION] bank=%s source changes: %d observation(s) newly marked, %d to rewrite, %d fact(s) handed back",
            bank_id, marked, handled, len(facts),
        )
    return len(facts)


async def outdated_for_facts(
    conn: Any, fq_table: Callable[[str], str], bank_id: str, fact_ids: list[str], scope_tags: list[str]
) -> dict[str, Outdated]:
    """The marked observations a batch of facts was handed back for, within the batch's tag scope."""
    found = await _marked(conn, fq_table, bank_id, queued_for=fact_ids)
    return {item.id: item for item in found if set(scope_tags) <= set(item.row["tags"] or [])}


def add_to_recalls(outdated: dict[str, Outdated], fact_ids: list[str], recalls: list[Any]) -> None:
    """Make sure each fact's recall holds the observations it is to correct (ranking may have missed them)."""
    from ..response_models import MemoryFact

    for fact_id, recall in zip(fact_ids, recalls, strict=True):
        present = {str(obs.id) for obs in recall.results}
        for item in outdated.values():
            if item.id in present or all(str(end["id"]) != fact_id for _, end in item.replaced.values()):
                continue
            times = {k: item.row[k] for k in ("occurred_start", "occurred_end", "mentioned_at")}
            recall.results.append(
                MemoryFact(
                    id=item.id,
                    text=item.row["text"],
                    fact_type="observation",
                    tags=list(item.row["tags"] or []),
                    source_fact_ids=[str(s) for s in item.row["source_memory_ids"] or []],
                    **{k: v.isoformat() if v else None for k, v in times.items()},
                )
            )


def prompt_note(outdated: dict[str, Outdated], fact_codes: dict[str, str], observation_codes: dict[str, str]) -> str:
    """What the consolidation prompt says about them; empty when the batch corrects none."""
    lines = [
        f'- [{observation_codes[item.id]}] rested on: "{" ".join(old.split())}" -> replaced by [{fact_codes[str(end["id"])]}]'
        for item in outdated.values()
        for old, end in item.replaced.values()
        if item.id in observation_codes and str(end["id"]) in fact_codes
    ]
    if not lines:
        return ""
    return (
        "\n\nREPLACED SOURCES: each observation below was built on a fact that a new fact in this batch has since "
        "replaced. UPDATE it, citing that new fact, so that it states what holds now; an earlier value may stay only "
        "as dated history. Keep everything else it says. DELETE it only when nothing else in it still holds. "
        "Leave it alone when its wording never depended on the replaced fact, or it only reports an event as of its "
        "date and claims nothing about the present, or it already states something more recent than the new fact: "
        "never put an older value back.\n" + "\n".join(lines)
    )


def dropped_by_update(item: Outdated | None, new_fact_ids: list[str]) -> set[str]:
    """The replaced sources an UPDATE citing ``new_fact_ids`` has dealt with."""
    if item is None:
        return set()
    return {old for old, (_, end) in item.replaced.items() if str(end["id"]) in set(new_fact_ids)}


def metadata_after_rewrite(metadata: dict[str, str], item: Outdated, dropped: set[str]) -> dict[str, str]:
    """The rewritten observation's metadata: the mark goes once no replaced source is left."""
    result = dict(metadata)
    earlier = [i for i in str(result.get(META_REPLACED_SOURCES) or "").split(",") if i]
    result[META_REPLACED_SOURCES] = ",".join(dict.fromkeys([*earlier, *sorted(dropped)]))
    result[META_SOURCES_REPLACED_AT] = datetime.now(UTC).isoformat()
    if set(item.replaced) <= dropped:
        for key in (*_REVIEW_KEYS, META_REBUILD_QUEUED):
            result.pop(key, None)
    return result
