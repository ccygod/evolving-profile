"""What became of the memories a derived document or observation was built from.

Consumes the result of supersession, never decides it: everything here reads the row as it stands
(``superseded_by_id`` / ``supersession_scope``, a missing row, ``edited_at``), so it works the same
whichever writer replaced, withdrew, merged or deleted the memory, and a rollback of that write is
seen just as directly. Nothing has to be hooked into those writers.

An exact duplicate folded into its keeper is not a change: the sentence is still in the bank.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from .lifecycle import META_NEEDS_REVIEW
from .pg.reads import _as_uuids
from .supersession_store import CHAIN_WALK_LIMIT, SCOPE_DUPLICATE, SCOPE_MERGED

#: On an observation: when it was last rewritten because one of its sources had been replaced.
META_SOURCES_REPLACED_AT = "ep_sources_replaced_at"

ChangeKind = Literal["removed", "replaced", "merged", "withdrawn", "edited", "rebuilt", "outdated"]

#: The memory no longer stands as a statement of its own. The other kinds leave a current row behind.
GONE: frozenset[str] = frozenset({"removed", "replaced", "merged", "withdrawn"})


@dataclass(frozen=True)
class SourceChange:
    """One cited memory that is not what it was. ``successor_*`` is the current end of its chain."""

    source_id: str
    kind: ChangeKind
    successor_id: str | None = None
    successor_text: str | None = None


def metadata_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def aware(value: Any) -> datetime | None:
    """A timestamp in any stored form as an aware datetime, None when there is none."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def classify(row: Any, *, since: datetime | None) -> ChangeKind | None:
    """How one cited row changed (None: it stands). ``since`` is when the citing document was written."""
    if row is None:
        return "removed"
    successor = row["superseded_by_id"]
    if successor is not None:
        scope = row["supersession_scope"]
        if scope == SCOPE_DUPLICATE:
            return None
        if str(successor) == str(row["id"]):
            return "withdrawn"
        return "merged" if scope == SCOPE_MERGED else "replaced"
    meta = metadata_dict(row["metadata"])
    if since is not None:
        edited, rebuilt = aware(row["edited_at"]), aware(meta.get(META_SOURCES_REPLACED_AT))
        if edited is not None and edited > since:
            return "edited"
        if rebuilt is not None and rebuilt > since:
            return "rebuilt"
    if str(meta.get(META_NEEDS_REVIEW) or "").lower() == "true":
        return "outdated"
    return None


async def _rows(conn: Any, fq_table: Callable[[str], str], bank_id: str, ids: Iterable[str]) -> dict[str, Any]:
    wanted = _as_uuids(list(ids))
    if not wanted:
        return {}
    rows = await conn.fetch(
        f"SELECT id, text, superseded_by_id, supersession_scope, edited_at, metadata "
        f"FROM {fq_table('memory_units')} WHERE bank_id = $1 AND id = ANY($2::uuid[])",
        bank_id,
        wanted,
    )
    return {str(row["id"]): row for row in rows}


async def current_successors(
    conn: Any, fq_table: Callable[[str], str], bank_id: str, rows: Iterable[Any]
) -> dict[str, Any]:
    """``{superseded id: row at the current end of its chain}``; ids whose chain ends nowhere are left out."""
    cursor = {str(r["id"]): str(r["superseded_by_id"]) for r in rows if r["superseded_by_id"] is not None}
    found: dict[str, Any] = {}
    known: dict[str, Any] = {}
    for _ in range(CHAIN_WALK_LIMIT):
        if not cursor:
            break
        known.update(await _rows(conn, fq_table, bank_id, set(cursor.values()) - set(known)))
        following: dict[str, str] = {}
        for start, at in cursor.items():
            row = known.get(at)
            if row is None:
                continue
            if row["superseded_by_id"] is None:
                found[start] = row
            elif str(row["superseded_by_id"]) != at:
                following[start] = str(row["superseded_by_id"])
        cursor = following
    return found


async def find_source_changes(
    conn: Any,
    fq_table: Callable[[str], str],
    bank_id: str,
    cited: dict[str, tuple[list[str], datetime | None]],
) -> dict[str, list[SourceChange]]:
    """Changes among the memories each document cites: ``{key: (cited ids, written at)}`` in, by key out."""
    rows = await _rows(conn, fq_table, bank_id, {i for ids, _ in cited.values() for i in ids})
    kinds = {key: {i: classify(rows.get(i), since=since) for i in ids} for key, (ids, since) in cited.items()}
    gone = {i for by_id in kinds.values() for i, kind in by_id.items() if kind in ("replaced", "merged")}
    successors = await current_successors(conn, fq_table, bank_id, [rows[i] for i in gone])

    def change(source_id: str, kind: ChangeKind) -> SourceChange:
        successor = successors.get(source_id)
        if successor is None:
            return SourceChange(source_id, kind)
        return SourceChange(source_id, kind, str(successor["id"]), successor["text"])

    return {key: [change(i, kind) for i, kind in by_id.items() if kind is not None] for key, by_id in kinds.items()}
