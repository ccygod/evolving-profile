"""EP 7.0 M2 (E1/E3/E6/E7) against a real Postgres (the test pg0 instance).

Covers every retrieval arm's lifecycle filter (semantic, BM25, temporal + spreading, graph seeds
and link expansion), the history switch, ``as_of``, flag-off parity, the write/rollback store,
the online adjudication pass with a fake model, the duplicate backfill (apply / resume /
rollback), the read-only dry-run tool, and the exact re-import guard.

All memory texts are fictional.
"""

import importlib.util
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from evolving_profile_api.config import get_config
from evolving_profile_api.engine.memories import lifecycle
from evolving_profile_api.engine.memories import supersession_backfill as bf
from evolving_profile_api.engine.memories.lifecycle import LifecycleView
from evolving_profile_api.engine.memories.supersession_pass import SupersessionVerdict, run_supersession_pass
from evolving_profile_api.engine.memories.supersession_store import (
    apply_conflict,
    apply_supersession,
    mark_dependents_for_review,
    rollback_batch,
)
from evolving_profile_api.engine.search.link_expansion_retrieval import LinkExpansionRetriever, _find_semantic_seeds
from evolving_profile_api.engine.search.retrieval import (
    retrieve_semantic_bm25_combined_sql,
    retrieve_temporal_combined_sql,
)
from evolving_profile_api.engine.search.types import RetrievalResult
from evolving_profile_api.engine.task_backend import fq_table

EMBED_DIM = 384
T0 = datetime(2026, 7, 1, tzinfo=UTC)


def _vec(*leading: float) -> str:
    values = list(leading) + [0.0] * (EMBED_DIM - len(leading))
    return "[" + ",".join(str(v) for v in values) + "]"


Q = _vec(1.0)
V100 = _vec(1.0)
V095 = _vec(0.95, 0.3122498999199199)
V090 = _vec(0.9, 0.4358898943540674)


@pytest.fixture
def flag(monkeypatch):
    """Toggle the feature flag for the duration of a test."""
    state = {"on": False}
    monkeypatch.setattr(lifecycle, "supersession_enabled", lambda: state["on"])

    def set_on(value: bool) -> None:
        state["on"] = value

    return set_on


class _View:
    def __init__(self, **kw):
        self.view = LifecycleView(**kw)

    def __enter__(self):
        self.token = lifecycle.set_lifecycle_view(self.view)

    def __exit__(self, *exc):
        lifecycle.reset_lifecycle_view(self.token)


async def _insert(conn, bank, text, *, emb=V100, when=T0, fact_type="world", metadata=None, sources=None, created=None):
    lang = get_config().text_search_extension_native_language
    row = await conn.fetchrow(
        f"""
        INSERT INTO {fq_table("memory_units")}
            (bank_id, text, fact_type, embedding, event_date, mentioned_at, metadata, search_vector,
             source_memory_ids, created_at)
        VALUES ($1, $2, $3, $4::vector, $5, $5, $6::jsonb, to_tsvector('{lang}', $2), $7::uuid[], COALESCE($8, now()))
        RETURNING id
        """,
        bank,
        text,
        fact_type,
        emb,
        when,
        json.dumps(metadata or {}),
        [uuid.UUID(s) for s in (sources or [])],
        created,
    )
    return str(row["id"])


async def _entity(conn, bank, name, units, mentions=2):
    eid = await conn.fetchval(
        f"INSERT INTO {fq_table('entities')} (bank_id, canonical_name, mention_count) VALUES ($1, $2, $3) RETURNING id",
        bank,
        name,
        mentions,
    )
    for u in units:
        await conn.execute(
            f"INSERT INTO {fq_table('unit_entities')} (unit_id, entity_id) VALUES ($1, $2)", uuid.UUID(u), eid
        )
    return str(eid)


async def _clean(conn, bank):
    await conn.execute(
        f"DELETE FROM {fq_table('unit_entities')} WHERE entity_id IN (SELECT id FROM {fq_table('entities')} WHERE bank_id = $1)",
        bank,
    )
    await conn.execute(f"DELETE FROM {fq_table('entities')} WHERE bank_id = $1", bank)
    await conn.execute(f"DELETE FROM {fq_table('memory_units')} WHERE bank_id = $1", bank)


async def _snapshot(conn, bank):
    rows = await conn.fetch(
        f"SELECT id, superseded_by_id, supersession_scope, proof_count, metadata FROM {fq_table('memory_units')} "
        f"WHERE bank_id = $1 ORDER BY id",
        bank,
    )
    return [(str(r["id"]), r["superseded_by_id"], r["supersession_scope"], r["proof_count"], json.loads(r["metadata"]) if isinstance(r["metadata"], str) else r["metadata"]) for r in rows]


async def _price_chain(conn, bank):
    """old (T0, price 450000) superseded by new (T0+5d, price 500000)."""
    old = await _insert(conn, bank, "Project alpha total price is 450000 yuan", emb=V100, when=T0)
    new = await _insert(conn, bank, "Project alpha total price is 500000 yuan", emb=V095, when=T0 + timedelta(days=5))
    async with conn.transaction():
        res = await apply_supersession(
            conn,
            fq_table,
            bank_id=bank,
            old_id=old,
            new_id=new,
            new_known_at=T0 + timedelta(days=5),
            reason="revised price",
            basis="test",
            decided_by="manual",
            batch_id="test-batch-1",
        )
    assert res.applied
    return old, new


async def _sem_bm25_ids(conn, bank):
    res = await retrieve_semantic_bm25_combined_sql(conn, Q, "alpha price", bank, ["world"], 50)
    return {r.id for r in res["world"].semantic}, {r.id for r in res["world"].bm25}


@pytest.mark.asyncio
async def test_semantic_and_bm25_arms(memory, flag):
    bank = "test_m2_arms_sem"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        old, new = await _price_chain(conn, bank)

        flag(False)
        sem, bm = await _sem_bm25_ids(conn, bank)
        assert {old, new} <= sem and {old, new} <= bm  # flag off: unchanged behaviour

        flag(True)
        sem, bm = await _sem_bm25_ids(conn, bank)
        assert new in sem and old not in sem
        assert new in bm and old not in bm

        with _View(include_superseded=True):
            sem, bm = await _sem_bm25_ids(conn, bank)
        assert {old, new} <= sem and {old, new} <= bm

        with _View(as_of=T0 + timedelta(days=1)):
            sem, bm = await _sem_bm25_ids(conn, bank)
        assert old in sem and new not in sem  # the then-current value
        with _View(as_of=T0 + timedelta(days=10)):
            sem, bm = await _sem_bm25_ids(conn, bank)
        assert new in sem and old not in sem
        with _View(as_of=T0 - timedelta(days=1)):
            sem, _ = await _sem_bm25_ids(conn, bank)
        assert not ({old, new} & sem)  # nothing was known yet
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_temporal_arm_and_spreading(memory, flag):
    bank = "test_m2_arms_temporal"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        old, new = await _price_chain(conn, bank)
        # a temporal link from new -> old so spreading would reach old from the new entry point
        await conn.execute(
            f"INSERT INTO {fq_table('memory_links')} (from_unit_id, to_unit_id, link_type, weight, bank_id) "
            f"VALUES ($1, $2, 'temporal', 0.9, $3)",
            uuid.UUID(new),
            uuid.UUID(old),
            bank,
        )
        start, end = T0 - timedelta(days=1), T0 + timedelta(days=30)

        async def ids():
            res = await retrieve_temporal_combined_sql(conn, Q, bank, ["world"], start, end, budget=50)
            return {r.id for r in res.get("world", [])}

        flag(False)
        assert {old, new} <= await ids()
        flag(True)
        got = await ids()
        assert new in got and old not in got
        with _View(include_superseded=True):
            assert {old, new} <= await ids()
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_graph_seeds_and_link_expansion(memory, flag):
    bank = "test_m2_arms_graph"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        old, new = await _price_chain(conn, bank)
        seed = await _insert(conn, bank, "Project alpha kickoff meeting", emb=V090, when=T0)
        await _entity(conn, bank, "Project alpha", [old, new, seed])

        flag(False)
        seeds = {r.id for r in await _find_semantic_seeds(conn, Q, bank, "world", threshold=0.1)}
        assert {old, new} <= seeds
        flag(True)
        seeds = {r.id for r in await _find_semantic_seeds(conn, Q, bank, "world", threshold=0.1)}
        assert new in seeds and old not in seeds

    seed_row = RetrievalResult(id=seed, text="Project alpha kickoff meeting", fact_type="world", similarity=0.9)
    retriever = LinkExpansionRetriever()
    backend = await memory._get_backend()

    async def expanded():
        results, _ = await retriever.retrieve(
            pool=backend, query_embedding_str=Q, bank_id=bank, fact_type="world", budget=50, preselected_semantic_seeds=[seed_row]
        )
        return {r.id for r in results}

    flag(False)
    assert old in await expanded()
    flag(True)
    got = await expanded()
    assert new in got and old not in got
    with _View(include_superseded=True):
        assert old in await expanded()
    async with pool.acquire() as conn:
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_conflict_review_and_rollback_restore_exactly(memory):
    bank = "test_m2_store"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        a = await _insert(conn, bank, "Trip date is July 29", metadata={"source": "x"})
        b = await _insert(conn, bank, "Trip date is July 30", when=T0 + timedelta(days=1))
        c = await _insert(conn, bank, "Trip date is July 31", when=T0 + timedelta(days=2))
        obs = await _insert(conn, bank, "The trip is in late July", fact_type="observation", sources=[a])
        before = await _snapshot(conn, bank)

        async with conn.transaction():
            await apply_supersession(
                conn, fq_table, bank_id=bank, old_id=a, new_id=b, new_known_at=T0 + timedelta(days=1),
                reason="r", basis="b", decided_by="manual", batch_id="B1",
            )
            marked = await mark_dependents_for_review(conn, fq_table, bank_id=bank, superseded_ids=[a], batch_id="B1")
            await apply_conflict(conn, fq_table, bank_id=bank, a_id=b, b_id=c, reason="unclear", batch_id="B1")
        assert marked == [obs]
        rows = {r[0]: r for r in await _snapshot(conn, bank)}
        assert str(rows[a][1]) == b and rows[a][2] == "value"
        assert rows[a][4]["ep_valid_to"].startswith("2026-07-02")
        assert rows[a][4]["source"] == "x" and rows[a][4]["ep_superseded_by"] == b
        assert rows[b][4]["ep_supersedes"] == a
        assert rows[b][4]["ep_conflict_with"] == c and rows[c][4]["ep_conflict_with"] == b
        assert rows[obs][4]["ep_needs_review"] == "true"
        text_before = await conn.fetchval(f"SELECT text FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(a))
        assert text_before == "Trip date is July 29"  # the old row's text is never rewritten

        async with conn.transaction():
            rep = await rollback_batch(conn, fq_table, bank_id=bank, batch_id="B1")
        assert rep.unsuperseded == 1 and rep.reviews_cleared == 1 and rep.conflicts_cleaned == 2
        assert await _snapshot(conn, bank) == before
        await _clean(conn, bank)


class _FakeLLM:
    def __init__(self, verdict="supersede"):
        self.verdict = verdict
        self.calls = []

    async def call(self, messages, response_format=None, **kwargs):
        self.calls.append(kwargs.get("scope"))
        return SupersessionVerdict(verdict=self.verdict, reason="fake")


@pytest.mark.asyncio
async def test_online_pass_supersedes_and_respects_authority(memory):
    bank = "test_m2_online"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        old = await _insert(conn, bank, "示例项目总价为45万元", when=T0)
        new = await _insert(conn, bank, "示例项目总价调整为50万元", when=T0 + timedelta(days=3))
        await _entity(conn, bank, "示例项目", [old, new])

    llm = _FakeLLM("supersede")
    stats = await run_supersession_pass(pool, fq_table, bank_id=bank, llm_config=llm)
    assert stats.superseded == 1 and stats.model_calls == 1
    assert llm.calls == ["supersession_adjudication"]
    async with pool.acquire() as conn:
        sup = await conn.fetchval(f"SELECT superseded_by_id FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(old))
        assert str(sup) == new
    again = await run_supersession_pass(pool, fq_table, bank_id=bank, llm_config=llm)
    assert again.examined == 0  # everything was marked checked

    # An assistant's newer claim never supersedes the user's own statement.
    bank2 = "test_m2_online_authority"
    async with pool.acquire() as conn:
        await _clean(conn, bank2)
        user = await _insert(
            conn, bank2, "示例行程出发日期为7月29日", when=T0,
            metadata={"source_role": "user", "statement_kind": "user_statement", "independent_user_evidence": "true"},
        )
        asst = await _insert(conn, bank2, "Assistant statement (not user-confirmed): 示例行程出发日期为7月30日", when=T0 + timedelta(days=1))
        await _entity(conn, bank2, "示例行程", [user, asst])
    stats = await run_supersession_pass(pool, fq_table, bank_id=bank2, llm_config=_FakeLLM("supersede"))
    assert stats.superseded == 0 and stats.conflicts == 1
    async with pool.acquire() as conn:
        rows = {r[0]: r for r in await _snapshot(conn, bank2)}
        assert rows[user][1] is None and rows[asst][1] is None
        assert rows[user][4]["ep_conflict_with"] == asst
        await _clean(conn, bank)
        await _clean(conn, bank2)


@pytest.mark.asyncio
async def test_online_pass_leaves_fact_unchecked_when_model_fails(memory):
    bank = "test_m2_online_fail"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        a = await _insert(conn, bank, "示例产品当前版本是 v1.2.0", when=T0)
        b = await _insert(conn, bank, "示例产品当前版本是 v1.3.0", when=T0 + timedelta(days=1))
        await _entity(conn, bank, "示例产品", [a, b])

    class _Broken:
        async def call(self, *a, **k):
            raise RuntimeError("budget paused")

    stats = await run_supersession_pass(pool, fq_table, bank_id=bank, llm_config=_Broken())
    assert stats.superseded == 0
    async with pool.acquire() as conn:
        checked = await conn.fetchval(
            f"SELECT count(*) FROM {fq_table('memory_units')} WHERE bank_id = $1 AND metadata ? 'ep_supersession_checked_at'",
            bank,
        )
        assert checked < 2  # retried on a later pass
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_duplicate_backfill_apply_resume_rollback(memory, tmp_path):
    bank = "test_m2_backfill"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        k = await _insert(conn, bank, "示例重复事实", when=T0, metadata={"session_ids": "s1"})
        d1 = await _insert(conn, bank, "示例重复事实", when=T0 + timedelta(hours=1), metadata={"session_ids": "s1"})
        d2 = await _insert(conn, bank, "示例重复事实 ", when=T0 + timedelta(hours=2), metadata={"session_ids": "s2"})
        await _insert(conn, bank, "示例唯一事实", when=T0)
        obs = await _insert(conn, bank, "示例观察", fact_type="observation", sources=[d1])
        before = await _snapshot(conn, bank)

        groups = await bf.load_duplicate_groups(conn, fq_table, bank)
        assert len(groups) == 1 and groups[0].keeper == k
        assert groups[0].merge_modes == {d1: "max", d2: "sum"}

    journal: list[dict] = []
    cp_path = tmp_path / "cp.json"
    cp = await bf.apply_duplicate_groups(
        pool, fq_table, bank_id=bank, groups=groups, batch_size=10, max_batches=None,
        checkpoint=bf.Checkpoint(), checkpoint_path=cp_path, journal=journal.append,
    )
    assert len(cp.batches) == 1 and cp.batches[0]["superseded"] == 2 and cp.batches[0]["reviews"] == 0
    async with pool.acquire() as conn:
        rows = {r[0]: r for r in await _snapshot(conn, bank)}
    assert str(rows[d1][1]) == k and rows[d1][2] == "duplicate"
    assert str(rows[d2][1]) == k
    assert rows[k][3] == 2  # max with the same-session copy (1), + the other session's copy (1)
    assert "ep_needs_review" not in rows[obs][4]  # the keeper says the same words

    # resume: the checkpoint says the group is done
    cp2 = await bf.apply_duplicate_groups(
        pool, fq_table, bank_id=bank, groups=groups, batch_size=10, max_batches=None,
        checkpoint=bf.Checkpoint.load(cp_path), checkpoint_path=cp_path, journal=journal.append,
    )
    assert len(cp2.batches) == 1

    async with pool.acquire() as conn:
        async with conn.transaction():
            rep = await rollback_batch(conn, fq_table, bank_id=bank, batch_id=cp.batches[0]["batch_id"])
        assert rep.unsuperseded == 2 and rep.proof_restored == 1
        assert await _snapshot(conn, bank) == before
        await _clean(conn, bank)


def _load_tool():
    path = Path(__file__).resolve().parent.parent / "tools" / "supersession_backfill.py"
    spec = importlib.util.spec_from_file_location("supersession_backfill_tool", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_backfill_tool_dry_run_is_read_only(memory, pg0_db_url):
    bank = "test_m2_tool"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        await _insert(conn, bank, "示例重复事实", metadata={"session_ids": "s1"})
        await _insert(conn, bank, "示例重复事实", metadata={"session_ids": "s1"})
        a = await _insert(conn, bank, "示例项目总价为45万元", when=T0)
        b = await _insert(conn, bank, "示例项目总价调整为50万元", when=T0 + timedelta(days=2))
        await _entity(conn, bank, "示例项目", [a, b])
        before = await _snapshot(conn, bank)

    tool = _load_tool()
    args = tool.parse_args(["--dsn", pg0_db_url, "--bank-id", bank, "--samples", "4"])
    report = await tool.run(args)
    assert report["duplicates"]["groups"] == 1 and report["duplicates"]["rows_to_supersede"] == 1
    assert report["value_candidates"]["pairs"] == 1
    assert report["value_candidates"]["samples"][0]["old_id"] == a
    async with pool.acquire() as conn:
        assert await _snapshot(conn, bank) == before
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_exact_reimport_guard(memory, flag):
    from evolving_profile_api.engine.retain.orchestrator import _drop_exact_reimports
    from evolving_profile_api.engine.retain.types import CausalRelation

    bank = "test_m2_reimport"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        await _insert(conn, bank, "示例已存在事实", metadata={"session_ids": "s1"})

    def facts():
        def pf(text, session, rel=None):
            return SimpleNamespace(
                fact_text=text, fact_type="world", metadata={"session_ids": session}, document_id=None,
                causal_relations=[CausalRelation(relation_type="causes", target_fact_index=rel)] if rel is not None else [],
            )

        processed = [pf("示例已存在事实", "s1"), pf("示例新事实", "s1", rel=2), pf("示例另一新事实", "s1")]
        extracted = [SimpleNamespace(causal_relations=list(p.causal_relations)) for p in processed]
        return extracted, processed

    flag(False)
    ex, pr = facts()
    out_ex, out_pr = await _drop_exact_reimports(pool, bank, ex, pr, [])
    assert len(out_pr) == 3

    flag(True)
    ex, pr = facts()
    log: list[str] = []
    out_ex, out_pr = await _drop_exact_reimports(pool, bank, ex, pr, log)
    assert [p.fact_text for p in out_pr] == ["示例新事实", "示例另一新事实"]
    assert out_pr[0].causal_relations[0].target_fact_index == 1  # remapped onto the survivors
    assert "dropped 1" in log[0]

    ex, pr = facts()
    pr[0].metadata = {"session_ids": "s9"}  # same text from another session is kept
    _, out_pr = await _drop_exact_reimports(pool, bank, ex, pr, [])
    assert len(out_pr) == 3
    async with pool.acquire() as conn:
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_recall_async_end_to_end(memory, request_context, flag):
    """Flag off: recall unchanged (both values, no ep_* keys). Flag on: old value hidden,
    authority/supersession annotations present; include_superseded and as_of pass through."""
    from evolving_profile_api.engine.memory_engine import Budget
    from evolving_profile_api.engine.retain.fact_storage import ensure_bank_exists

    bank = "test_m2_recall_e2e"
    pool = await memory._get_pool()
    backend = await memory._get_backend()
    async with backend.acquire() as conn:
        await ensure_bank_exists(conn, bank, ops=backend.ops)
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        old, new = await _price_chain(conn, bank)

    async def recall(**kw):
        res = await memory.recall_async(
            bank, "Project alpha total price", fact_type=["world"], budget=Budget.LOW,
            request_context=request_context, reranking="rrf", **kw,
        )
        return {f.id: f for f in res.results}

    flag(False)
    got = await recall()
    assert {old, new} <= set(got)
    assert "ep_source_authority" not in (got[new].metadata or {})  # no read-path annotation

    flag(True)
    got = await recall()
    assert new in got and old not in got
    assert got[new].metadata["ep_supersedes"] == old
    assert got[new].metadata["ep_source_authority"] == "unknown_legacy"

    got = await recall(include_superseded=True)
    assert old in got
    assert got[old].metadata["ep_superseded_by"] == new
    assert got[old].metadata["ep_superseded_at"].startswith("2026-07-06")

    got = await recall(as_of=T0 + timedelta(days=2))
    assert old in got and new not in got
    async with pool.acquire() as conn:
        await _clean(conn, bank)
