"""B4: superseded raw facts are not consolidation candidates.

Review / acceptance fixes, 2026-12-17. Fictional data; test pg0 instance.
"""

import uuid

import pytest

from evolving_profile_api.engine.memories.pg import reads
from evolving_profile_api.engine.memories.supersession_store import rollback_batch, stamp_superseded_unconsolidated
from evolving_profile_api.engine.task_backend import fq_table

from .test_supersession_db import _clean, _insert, flag  # noqa: F401
from .review_fix_helpers import meta, sup_write


# --------------------------------------------------------------------------- B4


@pytest.mark.asyncio
async def test_b4_superseded_facts_are_not_consolidation_candidates(memory, flag):
    bank = "test_review_b4"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        old = await _insert(conn, bank, "示例旧值")
        new = await _insert(conn, bank, "示例新值")
        assert (await sup_write(conn, bank, old, new, "B4")).applied

        async def cand():
            rows = await reads.find_unconsolidated(conn=conn, fq_table=fq_table, bank_id=bank, fact_types=["world"], limit=10)
            n = await reads.count_unconsolidated(conn=conn, fq_table=fq_table, bank_id=bank, fact_types=["world"], scopes=[None], limit=10)
            return {m.unit_id for m in rows}, n

        from evolving_profile_api.engine.consolidation.consolidator import _skip_superseded_candidates

        flag(False)
        assert await cand() == ({old, new}, 2)  # flag off: unchanged
        assert await _skip_superseded_candidates(conn, bank) == 0  # and nothing stamped
        flag(True)
        assert await cand() == ({new}, 1)
        assert await _skip_superseded_candidates(conn, bank) == 1  # the consolidator's entry point
        assert await stamp_superseded_unconsolidated(conn, fq_table, bank_id=bank) == 0  # idempotent
        row = await conn.fetchrow(f"SELECT consolidated_at, metadata FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(old))
        assert row["consolidated_at"] is not None
        async with conn.transaction():
            await rollback_batch(conn, fq_table, bank_id=bank, batch_id="B4")
        row = await conn.fetchrow(f"SELECT consolidated_at FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(old))
        assert row["consolidated_at"] is None  # re-opened for consolidation
        assert "ep_consolidation_skipped_superseded" not in await meta(conn, old)
        await _clean(conn, bank)
