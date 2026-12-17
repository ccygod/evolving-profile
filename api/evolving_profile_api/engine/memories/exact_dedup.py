"""Exact-duplicate guard for retain (EP 7.0 M2, E6).

Why the bank holds thousands of byte-identical memories: the host adapters retain a live
session in overlapping batches, and each batch is a NEW document (``codex-batch-<hash>``,
``claude-desktop-batch-<hash>``). Document-level dedup (upsert by ``document_id``, chunk-hash
delta retain) therefore never sees the overlap, extraction re-reads the same turns, and the
same fact text is inserted again — then consolidation folds every copy into the same
observation, inflating its ``proof_count`` as if the user had said it N times.

The guard drops an extracted fact before it is written when a memory in the same bank already
has exactly the same text and fact type AND comes from the same provenance: an overlapping
session id, the same source content hash, or the same source document. Identical text from a
different session is kept: that is an independent mention, not a re-import.

"A memory" includes superseded ones (review A1, 2026-12-17): an old value A that was superseded
by B is still the same statement from the same session. Counting only live rows let an
overlapping batch re-insert A as a fresh, live row (and, being "newer", even supersede B on the
next pass). ``EVOLVING_PROFILE_API_EXACT_DEDUP_INCLUDE_SUPERSEDED=0`` restores the live-only
lookup.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any

_SESSION_KEYS = ("session_ids", "session_id")
_HASH_KEYS = ("source_content_sha256", "content_sha256")
_DOC_KEYS = ("source_document_id",)


@dataclass(frozen=True)
class Provenance:
    sessions: frozenset[str]
    hashes: frozenset[str]
    docs: frozenset[str]

    def overlaps(self, other: "Provenance") -> bool:
        return bool(self.sessions & other.sessions or self.hashes & other.hashes or self.docs & other.docs)


def _values(meta: dict[str, Any], keys: tuple[str, ...]) -> frozenset[str]:
    out: set[str] = set()
    for key in keys:
        raw = meta.get(key)
        if raw is None:
            continue
        if isinstance(raw, (list, tuple, set)):
            items = [str(x) for x in raw]
        else:
            text = str(raw).strip()
            if text.startswith("["):
                try:
                    items = [str(x) for x in json.loads(text)]
                except ValueError:
                    items = [text]
            else:
                items = text.split(",")
        out.update(i.strip() for i in items if i and i.strip())
    return frozenset(out)


def provenance(metadata: Any, document_id: str | None = None) -> Provenance:
    meta = metadata if isinstance(metadata, dict) else {}
    if isinstance(metadata, str):
        try:
            meta = json.loads(metadata) or {}
        except ValueError:
            meta = {}
    docs = set(_values(meta, _DOC_KEYS))
    if document_id:
        docs.add(str(document_id))
    return Provenance(_values(meta, _SESSION_KEYS), _values(meta, _HASH_KEYS), frozenset(docs))


def normalize(text: str | None) -> str:
    return str(text or "").strip()


def duplicate_mask(
    new_items: list[tuple[str, str, Provenance]],
    existing: list[tuple[str, str, Provenance]],
) -> list[bool]:
    """For each ``(text, fact_type, provenance)`` in ``new_items``: True if it is a re-import.

    ``existing`` are live rows of the bank with one of the texts. Earlier items of the same
    batch count as existing for later ones, so one batch cannot insert the same fact twice.
    """
    seen: dict[tuple[str, str], list[Provenance]] = {}
    for text, fact_type, prov in existing:
        seen.setdefault((normalize(text), fact_type), []).append(prov)
    mask: list[bool] = []
    for text, fact_type, prov in new_items:
        key = (normalize(text), fact_type)
        dup = any(prov.overlaps(p) for p in seen.get(key, []))
        mask.append(dup)
        if not dup:
            seen.setdefault(key, []).append(prov)
    return mask


ENV_INCLUDE_SUPERSEDED = "EVOLVING_PROFILE_API_EXACT_DEDUP_INCLUDE_SUPERSEDED"


def include_superseded() -> bool:
    """Whether superseded rows count as "already stored" (default on; see the module docstring)."""
    return os.environ.get(ENV_INCLUDE_SUPERSEDED, "1").strip().lower() not in ("0", "false", "no", "off")


async def fetch_existing(pool: Any, fq_table, bank_id: str, texts: list[str]) -> list[tuple[str, str, Provenance]]:
    wanted = sorted({normalize(t) for t in texts if normalize(t)})
    if not wanted:
        return []
    live_only = "" if include_superseded() else " AND superseded_by_id IS NULL"
    sql = (
        f"SELECT text, fact_type, metadata, document_id FROM {fq_table('memory_units')} "
        f"WHERE bank_id = $1 AND btrim(text) = ANY($2::text[]){live_only}"
    )
    if hasattr(pool, "acquire"):
        async with pool.acquire() as conn:
            rows = await conn.fetch(sql, bank_id, wanted)
    else:
        rows = await pool.fetch(sql, bank_id, wanted)
    return [(r["text"], r["fact_type"], provenance(r["metadata"], r["document_id"])) for r in rows]
