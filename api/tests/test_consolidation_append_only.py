"""EP 7.0 M2 E5: consolidation keeps what it supersedes (flag on); old behaviour with the flag off.

All texts are fictional. Runs against the test pg0 instance.
"""

import json
import uuid
from types import SimpleNamespace

import pytest

from evolving_profile_api.engine.consolidation import consolidator as cons
from evolving_profile_api.engine.memories import lifecycle
from evolving_profile_api.engine.memories.supersession import filter_extracted_against_tombstones
from evolving_profile_api.engine.memories.supersession_store import SCOPE_MERGED, SCOPE_RETRACTED, rollback_batch
from evolving_profile_api.engine.retain.orchestrator import _remap_causal_relations
from evolving_profile_api.engine.task_backend import fq_table

from .test_supersession_db import _clean, _insert, _snapshot


@pytest.fixture
def flag(monkeypatch):
    state = {"on": False}
    monkeypatch.setattr(lifecycle, "supersession_enabled", lambda: state["on"])

    def set_on(value: bool) -> None:
        state["on"] = value

    return set_on


async def _history_count(conn, bank, obs_id):
    return await conn.fetchval(
        f"SELECT count(*) FROM {fq_table('observation_history')} WHERE bank_id = $1 AND observation_id = $2",
        bank,
        uuid.UUID(obs_id),
    )


async def _add_history(conn, bank, obs_id, text="示例旧观察"):
    await conn.execute(
        f"INSERT INTO {fq_table('observation_history')} (observation_id, bank_id, content, changed_at) VALUES ($1, $2, $3::jsonb, now())",
        uuid.UUID(obs_id),
        bank,
        json.dumps({"previous_text": text}),
    )


@pytest.mark.asyncio
async def test_delete_action_flag_off_still_deletes(memory, flag):
    flag(False)
    bank = "test_e5_off"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        obs = await _insert(conn, bank, "示例观察：项目处于设计阶段", fact_type="observation")
        await _add_history(conn, bank, obs)
        await cons._execute_delete_action(conn, bank, obs)
        assert await conn.fetchval(f"SELECT count(*) FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(obs)) == 0
        assert await _history_count(conn, bank, obs) == 0
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_delete_action_flag_on_retracts_keeps_history_and_rolls_back(memory, flag):
    flag(True)
    bank = "test_e5_retract"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        obs = await _insert(conn, bank, "示例观察：项目处于设计阶段", fact_type="observation", metadata={"k": "v"})
        await _add_history(conn, bank, obs)
        before = await _snapshot(conn, bank)
        await cons._execute_delete_action(conn, bank, obs, reason="consolidation_superseded")
        row = await conn.fetchrow(
            f"SELECT superseded_by_id, supersession_scope, metadata FROM {fq_table('memory_units')} WHERE id = $1",
            uuid.UUID(obs),
        )
        meta = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else row["metadata"]
        assert str(row["superseded_by_id"]) == obs and row["supersession_scope"] == SCOPE_RETRACTED
        assert meta["ep_retired_reason"] == "consolidation_superseded" and meta["k"] == "v"
        assert await _history_count(conn, bank, obs) == 1
        # the scope capacity count no longer sees it
        await conn.execute(f"UPDATE {fq_table('memory_units')} SET tags = ARRAY['示例'] WHERE id = $1", uuid.UUID(obs))
        assert await cons._count_observations_for_scope(conn, bank, ["示例"]) == 0
        await conn.execute(f"UPDATE {fq_table('memory_units')} SET tags = '{{}}' WHERE id = $1", uuid.UUID(obs))
        # a second retire is a no-op
        await cons._execute_delete_action(conn, bank, obs)
        async with conn.transaction():
            await rollback_batch(conn, fq_table, bank_id=bank, batch_id=meta["ep_supersession_batch"])
        assert await _snapshot(conn, bank) == before
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_delete_action_flag_on_merged_points_to_keeper(memory, flag):
    flag(True)
    bank = "test_e5_merged"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        keeper = await _insert(conn, bank, "示例观察：项目预算五十万", fact_type="observation")
        dup = await _insert(conn, bank, "示例观察：项目预算为五十万元", fact_type="observation")
        await cons._execute_delete_action(conn, bank, dup, reason="consolidation_dedup_merged", superseded_by_id=keeper)
        rows = {r[0]: r for r in await _snapshot(conn, bank)}
        assert str(rows[dup][1]) == keeper and rows[dup][2] == SCOPE_MERGED
        assert rows[keeper][1] is None and rows[keeper][4]["ep_supersedes"] == dup
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_dedup_overwrite_snapshots_old_text(memory, flag):
    bank = "test_e5_dedup_hist"
    pool = await memory._get_pool()
    config = SimpleNamespace(observation_history_max_entries=5)
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        twin = await _insert(conn, bank, "示例观察：每周一例会", fact_type="observation")
        flag(False)
        await cons._snapshot_before_dedup_overwrite(conn, bank, twin, "示例观察：每周一例会", [], config)
        assert await _history_count(conn, bank, twin) == 0  # flag off: unchanged behaviour
        flag(True)
        await cons._snapshot_before_dedup_overwrite(conn, bank, twin, "已被改写的文本", [], config)
        assert await _history_count(conn, bank, twin) == 0  # stale text: the fold will not happen either
        src = str(uuid.uuid4())
        await cons._snapshot_before_dedup_overwrite(conn, bank, twin, "示例观察：每周一例会", [src], config)
        content = await conn.fetchval(
            f"SELECT content FROM {fq_table('observation_history')} WHERE observation_id = $1", uuid.UUID(twin)
        )
        content = json.loads(content) if isinstance(content, str) else content
        assert content["previous_text"] == "示例观察：每周一例会" and content["new_source_memory_ids"] == [src]
        await conn.execute(f"DELETE FROM {fq_table('observation_history')} WHERE bank_id = $1", bank)
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_recall_arm_hides_retired_observation(memory, flag):
    """The observation arm of semantic/BM25 retrieval filters retired observations (flag on)."""
    from evolving_profile_api.engine.search.retrieval import retrieve_semantic_bm25_combined_sql

    from .test_supersession_db import Q, V095, V100

    flag(True)
    bank = "test_e5_read"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        live = await _insert(conn, bank, "示例观察：例会改到周二", fact_type="observation", emb=V100)
        gone = await _insert(conn, bank, "示例观察：例会在周一", fact_type="observation", emb=V095)
        await cons._execute_delete_action(conn, bank, gone)
        res = await retrieve_semantic_bm25_combined_sql(conn, Q, "示例观察 例会", bank, ["observation"], 10)
        ids = {str(r.id) for r in res["observation"].semantic} | {str(r.id) for r in res["observation"].bm25}
        assert live in ids and gone not in ids
        await _clean(conn, bank)


def test_tombstone_filter_remaps_causal_relations():
    class F(SimpleNamespace):
        pass

    def fact(text, rels):
        return F(fact_text=text, tags=[], occurred_start=None, causal_relations=rels)

    from evolving_profile_api.engine.retain.types import CausalRelation

    ex = [fact("示例事实零", []), fact("示例旧说法被推翻", []), fact("示例事实二", [CausalRelation(relation_type="caused_by", target_fact_index=0)]), fact("示例事实三", [CausalRelation(relation_type="caused_by", target_fact_index=2), CausalRelation(relation_type="caused_by", target_fact_index=1)])]
    pr = [fact(e.fact_text, list(e.causal_relations)) for e in ex]
    tomb = [{"scope_key": "global", "old_claim_text": "示例旧说法被推翻", "effective_from": None}]

    # flag off (no remap): the old defect — ordinal 2 now points past the shortened list
    _e, kept_off, _s = filter_extracted_against_tombstones([fact(e.fact_text, list(e.causal_relations)) for e in ex], [fact(p.fact_text, list(p.causal_relations)) for p in pr], tomb)
    assert [r.target_fact_index for r in kept_off[2].causal_relations] == [2, 1]

    kept_ex, kept_pr, sup = filter_extracted_against_tombstones(ex, pr, tomb, remap_causal=_remap_causal_relations)
    assert len(sup) == 1 and [p.fact_text for p in kept_pr] == ["示例事实零", "示例事实二", "示例事实三"]
    assert [r.target_fact_index for r in kept_pr[1].causal_relations] == [0]
    # the relation to the dropped fact disappears; the one to fact 2 now points at its new index 1
    assert [r.target_fact_index for r in kept_pr[2].causal_relations] == [1]
    assert kept_ex[2].causal_relations == kept_pr[2].causal_relations
