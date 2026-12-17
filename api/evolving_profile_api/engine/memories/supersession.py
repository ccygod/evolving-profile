"""Scoped supersession edges and tombstone reflux prevention for memory units."""

from __future__ import annotations

import difflib
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

_PUNCT_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def normalize_claim_text(text: str | None) -> str:
    """Normalize text for deterministic claim-reflux similarity comparison."""
    return _PUNCT_RE.sub("", str(text or "")).casefold()


def _char_bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[i : i + 2] for i in range(len(text) - 1)}


def claim_similarity(a: str | None, b: str | None) -> float:
    """Compute similarity between an incoming claim and an overturned tombstone claim.

    Combines character-bigram containment (handles "换更具体的措辞回流" where a
    re-worded or expanded claim contains the core overturned statement) with
    SequenceMatcher ratio.
    """
    na = normalize_claim_text(a)
    nb = normalize_claim_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    bg_a = _char_bigrams(na)
    bg_b = _char_bigrams(nb)
    inter = len(bg_a & bg_b)
    contain = inter / max(1, min(len(bg_a), len(bg_b)))
    jaccard = inter / max(1, len(bg_a | bg_b))
    seq = difflib.SequenceMatcher(None, na, nb, autojunk=False).ratio()
    # Weight containment + sequence so an expanded/more-specific restatement of an
    # overturned claim still scores high without flagging unrelated short strings.
    if min(len(na), len(nb)) >= 8 and (nb in na or na in nb):
        return max(0.88, seq, 0.5 * contain + 0.5 * jaccard)
    return max(seq, 0.65 * contain + 0.35 * jaccard)


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def record_supersession(
    conn: Any,
    *,
    bank_id: str,
    old_memory_id: str | uuid.UUID | None,
    superseded_by_id: str | uuid.UUID | None,
    scope_key: str,
    old_claim_text: str,
    reason: str | None = None,
    effective_from: datetime | str | None = None,
    update_rows: bool = True,
) -> None:
    """Record a scoped supersession edge and a tombstone to prevent claim reflux.

    ``update_rows=False`` writes the tombstone only: the E5 path marks the row itself
    (:func:`.supersession_store.retire_observation`) and must not have its lifecycle scope
    overwritten with the tag scope key used here.
    """
    old_uuid = uuid.UUID(str(old_memory_id)) if old_memory_id else None
    new_uuid = uuid.UUID(str(superseded_by_id)) if superseded_by_id else None
    scope = (scope_key or "global").strip() or "global"
    eff_dt = _parse_dt(effective_from) or datetime.now(timezone.utc)

    if old_uuid is not None and update_rows:
        for table in ("memory_units", "invalidated_memory_units"):
            await conn.execute(
                f"UPDATE public.{table} "
                f"SET superseded_by_id = COALESCE($1, superseded_by_id), "
                f"    supersession_scope = COALESCE($2, supersession_scope) "
                f"WHERE id = $3 AND bank_id = $4",
                new_uuid,
                scope,
                old_uuid,
                bank_id,
            )

    await conn.execute(
        """
        INSERT INTO public.superseded_claim_tombstones
            (bank_id, old_memory_id, superseded_by_id, scope_key, old_claim_text, reason, effective_from)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        """,
        bank_id,
        old_uuid,
        new_uuid,
        scope,
        str(old_claim_text or "")[:4000],
        str(reason)[:1000] if reason else None,
        eff_dt,
    )


def matches_superseded_tombstone(
    claim_text: str,
    scope_key: str,
    occurred_start: datetime | str | None,
    tombstones: list[dict[str, Any]],
    *,
    min_similarity: float = 0.62,
) -> dict[str, Any] | None:
    """Return matching tombstone if `claim_text` is a reflux of an overturned claim in the same scope.

    Different `scope_key` values are never matched (prevents cross-project/client false
    positives). If `occurred_start` is strictly newer than the tombstone's `effective_from`,
    the incoming fact represents a genuine later event and is NOT blocked.
    """
    norm_scope = (scope_key or "global").strip() or "global"
    claim_dt = _parse_dt(occurred_start)
    best: dict[str, Any] | None = None
    best_score = 0.0
    for ts in tombstones:
        ts_scope = (str(ts.get("scope_key") or "global")).strip() or "global"
        if ts_scope != norm_scope:
            continue
        eff_dt = _parse_dt(ts.get("effective_from"))
        if claim_dt is not None and eff_dt is not None and claim_dt > eff_dt:
            continue
        score = claim_similarity(claim_text, ts.get("old_claim_text"))
        if score >= min_similarity and score > best_score:
            best_score = score
            best = {**ts, "similarity": round(score, 4)}
    return best


async def fetch_bank_tombstones(pool_or_conn: Any, bank_id: str) -> list[dict[str, Any]]:
    """Fetch active superseded claim tombstones for a bank (best-effort, non-blocking)."""
    if not pool_or_conn or not bank_id:
        return []
    sql = (
        "SELECT old_memory_id, superseded_by_id, scope_key, old_claim_text, reason, effective_from "
        "FROM public.superseded_claim_tombstones WHERE bank_id = $1"
    )
    try:
        if hasattr(pool_or_conn, "acquire"):
            async with pool_or_conn.acquire() as conn:
                rows = await conn.fetch(sql, bank_id)
        else:
            rows = await pool_or_conn.fetch(sql, bank_id)
        return [dict(r) for r in rows] if rows else []
    except Exception as exc:
        logger.debug("Skipping tombstone fetch for bank %s: %s", bank_id, exc)
        return []


def filter_extracted_against_tombstones(
    extracted_facts: list[Any],
    processed_facts: list[Any],
    tombstones: list[dict[str, Any]],
    remap_causal: Any = None,
) -> tuple[list[Any], list[Any], list[dict[str, Any]]]:
    """Drop extracted/processed fact pairs that match an overturned tombstone in the same scope.

    ``remap_causal`` (the retain orchestrator's ``_remap_causal_relations``) re-points the
    survivors' causal relations onto the shortened sequence. Without it (the pre-E5 call) the
    relations keep their original ordinals — the known defect, kept only with the flag off.
    """
    if not tombstones or not extracted_facts or len(extracted_facts) != len(processed_facts):
        return extracted_facts, processed_facts, []
    kept_ex: list[Any] = []
    kept_pr: list[Any] = []
    suppressed: list[dict[str, Any]] = []
    retained_index_by_original: list[int | None] = []
    for ef, pf in zip(extracted_facts, processed_facts):
        tags = sorted(str(t) for t in (getattr(pf, "tags", None) or []) if t)
        scope_key = "|".join(tags) if tags else "global"
        hit = matches_superseded_tombstone(
            getattr(pf, "fact_text", ""),
            scope_key,
            getattr(pf, "occurred_start", None),
            tombstones,
        )
        if hit is not None:
            suppressed.append({
                "fact_text": getattr(pf, "fact_text", "")[:160],
                "scope_key": scope_key,
                "superseded_by_id": str(hit.get("superseded_by_id") or ""),
                "similarity": hit.get("similarity"),
            })
            logger.info(
                "[SUPERSESSION] Blocked refluxed claim in scope=%s (sim=%.3f, superseded_by=%s): %s",
                scope_key,
                hit.get("similarity") or 0.0,
                hit.get("superseded_by_id"),
                getattr(pf, "fact_text", "")[:120],
            )
            retained_index_by_original.append(None)
            continue
        retained_index_by_original.append(len(kept_pr))
        kept_ex.append(ef)
        kept_pr.append(pf)
    if suppressed and remap_causal is not None:
        # Causal relations address facts by ordinal; dropping a fact shifts every later ordinal.
        remapped = remap_causal([getattr(pf, "causal_relations", None) or [] for pf in processed_facts], retained_index_by_original)
        for ef, pf, relations in zip(kept_ex, kept_pr, remapped):
            ef.causal_relations = relations
            pf.causal_relations = relations
    return kept_ex, kept_pr, suppressed
