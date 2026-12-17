"""B8: rollback rebuilds conflict reason, supersedes-at, validity end and checked marks.

Review / acceptance fixes, 2026-12-17. Fictional data; test pg0 instance.
"""

from datetime import timedelta

import pytest

from evolving_profile_api.engine.memories.supersession_store import apply_conflict, rollback_batch
from evolving_profile_api.engine.task_backend import fq_table

from .test_supersession_db import T0, _clean, _insert
from .review_fix_helpers import meta, sup, sup_write


# --------------------------------------------------------------------------- B8


@pytest.mark.asyncio
async def test_b8_rollback_rebuilds_reason_time_validity_and_checked(memory):
    bank = "test_review_b8"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        x = await _insert(conn, bank, "示例甲", metadata={"ep_supersession_checked_at": "2026-07-01T00:00:00+00:00"})
        y = await _insert(conn, bank, "示例乙")
        z = await _insert(conn, bank, "示例丙")
        old = await _insert(conn, bank, "示例旧", metadata={"ep_valid_to": "2026-06-30T00:00:00+00:00"})
        old2 = await _insert(conn, bank, "示例旧二")
        async with conn.transaction():
            await apply_conflict(conn, fq_table, bank_id=bank, a_id=x, b_id=y, reason="first reason", batch_id="P1")
            await apply_conflict(conn, fq_table, bank_id=bank, a_id=x, b_id=z, reason="second reason", batch_id="P2")
        assert (await meta(conn, x))["ep_conflict_reason"] == "second reason"
        await sup_write(conn, bank, old, x, "P1", when=T0)
        await sup_write(conn, bank, old2, x, "P2", when=T0 + timedelta(days=5))
        assert (await meta(conn, x))["ep_supersedes_at"].startswith("2026-07-06")

        async with conn.transaction():
            await rollback_batch(conn, fq_table, bank_id=bank, batch_id="P2")
        mx = await meta(conn, x)
        assert mx["ep_conflict_reason"] == "first reason" and mx["ep_conflict_with"] == y
        assert mx["ep_supersedes"] == old and mx["ep_supersedes_at"].startswith("2026-07-01")
        assert "ep_supersession_checked_at" not in mx  # looked at again by the online pass

        async with conn.transaction():
            await rollback_batch(conn, fq_table, bank_id=bank, batch_id="P1")
        mo = await meta(conn, old)
        assert mo["ep_valid_to"] == "2026-06-30T00:00:00+00:00" and "ep_valid_to_prev" not in mo
        assert await sup(conn, old) is None
        mx = await meta(conn, x)
        assert not any(k.startswith(("ep_conflict", "ep_supersedes")) for k in mx)
        await _clean(conn, bank)
