"""E7: review marks follow observations built on observations.

Review / acceptance fixes, 2026-12-17. Fictional data; test pg0 instance.
"""

import uuid

import pytest

from evolving_profile_api.engine.memories.supersession_store import mark_dependents_for_review, rollback_batch
from evolving_profile_api.engine.task_backend import fq_table

from .test_supersession_db import _clean, _insert, _snapshot


# --------------------------------------------------------------------------- E7


@pytest.mark.asyncio
async def test_e7_review_marks_follow_observation_chains(memory):
    bank = "test_review_e7"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        fact = await _insert(conn, bank, "示例事实")
        o1 = await _insert(conn, bank, "示例观察一", fact_type="observation", sources=[fact])
        o2 = await _insert(conn, bank, "示例观察二", fact_type="observation", sources=[o1])
        o3 = await _insert(conn, bank, "示例观察三", fact_type="observation", sources=[o2])
        other = await _insert(conn, bank, "示例无关观察", fact_type="observation")
        # o1 was already flagged by an earlier batch: the walk still passes through it
        await conn.execute(
            f"UPDATE {fq_table('memory_units')} SET metadata = metadata || '{{\"ep_needs_review\": \"true\"}}'::jsonb WHERE id = $1",
            uuid.UUID(o1),
        )
        before = await _snapshot(conn, bank)
        async with conn.transaction():
            marked = await mark_dependents_for_review(conn, fq_table, bank_id=bank, superseded_ids=[fact], batch_id="E7")
        assert set(marked) == {o2, o3}
        assert other not in marked
        async with conn.transaction():
            await rollback_batch(conn, fq_table, bank_id=bank, batch_id="E7")
        assert await _snapshot(conn, bank) == before
        await _clean(conn, bank)
