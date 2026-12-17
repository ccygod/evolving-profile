"""A4: a successor is always a current row; no cycle of any length.

Review / acceptance fixes, 2026-12-17. Fictional data; test pg0 instance.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from evolving_profile_api.engine.memories.supersession_pass import SupersessionVerdict, run_supersession_pass
from evolving_profile_api.engine.task_backend import fq_table

from .test_supersession_db import T0, _clean, _entity, _insert
from .review_fix_helpers import meta, sup, sup_write


# --------------------------------------------------------------------------- A4


@pytest.mark.asyncio
async def test_a4_successor_is_always_current_and_no_cycle_of_any_length(memory):
    bank = "test_review_a4"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        a, b, c, d, e, f = [await _insert(conn, bank, f"示例节点{i}") for i in range(6)]
        assert (await sup_write(conn, bank, a, b, "A4")).applied
        assert (await sup_write(conn, bank, b, c, "A4")).applied
        # C -> A would close A->B->C->A: refused
        res = await sup_write(conn, bank, c, a, "A4")
        assert not res.applied and res.reason == "would_cycle"
        # D -> A (A hidden): attached to the current tail C
        res = await sup_write(conn, bank, d, a, "A4")
        assert res.applied and await sup(conn, d) == c
        assert (await meta(conn, d))["ep_supersession_reason"].startswith(f"via superseded {a}")
        # a withdrawn row (self reference) is not a successor
        await conn.execute(f"UPDATE {fq_table('memory_units')} SET superseded_by_id = id WHERE id = $1", uuid.UUID(e))
        res = await sup_write(conn, bank, f, e, "A4")
        assert not res.applied and res.reason == "successor_withdrawn"
        # 2-point cycle still refused
        res = await sup_write(conn, bank, c, b, "A4")
        assert not res.applied and res.reason == "would_cycle"
        await _clean(conn, bank)


class _FakeLLM:
    def __init__(self):
        self.calls = 0

    async def call(self, messages, response_format=None, **kwargs):
        self.calls += 1
        return SupersessionVerdict(verdict="supersede", reason="fake")


@pytest.mark.asyncio
async def test_a4_online_pass_rereads_pointer_before_each_fact(memory):
    bank = "test_review_a4_online"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        now = datetime.now(UTC)
        # created first but stated later -> processed first, supersedes the second row
        f1 = await _insert(conn, bank, "示例项目总价调整为50万元", when=T0 + timedelta(days=5), created=now - timedelta(hours=2))
        f2 = await _insert(conn, bank, "示例项目总价为45万元", when=T0, created=now - timedelta(hours=1))
        await _entity(conn, bank, "示例项目", [f1, f2])
    llm = _FakeLLM()
    stats = await run_supersession_pass(pool, fq_table, bank_id=bank, llm_config=llm)
    assert stats.superseded == 1 and llm.calls == 1 and stats.examined == 1
    async with pool.acquire() as conn:
        assert await sup(conn, f2) == f1
        await _clean(conn, bank)
