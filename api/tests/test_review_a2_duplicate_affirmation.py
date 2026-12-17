"""A2/C5: duplicate keepers record re-affirmations; groups split by tags; keys from the database; read-only audit.

Review / acceptance fixes, 2026-12-17. Fictional data; test pg0 instance.
"""

import hashlib
import uuid
from datetime import timedelta

import pytest

from evolving_profile_api.engine.memories import supersession_backfill as bf
from evolving_profile_api.engine.memories.supersession_rules import effective_known_at
from evolving_profile_api.engine.memories.supersession_store import apply_supersession, rollback_batch
from evolving_profile_api.engine.task_backend import fq_table

from .test_supersession_db import T0, _clean, _entity, _insert, _snapshot
from .review_fix_helpers import load_tool, meta


# --------------------------------------------------------------------------- A2 / C5


@pytest.mark.asyncio
async def test_a2_reaffirmed_duplicate_wins_the_value_order_and_rolls_back(memory):
    bank = "test_review_a2"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        x = await _insert(conn, bank, "示例项目预算为45万元", when=T0, metadata={"session_ids": "s1"})
        y = await _insert(conn, bank, "示例项目预算调整为50万元", when=T0 + timedelta(days=1), metadata={"session_ids": "s2"})
        x2 = await _insert(conn, bank, "示例项目预算为45万元", when=T0 + timedelta(days=2), metadata={"session_ids": "s3"})
        await _entity(conn, bank, "示例项目", [x, y, x2])
        before = await _snapshot(conn, bank)
        groups = await bf.load_duplicate_groups(conn, fq_table, bank)
    assert len(groups) == 1 and groups[0].keeper == x and groups[0].affirmed == {x2: T0 + timedelta(days=2)}

    cp = await bf.apply_duplicate_groups(
        pool, fq_table, bank_id=bank, groups=groups, batch_size=10, max_batches=None,
        checkpoint=bf.Checkpoint(), checkpoint_path=None, journal=lambda _e: None,
    )
    async with pool.acquire() as conn:
        km = await meta(conn, x)
        assert km["ep_last_affirmed_at"].startswith("2026-07-03")
        assert effective_known_at(T0, None, km) == T0 + timedelta(days=2)
        pairs = await bf.load_value_candidates(conn, fq_table, bank)
        # the value now reads 50 -> 45 (the return to 45 is the newer statement), not 45 -> 50
        assert [(p.old_id, p.new_id) for p in pairs] == [(y, x)]
        async with conn.transaction():
            await rollback_batch(conn, fq_table, bank_id=bank, batch_id=cp.batches[0]["batch_id"])
        assert await _snapshot(conn, bank) == before
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_a2_tags_split_groups_and_c5_keys_come_from_the_database(memory):
    bank = "test_review_a2_tags"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        p1 = await _insert(conn, bank, "示例相同文字的事实", metadata={"session_ids": "s1"})
        p2 = await _insert(conn, bank, "示例相同文字的事实", metadata={"session_ids": "s2"})
        await conn.execute(f"UPDATE {fq_table('memory_units')} SET tags = ARRAY['proj-a'] WHERE id = $1", uuid.UUID(p1))
        await conn.execute(f"UPDATE {fq_table('memory_units')} SET tags = ARRAY['proj-b'] WHERE id = $1", uuid.UUID(p2))
        assert await bf.load_duplicate_groups(conn, fq_table, bank) == []  # two scopes: not one memory

        # trailing newline: btrim keeps it, Python's strip() would not -> the key must match SQL
        await _insert(conn, bank, "示例带换行的事实\n", metadata={"session_ids": "s1"})
        await _insert(conn, bank, "示例带换行的事实\n", metadata={"session_ids": "s1"})
        groups = await bf.load_duplicate_groups(conn, fq_table, bank)
        assert len(groups) == 1
        assert groups[0].key == hashlib.md5("示例带换行的事实\n".encode()).hexdigest() + ":world"
        assert [g.key for g in groups] == sorted(g.key for g in groups)
        await _clean(conn, bank)


# --------------------------------------------------------------------------- A2 audit (read-only)


@pytest.mark.asyncio
async def test_a2_audit_finds_reversal_risk_and_cross_scope_groups(memory, pg0_db_url):
    from evolving_profile_api.engine.memories.supersession_store import SCOPE_DUPLICATE

    bank = "test_review_a2_audit"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        x = await _insert(conn, bank, "示例项目预算为45万元", when=T0, metadata={"session_ids": "s1"})
        y = await _insert(conn, bank, "示例项目预算调整为50万元", when=T0 + timedelta(days=1), metadata={"session_ids": "s2"})
        x2 = await _insert(conn, bank, "示例项目预算为45万元", when=T0 + timedelta(days=2), metadata={"session_ids": "s3"})
        await _entity(conn, bank, "示例项目", [x, y, x2])
        k = await _insert(conn, bank, "示例无数值事实", metadata={"session_ids": "s1"})
        c = await _insert(conn, bank, "示例无数值事实", metadata={"session_ids": "s1"})
        await conn.execute(f"UPDATE {fq_table('memory_units')} SET tags = ARRAY['proj-b'] WHERE id = $1", uuid.UUID(c))
        async with conn.transaction():  # what the pre-fix backfill wrote: earliest keeper, no tags
            for old, new in ((x2, x), (c, k)):
                await apply_supersession(
                    conn, fq_table, bank_id=bank, old_id=old, new_id=new, new_known_at=None, reason="dup",
                    basis="b", decided_by="rule:exact_duplicate", batch_id="OLD-DUP-1", scope=SCOPE_DUPLICATE,
                )
        before = await _snapshot(conn, bank)

    tool = load_tool("supersession_dup_audit")
    report = await tool.run(tool.parse_args(["--dsn", pg0_db_url, "--bank-id", bank]))
    assert report["hidden_copies"] == 2 and report["groups"] == 2
    assert report["reversal_risk_groups"] == 1 and report["samples"]["reversal_risk"][0] == {"keeper": x, "between": [y]}
    assert report["cross_scope_groups"] == 1 and report["batches_to_redo"] == ["OLD-DUP-1"]
    async with pool.acquire() as conn:
        assert await _snapshot(conn, bank) == before
        await _clean(conn, bank)
