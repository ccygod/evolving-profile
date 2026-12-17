"""Derived-layer (observation) reads hide retired / superseded rows when the filter is on.

Covers the curation list, graph browse and bank-stats counts. Fictional texts; test pg0 instance.
"""

import uuid

import pytest

from evolving_profile_api.engine.db_utils import acquire_with_retry
from evolving_profile_api.engine.memories import lifecycle
from evolving_profile_api.engine.memories.pg import curation, graph, reads
from evolving_profile_api.engine.task_backend import fq_table

from .test_supersession_db import _clean, _insert

BANK = "test_derived_filter"


async def _setup(conn):
    await _clean(conn, BANK)
    live = await _insert(conn, BANK, "示例观察：项目进入测试阶段", fact_type="observation")
    retired = await _insert(conn, BANK, "示例观察：项目处于设计阶段", fact_type="observation")
    raw = await _insert(conn, BANK, "示例事实：团队有三个人", fact_type="world")
    await conn.execute(
        f"UPDATE {fq_table('memory_units')} SET superseded_by_id = $2, supersession_scope = 'merged' WHERE id = $1",
        uuid.UUID(retired),
        uuid.UUID(live),
    )
    # a superseded RAW fact must never be touched by this filter
    raw_old = await _insert(conn, BANK, "示例事实：团队有两个人", fact_type="world")
    await conn.execute(
        f"UPDATE {fq_table('memory_units')} SET superseded_by_id = $2 WHERE id = $1", uuid.UUID(raw_old), uuid.UUID(raw)
    )
    return live, retired, raw, raw_old


async def _ids_list(conn, **kw):
    out = await curation.list_memory_units(conn=conn, ops=None, fq_table=fq_table, bank_id=BANK, **kw)
    return {i["id"] for i in out["items"]}, out["total"]


@pytest.mark.asyncio
async def test_off_by_default_shows_everything(memory, monkeypatch):
    monkeypatch.delenv(lifecycle.ENV_DERIVED_FILTER, raising=False)
    backend = await memory._get_backend()
    async with acquire_with_retry(backend) as conn:
        live, retired, raw, raw_old = await _setup(conn)
        ids, total = await _ids_list(conn)
        assert ids == {live, retired, raw, raw_old} and total == 4
        counts = await reads.count_memories(conn=conn, fq_table=fq_table, bank_id=BANK, exclude_retired_observations=True)
        assert counts == {"observation": 2, "world": 2}
        await _clean(conn, BANK)


@pytest.mark.asyncio
async def test_on_hides_retired_observations_only(memory, monkeypatch):
    monkeypatch.setenv(lifecycle.ENV_DERIVED_FILTER, "1")
    backend = await memory._get_backend()
    async with acquire_with_retry(backend) as conn:
        live, retired, raw, raw_old = await _setup(conn)
        ids, total = await _ids_list(conn)
        assert ids == {live, raw, raw_old} and total == 3  # retired observation gone, raw facts kept

        tok = lifecycle.set_derived_include_retired(True)
        try:
            ids, total = await _ids_list(conn)
        finally:
            lifecycle.reset_derived_include_retired(tok)
        assert ids == {live, retired, raw, raw_old} and total == 4

        page = await graph.graph_units(conn=conn, fq_table=fq_table, bank_id=BANK)
        assert {str(u["id"]) for u in page["units"]} == {live, raw, raw_old} and page["total"] == 3

        counts = await reads.count_memories(conn=conn, fq_table=fq_table, bank_id=BANK, exclude_retired_observations=True)
        assert counts == {"observation": 1, "world": 2}
        # bookkeeping callers keep the full count
        assert await reads.count_memories(conn=conn, fq_table=fq_table, bank_id=BANK) == {"observation": 2, "world": 2}
        await _clean(conn, BANK)


@pytest.mark.asyncio
async def test_engine_include_superseded_parameter(memory, monkeypatch):
    from evolving_profile_api import RequestContext

    monkeypatch.setenv(lifecycle.ENV_DERIVED_FILTER, "1")
    backend = await memory._get_backend()
    async with acquire_with_retry(backend) as conn:
        live, retired, raw, raw_old = await _setup(conn)
    ctx = RequestContext()
    hidden = await memory.list_memory_units(BANK, request_context=ctx)
    shown = await memory.list_memory_units(BANK, include_superseded=True, request_context=ctx)
    assert retired not in {i["id"] for i in hidden["items"]}
    assert retired in {i["id"] for i in shown["items"]}
    # the context variable does not leak out of the call
    assert lifecycle.retired_observation_clause("") != ""
    async with acquire_with_retry(await memory._get_backend()) as conn:
        await _clean(conn, BANK)
