"""Read-side memory lifecycle: supersession filtering, ``as_of`` reads, result annotation.

EP 7.0 M2, workflow E1/E2/E7. A memory unit carries its lifecycle in two existing columns
(``superseded_by_id``, ``supersession_scope``) plus flat ``ep_*`` keys in ``metadata`` (flat
strings, because the recall response contract is ``dict[str, str]``):

=============================  ==============================================================
``ep_valid_from``              ISO time from which the value held (optional)
``ep_valid_to``                ISO time at which it stopped holding — set when superseded
``ep_superseded_at``           when the superseding value became known (= ``ep_valid_to``)
``ep_supersession_reason``     short reason from the adjudicator / rule
``ep_supersession_basis``      the deterministic evidence (subject, attribute, old → new value)
``ep_supersession_decided_by`` ``rule:exact_duplicate`` / ``model:<scope>`` / ``manual``
``ep_supersession_batch``      batch id, so a batch can be rolled back
``ep_supersedes``              on the NEW row: comma-joined ids it superseded
``ep_supersedes_at``           on the NEW row: when it did
``ep_conflict_with``           comma-joined ids of rows it conflicts with (both kept)
``ep_conflict_reason``         why
``ep_needs_review``            ``"true"`` on a derived memory whose source was superseded
``ep_needs_review_reason``     which source, and why
``ep_source_authority``        see :mod:`.source_authority`
=============================  ==============================================================

"When it was known" is ``COALESCE(mentioned_at, created_at)``: ``mentioned_at`` is the time the
statement was made, ``created_at`` the time EP ingested it (imports of old conversations make
the two differ by months).

How a recall sees the lifecycle is a per-request *view*, held in a context variable so every
retrieval arm — semantic, BM25, temporal (+ its link spreading), graph link expansion — reads
the same view without threading two more parameters through a dozen SQL builders. The arms
append :func:`lifecycle_clause` to their WHERE; it renders to ``""`` when the feature flag is
off and no view was requested, so the SQL is byte-identical to before.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

META_VALID_FROM = "ep_valid_from"
META_VALID_TO = "ep_valid_to"
META_SUPERSEDED_AT = "ep_superseded_at"
META_SUPERSEDED_BY = "ep_superseded_by"
META_SUPERSESSION_REASON = "ep_supersession_reason"
META_SUPERSESSION_BASIS = "ep_supersession_basis"
META_SUPERSESSION_DECIDED_BY = "ep_supersession_decided_by"
META_SUPERSESSION_BATCH = "ep_supersession_batch"
META_SUPERSEDES = "ep_supersedes"
META_SUPERSEDES_AT = "ep_supersedes_at"
META_CONFLICT_WITH = "ep_conflict_with"
META_CONFLICT_REASON = "ep_conflict_reason"
META_NEEDS_REVIEW = "ep_needs_review"
META_NEEDS_REVIEW_REASON = "ep_needs_review_reason"
META_NEEDS_REVIEW_SINCE = "ep_needs_review_since"


@dataclass(frozen=True)
class LifecycleView:
    """How one recall wants to see superseded memories.

    * default — only current memories (``superseded_by_id IS NULL``);
    * ``include_superseded`` — everything, for "what was it before / when did it change";
    * ``as_of`` — the bank as it stood at that instant: known by then, valid then, not yet
      superseded then. A value superseded later IS visible, which is the point.
    """

    include_superseded: bool = False
    as_of: datetime | None = None


_view: ContextVar[LifecycleView | None] = ContextVar("ep_lifecycle_view", default=None)


def supersession_enabled() -> bool:
    """The feature flag (``EVOLVING_PROFILE_API_MEMORY_SUPERSESSION_ENABLED``)."""
    try:
        from ...config import get_config

        return bool(getattr(get_config(), "memory_supersession_enabled", False))
    except Exception:  # config not initialised (bare unit tests): the feature is off
        return False


def set_lifecycle_view(view: LifecycleView | None) -> Token:
    return _view.set(view)


def reset_lifecycle_view(token: Token) -> None:
    _view.reset(token)


def current_lifecycle_view() -> LifecycleView | None:
    return _view.get()


def _ts_literal(value: datetime) -> str:
    """A timestamptz literal. Safe to inline: rendered from a ``datetime``, never from text."""
    if not isinstance(value, datetime):  # defensive: never inline anything else
        raise TypeError("as_of must be a datetime")
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return f"'{value.isoformat()}'::timestamptz"


def _meta_ts(prefix: str, key: str) -> str:
    """``metadata->>key`` as timestamptz, NULL when absent or malformed (never raises)."""
    raw = f"({prefix}metadata->>'{key}')"
    return f"(CASE WHEN pg_input_is_valid({raw}, 'timestamptz') THEN {raw}::timestamptz END)"


def lifecycle_clause(alias: str = "") -> str:
    """WHERE fragment (leading ``AND``) for the current view, or ``""``.

    ``alias`` is the table alias of ``memory_units`` in the calling query (``"mu"``), or empty
    for an unaliased single-table query. With the flag off the default view filters nothing; an
    explicit ``as_of`` is still honoured because only callers that ask for it pass one.
    """
    view = _view.get()
    enabled = supersession_enabled()
    if view is None:
        if not enabled:
            return ""
        view = LifecycleView()
    prefix = f"{alias}." if alias and not alias.endswith(".") else alias
    if view.as_of is not None:
        t = _ts_literal(view.as_of)
        valid_from = _meta_ts(prefix, META_VALID_FROM)
        valid_to = _meta_ts(prefix, META_VALID_TO)
        return (
            f" AND COALESCE({prefix}mentioned_at, {prefix}created_at) <= {t}"
            f" AND ({valid_from} IS NULL OR {valid_from} <= {t})"
            f" AND ({valid_to} IS NULL OR {valid_to} > {t})"
        )
    if view.include_superseded or not enabled:
        return ""
    return f" AND {prefix}superseded_by_id IS NULL"


# --------------------------------------------------------------------------- derived-layer reads
#
# Non-recall reads of observations (curation list, graph browse, bank-stats counts, document
# observation count) used to show retired / superseded observations next to live ones. With
# ``EVOLVING_PROFILE_API_DERIVED_LIFECYCLE_FILTER`` on they hide them by default; the request can
# ask for them back (``include_superseded``). Raw facts are never touched by this filter, and
# lookups by id (``get_memory_unit``, history) and export / cascade-delete paths are unaffected.

ENV_DERIVED_FILTER = "EVOLVING_PROFILE_API_DERIVED_LIFECYCLE_FILTER"

_derived_include_retired: ContextVar[bool] = ContextVar("ep_derived_include_retired", default=False)


def derived_filter_enabled() -> bool:
    """On when ``EVOLVING_PROFILE_API_DERIVED_LIFECYCLE_FILTER`` is set, AND whenever the
    supersession chain is on (B5, review 2026-12-17): with the chain on, consolidation keeps
    withdrawn observations as marked rows instead of deleting them, so every derived-layer read
    has to hide them — otherwise they show up as current in lists, graph and stats while the
    scope counts (which follow the chain flag) hide them, and the two numbers disagree."""
    import os

    if os.environ.get(ENV_DERIVED_FILTER, "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    return supersession_enabled()


def set_derived_include_retired(value: bool) -> Token:
    """Bind whether the current non-recall read wants retired observations too."""
    return _derived_include_retired.set(bool(value))


def reset_derived_include_retired(token: Token) -> None:
    _derived_include_retired.reset(token)


def retired_observation_clause(alias: str = "", *, force_hide: bool = False) -> str:
    """WHERE fragment (leading ``AND``) hiding retired observations; ``""`` when off / requested.

    Only observations are filtered (``fact_type <> 'observation' OR superseded_by_id IS NULL``).
    ``force_hide`` ignores the request flag (counts that must always agree with the default view).
    """
    if not derived_filter_enabled():
        return ""
    if _derived_include_retired.get() and not force_hide:
        return ""
    prefix = f"{alias}." if alias and not alias.endswith(".") else alias
    return f" AND ({prefix}fact_type <> 'observation' OR {prefix}superseded_by_id IS NULL)"


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat()
    return str(value)


def lifecycle_annotations(
    *,
    text: str | None,
    fact_type: str | None,
    metadata: dict[str, Any] | None,
    superseded_by_id: Any = None,
) -> dict[str, str]:
    """The ``ep_*`` keys a recall result should carry (flat strings).

    Everything already written on the row is passed through; what the read path adds is the
    source-authority level (computed when the row was never backfilled) and, for a superseded
    row, the id it was superseded by.
    """
    from .source_authority import META_SOURCE_AUTHORITY, META_SOURCE_AUTHORITY_BASIS, classify_source_authority

    meta = dict(metadata or {})
    out: dict[str, str] = {}
    for key, value in meta.items():
        if isinstance(key, str) and key.startswith("ep_") and value is not None:
            out[key] = value if isinstance(value, str) else str(value)
    level, basis = classify_source_authority(text, meta, fact_type)
    out[META_SOURCE_AUTHORITY] = level
    out.setdefault(META_SOURCE_AUTHORITY_BASIS, basis)
    if superseded_by_id:
        out[META_SUPERSEDED_BY] = str(superseded_by_id)
    return out


async def annotate_recall_results(pool: Any, bank_id: str, facts: list[Any], fq_table) -> None:
    """Merge lifecycle annotations into each recall result's ``metadata`` (in place).

    One query for the whole result set. Needed even though the semantic/BM25 arms select
    ``metadata``: the graph arms do not, and the superseded-by column is never selected.
    Best-effort — an annotation failure must not fail the recall.
    """
    import json
    import uuid as _uuid

    ids = []
    for fact in facts:
        try:
            ids.append(_uuid.UUID(str(fact.id)))
        except (ValueError, AttributeError):
            continue
    if not ids:
        return
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT id, text, fact_type, metadata, superseded_by_id FROM {fq_table('memory_units')} "
                f"WHERE bank_id = $1 AND id = ANY($2::uuid[])",
                bank_id,
                ids,
            )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("[LIFECYCLE] recall annotation skipped: %s", exc)
        return
    by_id = {}
    for row in rows:
        meta = row["metadata"]
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError:
                meta = {}
        by_id[str(row["id"])] = lifecycle_annotations(
            text=row["text"], fact_type=row["fact_type"], metadata=meta, superseded_by_id=row["superseded_by_id"]
        )
    for fact in facts:
        extra = by_id.get(str(fact.id))
        if not extra:
            continue
        merged = dict(fact.metadata or {})
        merged.update(extra)
        fact.metadata = merged


def iso_or_none(value: Any) -> str | None:
    return _iso(value)
