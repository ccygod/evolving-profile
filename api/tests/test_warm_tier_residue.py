"""Warm tier: no residual vectors from consolidation updates, no orphan warm records after deletes."""

import json
import uuid

import pytest

from evolving_profile_api.engine.db_utils import acquire_with_retry
from evolving_profile_api.engine.memories import warm_tier
from evolving_profile_api.engine.task_backend import fq_table

from .test_supersession_db import _clean, _insert

BANK = "test_warm_residue"


async def _warm_row(conn, unit_id, reason="low_value"):
    await conn.execute(
        f"INSERT INTO {fq_table('memory_unit_warm')} (unit_id, bank_id, embedding, reason) "
        f"SELECT id, bank_id, embedding, $2 FROM {fq_table('memory_units')} WHERE id = $1",
        uuid.UUID(unit_id),
        reason,
    )
    await conn.execute(
        f"UPDATE {fq_table('memory_units')} SET embedding = NULL, "
        f"metadata = metadata || '{{\"memory_tier\": \"warm\"}}'::jsonb WHERE id = $1",
        uuid.UUID(unit_id),
    )


@pytest.mark.asyncio
async def test_migration_created_table_and_fk(memory):
    async with acquire_with_retry(await memory._get_backend()) as conn:
        assert await conn.fetchval("SELECT to_regclass('memory_unit_warm') IS NOT NULL")
        # Scoped to this schema's table: other tests migrate tenant schemas in the same database,
        # and a constraint name is only unique per table.
        assert await conn.fetchval(
            "SELECT count(*) FROM pg_constraint WHERE conname = 'memory_unit_warm_unit_fk' "
            "AND conrelid = to_regclass('memory_unit_warm')"
        ) == 1


@pytest.mark.asyncio
async def test_deleting_a_unit_removes_its_warm_record(memory):
    async with acquire_with_retry(await memory._get_backend()) as conn:
        await _clean(conn, BANK)
        uid = await _insert(conn, BANK, "示例观察：项目处于设计阶段", fact_type="observation")
        await _warm_row(conn, uid)
        assert await conn.fetchval(f"SELECT count(*) FROM {fq_table('memory_unit_warm')} WHERE unit_id = $1", uuid.UUID(uid)) == 1
        await conn.execute(f"DELETE FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(uid))
        assert await conn.fetchval(f"SELECT count(*) FROM {fq_table('memory_unit_warm')} WHERE unit_id = $1", uuid.UUID(uid)) == 0
        await _clean(conn, BANK)


def test_embedding_assignment_keeps_warm_vector(monkeypatch):
    monkeypatch.delenv("EVOLVING_PROFILE_API_WARM_KEEP_COLD", raising=False)
    assert "memory_tier" in warm_tier.embedding_assignment("$2")
    monkeypatch.setenv("EVOLVING_PROFILE_API_WARM_KEEP_COLD", "0")
    assert warm_tier.embedding_assignment("$2") == "$2::vector"


@pytest.mark.asyncio
async def test_update_assignment_leaves_a_warm_unit_cold_and_refreshes_its_copy(memory):
    async with acquire_with_retry(await memory._get_backend()) as conn:
        await _clean(conn, BANK)
        warm = await _insert(conn, BANK, "示例观察：旧文本", fact_type="observation")
        hot = await _insert(conn, BANK, "示例观察：另一条", fact_type="observation")
        await _warm_row(conn, warm)
        new_vec = "[" + ",".join(["0.5"] * 384) + "]"
        sql = (
            f"UPDATE {fq_table('memory_units')} SET text = $3, embedding = {warm_tier.embedding_assignment('$2')} "
            f"WHERE id = $1"
        )
        for uid in (warm, hot):
            await conn.execute(sql, uuid.UUID(uid), new_vec, "示例观察：新文本")
        rows = {str(r["id"]): r["has"] for r in await conn.fetch(
            f"SELECT id, embedding IS NOT NULL AS has FROM {fq_table('memory_units')} WHERE bank_id = $1", BANK)}
        assert rows[warm] is False and rows[hot] is True
        assert await warm_tier.refresh_warm_copy(conn, fq_table, uuid.UUID(warm), new_vec) is True
        assert await warm_tier.refresh_warm_copy(conn, fq_table, uuid.UUID(hot), new_vec) is False  # no warm record
        copy = await conn.fetchval(f"SELECT embedding::text FROM {fq_table('memory_unit_warm')} WHERE unit_id = $1", uuid.UUID(warm))
        assert copy.startswith("[0.5,0.5")
        await _clean(conn, BANK)


@pytest.mark.asyncio
@pytest.mark.memory_backend_incompatible
async def test_consolidation_update_of_a_warm_observation_keeps_it_cold(memory, request_context, monkeypatch):
    from evolving_profile_api.engine.consolidation.consolidator import _create_observation_directly, _execute_update_action
    from evolving_profile_api.engine.response_models import MemoryFact
    from tests.test_consolidation_failure_isolation import _insert_memory

    bank_id = f"test-warm-update-{uuid.uuid4().hex[:8]}"
    await memory.get_bank_profile(bank_id=bank_id, request_context=request_context)
    try:
        async with memory._pool.acquire() as conn:
            sources = [await _insert_memory(conn, bank_id, f"Source {i}", []) for i in range(2)]
        created = await _create_observation_directly(
            pool=memory._pool, memory_engine=memory, bank_id=bank_id,
            source_memory_ids=sources[:1], observation_text="A fictional observation",
        )
        obs_id = str(created["observation_id"])
        async with memory._pool.acquire() as conn:
            await _warm_row(conn, obs_id)
            old_copy = await conn.fetchval(f"SELECT embedding::text FROM {fq_table('memory_unit_warm')} WHERE unit_id = $1", uuid.UUID(obs_id))

        stale = MemoryFact(id=obs_id, text="A fictional observation", fact_type="observation", source_fact_ids=[str(sources[0])])

        async def update(text):
            await _execute_update_action(
                pool=await memory._get_backend(), memory_engine=memory, bank_id=bank_id,
                source_memory_ids=sources[1:], observation_id=obs_id, new_text=text, observations=[stale],
            )

        monkeypatch.delenv("EVOLVING_PROFILE_API_WARM_KEEP_COLD", raising=False)
        await update("A completely different fictional observation about gardens")
        async with memory._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT embedding IS NOT NULL AS has, text FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(obs_id)
            )
            new_copy = await conn.fetchval(f"SELECT embedding::text FROM {fq_table('memory_unit_warm')} WHERE unit_id = $1", uuid.UUID(obs_id))
        assert row["has"] is False and "gardens" in row["text"]  # text updated, vector stays cold
        assert new_copy != old_copy  # the warm copy now holds the vector of the new text

        # switch off: the old (buggy) behaviour is still reachable
        monkeypatch.setenv("EVOLVING_PROFILE_API_WARM_KEEP_COLD", "0")
        await update("Yet another fictional observation about rivers")
        async with memory._pool.acquire() as conn:
            has = await conn.fetchval(f"SELECT embedding IS NOT NULL FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(obs_id))
        assert has is True
    finally:
        async with memory._pool.acquire() as conn:
            await conn.execute("DELETE FROM memory_units WHERE bank_id = $1", bank_id)


# --------------------------------------------------------------------------- cleanup tool


def _load_tool():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "tools" / "clean_warm_tier.py"
    spec = importlib.util.spec_from_file_location("clean_warm_tier_tool", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.asyncio
async def test_cleanup_tool_dry_run_apply_and_rollback(memory):
    tool = _load_tool()
    pool = await memory._get_pool()
    bank = "test_warm_cleanup"
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        await conn.execute(f"DELETE FROM {fq_table('memory_unit_warm')} WHERE bank_id = $1", bank)
        residual = await _insert(conn, bank, "示例观察：残留向量", fact_type="observation")
        await _warm_row(conn, residual)
        # re-create the residue: the unit got a vector again
        await conn.execute(
            f"UPDATE {fq_table('memory_units')} SET embedding = (SELECT embedding FROM {fq_table('memory_unit_warm')} WHERE unit_id = $1) WHERE id = $1",
            uuid.UUID(residual),
        )
        # an orphan needs the FK out of the way for a moment (it would otherwise forbid exactly this)
        await conn.execute(f"ALTER TABLE {fq_table('memory_unit_warm')} DROP CONSTRAINT memory_unit_warm_unit_fk")
        try:
            orphan = str(uuid.uuid4())
            await conn.execute(
                f"INSERT INTO {fq_table('memory_unit_warm')} (unit_id, bank_id, reason) VALUES ($1, $2, 'duplicate')",
                uuid.UUID(orphan),
                bank,
            )
            issues = await tool.find_issues(conn)
            mine = {k: [i for i in v if i["unit_id"] in (residual, orphan)] for k, v in issues.items()}
            assert [i["unit_id"] for i in mine["residual_vector"]] == [residual]
            assert [i["unit_id"] for i in mine["orphan"]] == [orphan]

            before = await conn.fetchrow(
                f"SELECT embedding::text AS e FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(residual)
            )
            manifest = await tool.apply_repairs(conn, mine)
            assert [m["unit_id"] for m in manifest["residual_vector"]] == [residual]
            assert [m["unit_id"] for m in manifest["orphan"]] == [orphan]
            unit = await conn.fetchrow(f"SELECT embedding IS NULL AS cold FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(residual))
            assert unit["cold"] is True
            assert await conn.fetchval(f"SELECT embedding::text FROM {fq_table('memory_unit_warm')} WHERE unit_id = $1", uuid.UUID(residual)) == before["e"]
            assert await conn.fetchval(f"SELECT reason FROM {fq_table('memory_unit_warm')} WHERE unit_id = $1", uuid.UUID(orphan)) == "orphan:duplicate"
            # nothing deleted, and a second dry run finds nothing of ours
            after = await tool.find_issues(conn)
            assert not [i for v in after.values() for i in v if i["unit_id"] in (residual, orphan)]

            counts = await tool.rollback(conn, manifest)
            assert counts == {"residual_vector": 1, "orphan": 1}
            back = await conn.fetchrow(f"SELECT embedding::text AS e FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(residual))
            assert back["e"] == before["e"]
            assert await conn.fetchval(f"SELECT reason FROM {fq_table('memory_unit_warm')} WHERE unit_id = $1", uuid.UUID(orphan)) == "duplicate"
        finally:
            await conn.execute(f"DELETE FROM {fq_table('memory_unit_warm')} WHERE bank_id = $1 AND unit_id NOT IN (SELECT id FROM {fq_table('memory_units')})", bank)
            await conn.execute(
                f"ALTER TABLE {fq_table('memory_unit_warm')} ADD CONSTRAINT memory_unit_warm_unit_fk "
                f"FOREIGN KEY (unit_id) REFERENCES {fq_table('memory_units')}(id) ON DELETE CASCADE NOT VALID"
            )
            await _clean(conn, bank)
            await conn.execute(f"DELETE FROM {fq_table('memory_unit_warm')} WHERE bank_id = $1", bank)
