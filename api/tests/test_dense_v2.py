"""Second dense recall arm (dense_v2): switch, SQL shape, score isolation and fusion."""

import asyncio
import hashlib
import uuid
from contextlib import asynccontextmanager

import pytest

from evolving_profile_api.engine.memories.base import RecallArms
from evolving_profile_api.engine.search import dense_v2
from evolving_profile_api.engine.search.fusion import reciprocal_rank_fusion
from evolving_profile_api.engine.search.retrieval import ParallelRetrievalResult
from evolving_profile_api.engine.search.types import RetrievalResult


class _FakeConn:
    backend_type = "postgresql"

    def __init__(self, rows):
        self.rows = rows
        self.calls = []
        self.settings = []

    async def fetch(self, query, *params):
        self.calls.append((query, params))
        return self.rows

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def execute(self, query, *params):
        self.settings.append(query)


def _row(ft, sim, text="t"):
    return {"id": uuid.uuid4(), "text": text, "context": None, "event_date": None, "occurred_start": None,
            "occurred_end": None, "mentioned_at": None, "fact_type": ft, "document_id": None, "chunk_id": None,
            "tags": None, "metadata": None, "proof_count": None, "dense_score": sim}


def test_switch_defaults_off_and_reads_truthy_values(monkeypatch):
    monkeypatch.delenv(dense_v2.ENV_SWITCH, raising=False)
    assert dense_v2.enabled() is False
    for value in ("1", "true", "on", "YES"):
        monkeypatch.setenv(dense_v2.ENV_SWITCH, value)
        assert dense_v2.enabled() is True
    monkeypatch.setenv(dense_v2.ENV_SWITCH, "0")
    assert dense_v2.enabled() is False


def test_model_id_names_the_file_so_another_model_forces_a_rebuild(monkeypatch):
    monkeypatch.setenv(dense_v2.ENV_MODEL_PATH, "/models/other-embedder.gguf")
    assert dense_v2.model_id() == "gguf:other-embedder.gguf"


def test_text_sha_is_the_first_16_hex_of_utf8_sha256():
    text = "必须严格区分事实、推断和未知"
    assert dense_v2.text_sha(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    assert dense_v2.text_sha(None) == dense_v2.text_sha("")


def test_arm_scores_go_to_similarity_v2_and_never_to_similarity():
    conn = _FakeConn([_row("world", 0.61), _row("experience", 0.58)])
    out = asyncio.run(dense_v2.retrieve_dense_v2_sql(conn, "我多高多重", "bank", ["world", "experience"], 300,
                                                     query_vector=[0.0] * dense_v2.DIMENSIONS))
    assert [len(out["world"]), len(out["experience"])] == [1, 1]
    item = out["world"][0]
    assert item.similarity_v2 == pytest.approx(0.61)
    assert item.similarity is None


def test_sql_keeps_hot_tier_bank_model_and_visibility_filters():
    conn = _FakeConn([])
    asyncio.run(dense_v2.retrieve_dense_v2_sql(conn, "q", "bank-1", ["world", "observation"], 50,
                                               tags=["scope:a"], query_vector=[0.0] * dense_v2.DIMENSIONS))
    query, params = conn.calls[0]
    assert query.count("UNION ALL") == 1
    assert "u.embedding IS NOT NULL" in query  # warm-tier units (vector moved out) stay out, as in the E5 arm
    assert "v.model = $3" in query and "u.tags" in query
    assert params[0] == "bank-1" and params[2] == dense_v2.model_id() and params[3] == 50
    assert params[4] == ["scope:a"]


def test_fact_type_literal_cannot_break_out_of_the_string():
    conn = _FakeConn([])
    asyncio.run(dense_v2.retrieve_dense_v2_sql(conn, "q", "b", ["wor'ld"], 5, query_vector=[0.0] * 768))
    assert "'world'" in conn.calls[0][0]


def test_empty_query_or_no_fact_types_runs_no_sql():
    conn = _FakeConn([])
    assert asyncio.run(dense_v2.retrieve_dense_v2_sql(conn, "  ", "b", ["world"], 5)) == {"world": []}
    assert asyncio.run(dense_v2.retrieve_dense_v2_sql(conn, "q", "b", [], 5)) == {}
    assert conn.calls == []


def test_arm_containers_default_to_empty():
    assert RecallArms().semantic_v2 == []
    assert ParallelRetrievalResult(semantic=[], bm25=[], graph=[], temporal=None).semantic_v2 == []


def test_fusion_counts_the_second_dense_arm_as_its_own_vote():
    def rr(i, **kw):
        return RetrievalResult(id=i, text=i, fact_type="world", **kw)

    semantic = [rr("a", similarity=0.9), rr("b", similarity=0.8)]
    bm25 = [rr("b", bm25_score=3.0)]
    v2 = [rr("c", similarity_v2=0.7), rr("b", similarity_v2=0.6)]
    merged = reciprocal_rank_fusion([semantic, bm25, v2], names=["semantic", "bm25", "semantic_v2"])
    by_id = {m.id if hasattr(m, "id") else m.retrieval.id: m for m in merged}
    assert set(by_id) == {"a", "b", "c"}
    assert by_id["c"].source_ranks == {"semantic_v2_rank": 1}
    assert by_id["b"].source_ranks["semantic_v2_rank"] == 2
    # the E5 score slot is only filled from the E5 arm
    assert by_id["c"].arm_scores.semantic is None
    assert [m.retrieval.id for m in merged][0] == "b"


def test_fusion_weight_accepts_second_dense_arm():
    from evolving_profile_api.config import _parse_fusion_weights

    assert _parse_fusion_weights("graph:0.5,semantic:0.6,semantic_v2:0.6") == {
        "graph": 0.5,
        "semantic": 0.6,
        "semantic_v2": 0.6,
    }


def test_rewrite_triggers_when_dense_models_disagree():
    from evolving_profile_api.engine.search.query_rewrite import assess_first_round

    sem = [f"a{i}" for i in range(20)]
    kw = sem[:5] + [f"k{i}" for i in range(15)]
    kwargs = dict(min_top_score=0.5, min_agreement=1, min_candidates=1)
    # Without the second arm, a confident first round does not trigger.
    assert not assess_first_round(sem, 0.95, kw, 50, **kwargs).trigger
    # Second arm agreeing: still no trigger.
    assert not assess_first_round(sem, 0.95, kw, 50, semantic_v2_ids=sem[:10], **kwargs).trigger
    # Second arm sharing <2 of the top 10: trigger with its own reason.
    d = assess_first_round(sem, 0.95, kw, 50, semantic_v2_ids=[sem[0]] + [f"g{i}" for i in range(9)], **kwargs)
    assert d.trigger and d.reasons == ["dense_disagree"]


def test_third_arm_uses_its_own_table_model_and_score_slot(monkeypatch):
    spec = dense_v2.QWEN3
    assert spec.dimensions == 1024 and spec.table == "memory_unit_dense_v3" and spec.last_token_pooling
    monkeypatch.delenv(spec.env_switch, raising=False)
    monkeypatch.setenv(dense_v2.ENV_SWITCH, "1")
    assert [a.arm for a in dense_v2.enabled_arms()] == ["semantic_v2"]
    monkeypatch.setenv(spec.env_switch, "true")
    assert [a.arm for a in dense_v2.enabled_arms()] == ["semantic_v2", "semantic_v3"]
    conn = _FakeConn([_row("world", 0.44)])
    out = asyncio.run(dense_v2.retrieve_dense_sql(spec, conn, "q", "b", ["world"], 10, query_vector=[0.0] * 1024))
    item = out["world"][0]
    assert item.similarity_v3 == pytest.approx(0.44)
    assert item.similarity_v2 is None and item.similarity is None
    query, params = conn.calls[0]
    assert "memory_unit_dense_v3" in query and "memory_unit_dense_v2" not in query
    assert params[2] == "gguf:Qwen3-Embedding-0.6B-Q8_0.gguf"


def test_fusion_weight_and_containers_accept_third_dense_arm():
    from evolving_profile_api.config import _parse_fusion_weights

    assert _parse_fusion_weights("semantic_v2:0.6,semantic_v3:0.6") == {"semantic_v2": 0.6, "semantic_v3": 0.6}
    assert RecallArms().semantic_v3 == []
    assert ParallelRetrievalResult(semantic=[], bm25=[], graph=[], temporal=None).semantic_v3 == []


def test_extra_arms_return_a_few_hundred_rows_whatever_the_budget(monkeypatch):
    def run(limit):
        conn = _FakeConn([])
        asyncio.run(dense_v2.retrieve_dense_v2_sql(conn, "q", "b", ["world"], limit, query_vector=[0.0] * 768))
        return conn.calls[0][1][3], conn.settings

    monkeypatch.delenv(dense_v2.ENV_LIMIT, raising=False)
    monkeypatch.delenv(dense_v2.ENV_EF_SEARCH, raising=False)
    assert run(1000) == (dense_v2.DEFAULT_LIMIT, [f"SET LOCAL hnsw.ef_search = {dense_v2.DEFAULT_EF_SEARCH}"])
    assert run(100)[0] == 100
    # 0 restores the earlier behaviour: follow the budget, keep the connection's own search width.
    monkeypatch.setenv(dense_v2.ENV_LIMIT, "0")
    monkeypatch.setenv(dense_v2.ENV_EF_SEARCH, "0")
    assert run(1000) == (1000, [])
    monkeypatch.setenv(dense_v2.ENV_LIMIT, "many")  # a typo keeps the default instead of failing recall
    monkeypatch.setenv(dense_v2.ENV_EF_SEARCH, "5000")
    assert run(1000) == (dense_v2.DEFAULT_LIMIT, ["SET LOCAL hnsw.ef_search = 1000"])


def test_models_load_one_at_a_time(monkeypatch):
    """llama.cpp swaps the process's stdout/stderr during a load; overlapping loads leave them on /dev/null."""
    import sys
    import threading
    import time
    import types

    from evolving_profile_api.engine.search import dense_v2

    loading, overlaps = [], []

    class FakeLlama:
        def __init__(self, **_):
            overlaps.append(len(loading))
            loading.append(1)
            time.sleep(0.05)
            loading.pop()

        def tokenize(self, *_a, **_k):
            return []

        def token_eos(self):
            return 0

    monkeypatch.setitem(sys.modules, "llama_cpp", types.SimpleNamespace(Llama=FakeLlama, LLAMA_POOLING_TYPE_LAST=3))
    monkeypatch.setattr(dense_v2, "_models", {})
    threads = [threading.Thread(target=dense_v2._llama, args=(arm,)) for arm in dense_v2.ARMS]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert overlaps == [0] * len(dense_v2.ARMS) and set(dense_v2._models) == {a.arm for a in dense_v2.ARMS}
