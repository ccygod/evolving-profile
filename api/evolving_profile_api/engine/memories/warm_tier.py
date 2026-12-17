"""Warm-tier interplay for API writes (EP 7.0).

``memory_unit_warm`` (created by the tiering job, and by migration ``b8d2e4f6a1c3`` in a fresh
install) keeps the embedding of a unit that moved to the warm tier; the unit row itself then has
``embedding IS NULL`` and ``metadata.memory_tier = 'warm'``. Two API write paths used to undo that:

* consolidation UPDATE of a warm observation wrote a fresh vector back into ``memory_units`` —
  the row became hot again while its warm record stayed (the "161 residual vectors" found in the
  warm table). Fixed here: a warm unit keeps its NULL vector, and the new vector goes to the warm
  copy so ``restore`` brings back a current one;
* a unit deleted by any path left its warm record behind (orphan). Fixed by the foreign key the
  migration adds (``ON DELETE CASCADE``).

Switch: ``EVOLVING_PROFILE_API_WARM_KEEP_COLD`` (default on — a pure defect fix, and a no-op for a
unit that is not warm).
"""

from __future__ import annotations

import os

WARM_TABLE = "memory_unit_warm"


def keep_cold_enabled() -> bool:
    return os.environ.get("EVOLVING_PROFILE_API_WARM_KEEP_COLD", "1").strip().lower() not in ("0", "false", "no", "off")


def embedding_assignment(param: str = "$2") -> str:
    """SQL for ``SET embedding = ...`` in an UPDATE of ``memory_units``: keep the stored vector of a warm unit."""
    if keep_cold_enabled():
        return f"CASE WHEN COALESCE(metadata->>'memory_tier', '') = 'warm' THEN embedding ELSE {param}::vector END"
    return f"{param}::vector"


async def refresh_warm_copy(conn, fq_table, unit_id, embedding_literal: str | None) -> bool:
    """Put the new vector into the unit's warm record (if it has one). Never raises; True when updated."""
    if not keep_cold_enabled() or embedding_literal is None:
        return False
    try:
        table = fq_table(WARM_TABLE)
        if await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table) is not True:
            return False
        status = await conn.execute(
            f"UPDATE {table} w SET embedding = $2::vector "
            f"FROM {fq_table('memory_units')} u WHERE w.unit_id = $1 AND u.id = w.unit_id AND u.embedding IS NULL",
            unit_id,
            embedding_literal,
        )
        return str(status).endswith(" 1")
    except Exception:  # best effort: the warm copy is a convenience, never a reason to fail a write
        return False
