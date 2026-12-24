"""When a mental model is out of date, and when bringing it up to date is worth a model call.

``always`` (default) keeps the original rule: any memory written in the model's scope since its last
refresh makes it stale and refreshes it. An untagged model has the whole bank in scope, so on an active
bank every model is stale all the time and is rewritten as often as its rate limit allows, read or not.

``on_demand`` separates the two questions.

* A model is **out of date** when a memory it was built from no longer stands (replaced, merged,
  withdrawn, deleted, edited; see :mod:`.memories.source_changes`). That is what ``is_stale`` then
  reports. New memories alone do not make a page wrong; they are counted and shown.
* A **refresh is due** when there is a reason (a source changed, or enough related evidence arrived) and
  somebody benefits (the model was read or delivered recently, or its last refresh is long ago).

"Related" is measured against the model itself: a new memory counts when it is at least as close to the
document as the median memory the document cites, so no similarity constant has to be tuned per topic or
per embedding model. Reads are taken from the audit log (action :data:`READ_ACTION`).

Switch: ``EVOLVING_PROFILE_API_MENTAL_MODEL_REFRESH_POLICY`` = ``always`` | ``on_demand``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from .reflect.retractions import based_on_fact_ids

# ``memory_engine`` imports this module while it is itself being imported, and the ``memories`` package
# imports the engine; the functions below that need the package import it when they run.
if TYPE_CHECKING:
    from .memories.source_changes import SourceChange

logger = logging.getLogger(__name__)

ENV_POLICY = "EVOLVING_PROFILE_API_MENTAL_MODEL_REFRESH_POLICY"

READ_ACTION = "read_mental_model"
#: A read keeps a model worth refreshing for this long; must stay below the audit log's retention.
READ_WINDOW = timedelta(days=7)
#: Without any read, a model with a reason to change is still refreshed this long after the last time.
UNREAD_REFRESH_AGE = timedelta(days=7)
#: Enough related evidence: this share of the memories the document cites, and never fewer than the floor.
EVIDENCE_SHARE = 0.25
EVIDENCE_FLOOR = 10
#: Newest memories compared per model; a model behind by more than this has enough evidence anyway.
EVIDENCE_SCAN_LIMIT = 10_000

State = Literal["current", "new_evidence", "source_changed"]


def on_demand() -> bool:
    return os.environ.get(ENV_POLICY, "always").strip().lower() == "on_demand"


@dataclass(frozen=True)
class Freshness:
    last_refreshed_at: datetime | None
    changes: list["SourceChange"] = field(default_factory=list)
    new_evidence: int = 0
    evidence_needed: int = EVIDENCE_FLOOR
    last_read_at: datetime | None = None

    @property
    def state(self) -> State:
        if self.changes:
            return "source_changed"
        return "new_evidence" if self.new_evidence >= self.evidence_needed else "current"

    @property
    def actionable(self) -> bool:
        """A refresh now would change something. An observation still waiting for its own rewrite is not
        enough: the refresh would read the outdated text again, and its rewrite will count as a change."""
        return any(c.kind != "outdated" for c in self.changes) or self.new_evidence >= self.evidence_needed

    def due(self, now: datetime) -> bool:
        if self.last_refreshed_at is None:
            return True
        if not self.actionable:
            return False
        read = self.last_read_at is not None and now - self.last_read_at <= READ_WINDOW
        return read or now - self.last_refreshed_at >= UNREAD_REFRESH_AGE

    def notice(self) -> str | None:
        """What a reader has to know before using the page as a present-tense statement."""
        if not self.changes:
            return None
        return (
            f"来源已变，可能过时：这份内容引用的 {len(self.changes)} 条记录已被取代、撤下、合并、删除或改写，"
            "内容尚未更新；涉及相关说法时以更新的记录为准。"
        )

    def payload(self, now: datetime) -> dict[str, Any]:
        return {
            "state": self.state,
            "notice": self.notice(),
            "changed_sources": [{"id": c.source_id, "change": c.kind, "current_id": c.successor_id} for c in self.changes],
            "new_evidence": self.new_evidence,
            "evidence_needed": self.evidence_needed,
            "last_read_at": self.last_read_at.isoformat() if self.last_read_at else None,
            "refresh_due": self.due(now),
        }


async def _last_reads(conn: Any, fq_table: Callable[[str], str], bank_id: str) -> dict[str, datetime]:
    rows = await conn.fetch(
        f"SELECT metadata->>'mental_model_id' AS id, max(started_at) AS at FROM {fq_table('audit_log')} "
        f"WHERE action = $1 AND bank_id = $2 AND started_at > $3 AND NOT (metadata ? 'synthetic') GROUP BY 1",
        READ_ACTION,
        bank_id,
        datetime.now(UTC) - READ_WINDOW,
    )
    return {row["id"]: row["at"] for row in rows if row["id"]}


async def _related_since(
    conn: Any, fq_table: Callable[[str], str], bank_id: str, model_id: str, cited: list[str], scope: Any, since: datetime
) -> int:
    """New in-scope memories at least as close to the document as the median memory it cites."""
    from .memories.warm_tier import WARM_TABLE

    params = [*scope.params, since, model_id, cited]
    n = len(scope.params)
    warm = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", fq_table(WARM_TABLE))
    vector = "COALESCE(u.embedding::vector, w.embedding::vector)" if warm else "u.embedding::vector"
    join = f"LEFT JOIN {fq_table(WARM_TABLE)} w ON w.unit_id = u.id" if warm else ""
    units = fq_table("memory_units")
    count = await conn.fetchval(
        f"""
        WITH doc AS (SELECT embedding::vector AS e FROM {fq_table("mental_models")} WHERE bank_id = $1 AND id = ${n + 2}),
        bar AS (
            SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY {vector} <=> doc.e) AS d
            FROM {units} u {join} CROSS JOIN doc WHERE u.id = ANY(${n + 3}::uuid[])
        ),
        fresh AS (
            SELECT id, embedding FROM {units}
            WHERE {" AND ".join(scope.where)} AND updated_at > ${n + 1} AND superseded_by_id IS NULL
            ORDER BY updated_at DESC LIMIT {EVIDENCE_SCAN_LIMIT}
        )
        SELECT count(*) FROM fresh u {join} CROSS JOIN doc CROSS JOIN bar
        WHERE bar.d IS NULL OR {vector} <=> doc.e <= bar.d
        """,
        *params,
    )
    return int(count or 0)


async def assess(conn: Any, fq_table: Callable[[str], str], bank_id: str, rows: list[Any], scope_of: Any) -> dict[str, Freshness]:
    """Freshness of each ``mental_models`` row (id, last_refreshed_at, last_memory_seen_at, reflect_response).

    ``scope_of(row)`` gives the model's memory scope as SQL (``MemoryEngine._build_mm_scope_filter``).
    """
    from .memories.source_changes import aware, find_source_changes, metadata_dict

    cited: dict[str, tuple[list[str], datetime | None]] = {}
    for row in rows:
        based_on = metadata_dict(row["reflect_response"]).get("based_on")
        cited[str(row["id"])] = (based_on_fact_ids(based_on), aware(row["last_refreshed_at"]))
    changes = await find_source_changes(conn, fq_table, bank_id, cited)
    reads = await _last_reads(conn, fq_table, bank_id)
    result = {}
    for row in rows:
        key = str(row["id"])
        ids, refreshed_at = cited[key]
        since = aware(row["last_memory_seen_at"]) or refreshed_at
        count = 0
        if since is not None:
            count = await _related_since(conn, fq_table, bank_id, key, ids, scope_of(row), since)
        result[key] = Freshness(
            last_refreshed_at=refreshed_at,
            changes=changes[key],
            new_evidence=count,
            evidence_needed=max(EVIDENCE_FLOOR, round(EVIDENCE_SHARE * len(ids))),
            last_read_at=aware(reads.get(key)),
        )
    return result


async def replaced_sources(
    conn: Any, fq_table: Callable[[str], str], bank_id: str, cited_ids: list[str]
) -> dict[str, SourceChange]:
    """The cited memories a delta refresh has to take out of the document, by id."""
    from .memories.source_changes import GONE, find_source_changes

    found = await find_source_changes(conn, fq_table, bank_id, {"document": (cited_ids, None)})
    return {c.source_id: c for c in found["document"] if c.kind in GONE and c.kind != "removed"}


def with_replacement(fact: dict[str, Any], change: SourceChange | None) -> dict[str, Any]:
    """A retracted ``based_on`` entry that also says what holds now, for the prompt that corrects the page."""
    if change is None or not change.successor_text:
        return fact
    return {**fact, "text": f"{fact.get('text') or ''} [REPLACED BY: {' '.join(change.successor_text.split())}]"}


#: Added to the correction prompt when at least one fact was replaced rather than removed.
REPLACED_NOTE = (
    "\n\nA fact marked [REPLACED BY: ...] was not withdrawn: its value changed. Where the document states the old "
    "value as current, rewrite that claim with ``replace_block`` to the replacement instead of only removing it. "
    "Leave a passage that already presents the old value as dated history."
)
