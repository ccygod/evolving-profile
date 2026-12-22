"""EP 7.0 M3 retrieval (workflow D3/D4/D5/D8/D12).

Unit tests (no database) for the CJK query terms, the typed-value extractor and its regexes,
weighted/stable fusion and the config parsers; database tests (test pg0) for the CJK keyword
column path, the typed-value arm, exact semantic scan, stable ordering and "flag off = unchanged".

All memory texts are fictional.
"""

from __future__ import annotations

import dataclasses
import json
import re
import uuid
from datetime import UTC, datetime

import pytest

from evolving_profile_api import config as config_mod
from evolving_profile_api.config import _get_raw_config, _parse_fusion_weights
from evolving_profile_api.engine import memory_engine as engine_mod
from evolving_profile_api.engine.search import link_expansion_retrieval as link_mod
from evolving_profile_api.engine.search import retrieval as retrieval_mod
from evolving_profile_api.engine.search.fusion import reciprocal_rank_fusion
from evolving_profile_api.engine.search.lexical_channels import (
    cjk_document_bigrams,
    cjk_query_terms,
    extract_query_values,
    has_cjk,
    tsquery_or_text,
    value_match_sql,
)
from evolving_profile_api.engine.search.types import RetrievalResult
from evolving_profile_api.engine.sql.postgresql import PostgreSQLDialect
from evolving_profile_api.engine.task_backend import fq_table

EMBED_DIM = 384
T0 = datetime(2026, 7, 1, tzinfo=UTC)


def _vec(*leading: float) -> str:
    values = list(leading) + [0.0] * (EMBED_DIM - len(leading))
    return "[" + ",".join(str(v) for v in values) + "]"


Q = _vec(1.0)


# --------------------------------------------------------------------------- CJK query terms


def test_cjk_query_terms_are_bigrams_of_each_run():
    assert cjk_query_terms("我儿子叫啥") == ["我儿", "儿子", "子叫", "叫啥"]


def test_cjk_query_terms_mixed_language_uses_both_tokenisations():
    terms = cjk_query_terms("Alpha Service 在8月发布的版本")
    assert terms[:2] == ["alpha", "service"]
    assert "发布" in terms and "版本" in terms
    assert "8" in terms


def test_cjk_query_terms_keep_dotted_words_whole_and_split():
    terms = cjk_query_terms("v0.3.0 和 gpt-4o")
    assert "v0.3.0" in terms and "gpt-4o" in terms and "gpt" in terms and "4o" in terms


def test_cjk_query_terms_single_char_run_and_dedup():
    assert cjk_query_terms("猫 猫 猫") == ["猫"]
    assert cjk_query_terms("") == []


def test_document_bigrams_match_query_bigrams():
    # The query side must produce exactly the lexemes the trigger writes for the same text.
    text = "测试项目 alpha 周报"
    doc = set(cjk_document_bigrams(text).split())
    query = {t for t in cjk_query_terms(text) if has_cjk(t)}
    assert query == doc


def test_tsquery_or_text_quotes_every_term():
    assert tsquery_or_text(["it's", "a\\b", "儿子"]) == "'it''s' | 'a\\\\b' | '儿子'"


# --------------------------------------------------------------------------- typed values


def _py(pattern: str) -> re.Pattern:
    """The ARE patterns used here are also valid Python regexes (fixed-width lookbehinds)."""
    return re.compile(pattern, re.IGNORECASE)


def test_money_value_matches_written_variants():
    (value,) = extract_query_values("合同金额是45万吗")
    assert value.kind == "money" and value.normalized == "cny:450000.00"
    rx = _py(value.pattern)
    for hit in ("预算45万元", "合计 450,000 元", "共450000元", "45.0万", "45w"):
        assert rx.search(hit), hit
    for miss in ("145万元", "4.5万", "46万", "450,0001"):
        assert not rx.search(miss), miss


def test_small_money_requires_a_unit():
    (value,) = extract_query_values("奖励200元")
    rx = _py(value.pattern)
    assert rx.search("每人奖励200元")
    assert not rx.search("端口 200 打开")
    assert "元" in value.required[-1]  # the unit is a required literal for the prefilter


def test_date_value_matches_chinese_iso_and_slash_forms():
    (value,) = extract_query_values("7月30日开会")
    assert value.kind == "date" and value.normalized == "--07-30"
    rx = _py(value.pattern)
    for hit in ("7月30日", "07月30号", "2026-07-30", "7/30"):
        assert rx.search(hit), hit
    for miss in ("17月30日", "7月3日", "2026-07-31"):
        assert not rx.search(miss), miss


def test_version_value_matches_with_or_without_v():
    (value,) = extract_query_values("现在是 v0.3.0 吗")
    rx = _py(value.pattern)
    assert rx.search("版本 0.3.0 已发布") and rx.search("V0.3.0")
    assert not rx.search("10.3.0") and not rx.search("0.3.01") and not rx.search("0.3.0.1")


def test_percent_count_and_code_values():
    kinds = {v.kind: v for v in extract_query_values("转化率20%，3台服务器，型号 AB12，单号 1234567")}
    assert set(kinds) >= {"percent", "count", "code"}
    assert _py(kinds["percent"].pattern).search("提升了 20 %")
    assert not _py(kinds["percent"].pattern).search("120%")
    assert _py(kinds["count"].pattern).search("一共3 台")


def test_no_values_in_plain_question():
    assert extract_query_values("我儿子叫什么名字") == []


def test_value_match_sql_numbers_params_from_first_param():
    values = extract_query_values("v0.3.0 和 7月30日")
    match_any, match_count, params = value_match_sql(values, 5)
    assert "$5" in match_any and f"${4 + len(params)}" in match_any
    assert match_count.count("::int") == len(values)
    assert "CASE WHEN" in match_any  # prefilter fixes evaluation order before the regex


def test_value_match_sql_empty():
    assert value_match_sql([], 3) == ("false", "0", [])


# --------------------------------------------------------------------------- fusion


def _r(doc_id: str, **kw) -> RetrievalResult:
    return RetrievalResult(id=doc_id, text=doc_id, fact_type="world", **kw)


def test_rrf_default_is_unchanged_by_new_parameters():
    lists = [[_r("a"), _r("b")], [_r("b"), _r("c")], [_r("c")]]
    plain = reciprocal_rank_fusion(lists)
    again = reciprocal_rank_fusion(lists, names=None, stable=False, weights=None)
    assert [m.id for m in plain] == [m.id for m in again]
    assert [m.rrf_score for m in plain] == [m.rrf_score for m in again]


def test_rrf_weights_downweight_an_arm():
    sem = [_r("solo"), _r("x")]
    graph = [_r("x"), _r("y")]
    bm25: list = []
    plain = reciprocal_rank_fusion([sem, bm25, graph])
    assert plain[0].id == "x"  # two correlated votes beat the semantic #1
    weighted = reciprocal_rank_fusion([sem, bm25, graph], weights={"graph": 0.0})
    assert weighted[0].id == "solo"
    quarter = {m.id: m.rrf_score for m in reciprocal_rank_fusion([sem, bm25, graph], weights={"graph": 0.25})}
    assert quarter["x"] == pytest.approx(1 / 62 + 0.25 / 61)
    assert quarter["y"] == pytest.approx(0.25 / 62)


def test_rrf_names_label_optional_arms():
    lists = [[_r("a")], [], [_r("b")], [_r("c")]]
    merged = reciprocal_rank_fusion(lists, names=["semantic", "bm25", "graph", "value"])
    by_id = {m.id: m for m in merged}
    assert by_id["c"].source_ranks == {"value_rank": 1}


def test_rrf_stable_breaks_ties_by_id():
    lists = [[_r("b")], [_r("a")]]  # equal scores
    assert [m.id for m in reciprocal_rank_fusion(lists)] == ["b", "a"]  # first seen
    assert [m.id for m in reciprocal_rank_fusion(lists, stable=True)] == ["a", "b"]


def test_parse_fusion_weights():
    assert _parse_fusion_weights("graph:0.5, value:1") == {"graph": 0.5, "value": 1.0}
    assert _parse_fusion_weights("") == {}
    assert _parse_fusion_weights("nope:1,graph:x,bm25:-1,semantic:2") == {"semantic": 2.0}


def test_graph_rank_ids_stable_tie_break(monkeypatch):
    scores = {"c": 0.5, "a": 0.5, "b": 0.9}
    cfg_on = dataclasses.replace(_get_raw_config(), recall_stable_ordering=True)
    cfg_off = dataclasses.replace(_get_raw_config(), recall_stable_ordering=False)
    monkeypatch.setattr(link_mod, "get_config", lambda: cfg_on)
    assert link_mod._rank_ids(scores) == ["b", "a", "c"]
    monkeypatch.setattr(link_mod, "get_config", lambda: cfg_off)
    assert link_mod._rank_ids(scores) == ["b", "c", "a"]


def test_m3_defaults_do_not_change_candidates_or_order():
    cfg = config_mod.HindsightConfig.__dataclass_fields__
    assert cfg["recall_cjk_bm25"].default is False
    assert cfg["recall_value_channel"].default is False
    assert cfg["recall_semantic_exact"].default is False
    assert cfg["recall_coverage_report"].default is False
    assert config_mod.DEFAULT_RECALL_FUSION_WEIGHTS == ""


# --------------------------------------------------------------------------- SQL shape (flags off = unchanged)


def test_dialect_arms_unchanged_when_flags_off():
    d = PostgreSQLDialect()
    sem = d.build_semantic_arm(
        table="t", cols="id", fact_type="world", embedding_param="$1", bank_id_param="$2", fetch_limit=5, min_similarity=0.3
    )
    assert sem.endswith("ORDER BY embedding <=> $1::vector LIMIT 5)")
    bm = d.build_bm25_arm(
        table="t", cols="id", fact_type="world", bank_id_param="$2", limit_param="$3", text_param="$4", bm25_language="simple"
    )
    assert "ts_rank_cd(search_vector, to_tsquery('simple', $4))" in bm
    assert bm.endswith("ORDER BY ts_rank_cd(search_vector, to_tsquery('simple', $4)) DESC LIMIT $3)")


def test_dialect_exact_and_cjk_forms():
    d = PostgreSQLDialect()
    sem = d.build_semantic_arm(
        table="t",
        cols="id",
        fact_type="world",
        embedding_param="$1",
        bank_id_param="$2",
        fetch_limit=5,
        min_similarity=0.3,
        exact=True,
        tie_break=True,
    )
    assert "(embedding <=> $1::vector) + 0 AS distance" in sem  # no vector index can serve this key
    assert "ORDER BY distance, id" in sem and "LIMIT 5" in sem
    assert sem.count("<=>") == 1  # the vector is read once per row; the floor reuses the distance
    assert sem.index("LIMIT 5") < sem.index(">= 0.3")
    bm = d.build_bm25_arm(
        table="t",
        cols="id",
        fact_type="world",
        bank_id_param="$2",
        limit_param="$3",
        text_param="$4",
        bm25_language="simple",
        vector_column="search_vector_cjk_v1",
        tie_break=True,
    )
    assert "search_vector_cjk_v1 @@ to_tsquery('simple', $4)" in bm
    assert "ts_rank(search_vector_cjk_v1, to_tsquery('simple', $4), 1)" in bm
    assert bm.endswith(", id LIMIT $3)")


# --------------------------------------------------------------------------- database tests


@pytest.fixture
def m3config(monkeypatch):
    """Override M3 switches on the config every retrieval module reads."""

    def apply(**overrides):
        cfg = dataclasses.replace(_get_raw_config(), **overrides)
        monkeypatch.setattr(retrieval_mod, "get_config", lambda: cfg)
        monkeypatch.setattr(link_mod, "get_config", lambda: cfg)
        monkeypatch.setattr(config_mod, "get_config", lambda: cfg)
        monkeypatch.setattr(engine_mod, "get_config", lambda: cfg)
        return cfg

    retrieval_mod.reset_cjk_column_cache()
    yield apply
    retrieval_mod.reset_cjk_column_cache()


async def _insert(conn, bank, text, *, emb=Q, fact_type="world", cjk=False, superseded_by=None):
    row = await conn.fetchrow(
        f"""
        INSERT INTO {fq_table("memory_units")}
            (bank_id, text, fact_type, embedding, event_date, mentioned_at, metadata, search_vector)
        VALUES ($1, $2, $3, $4::vector, $5, $5, '{{}}'::jsonb, to_tsvector('simple', $2))
        RETURNING id
        """,
        bank,
        text,
        fact_type,
        emb,
        T0,
    )
    unit_id = row["id"]
    if cjk:
        await conn.execute(
            f"UPDATE {fq_table('memory_units')} SET search_vector_cjk_v1 = "
            "to_tsvector('simple', $2) || to_tsvector('simple', $3) WHERE id = $1",
            unit_id,
            text,
            cjk_document_bigrams(text),
        )
    if superseded_by:
        await conn.execute(
            f"UPDATE {fq_table('memory_units')} SET superseded_by_id = $2::uuid WHERE id = $1",
            unit_id,
            uuid.UUID(superseded_by),
        )
    return str(unit_id)


async def _clean(conn, bank):
    await conn.execute(f"DELETE FROM {fq_table('memory_units')} WHERE bank_id = $1", bank)


@pytest.mark.asyncio
async def test_cjk_keyword_arm_finds_chinese_memories(memory, m3config):
    bank = "test_m3_cjk"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        tx = conn.transaction()
        await tx.start()
        try:
            # The CJK column is created outside Alembic in deployments; add it only inside this
            # transaction so the shared test schema is left untouched.
            await conn.execute(
                f"ALTER TABLE {fq_table('memory_units')} ADD COLUMN IF NOT EXISTS search_vector_cjk_v1 tsvector"
            )
            target = await _insert(conn, bank, "示例小组的周会改到每周三上午", cjk=True)
            await _insert(conn, bank, "无关的天气记录：今天多云", cjk=True)

            m3config(recall_cjk_bm25=False)
            off = await retrieval_mod.retrieve_semantic_bm25_combined_sql(conn, Q, "周会改到哪天了", bank, ["world"], 10)
            assert off["world"].bm25 == []  # whitespace tokenizer: one long token, no match

            m3config(recall_cjk_bm25=True, recall_cjk_bm25_banks=[bank], text_search_extension="native")
            on = await retrieval_mod.retrieve_semantic_bm25_combined_sql(conn, Q, "周会改到哪天了", bank, ["world"], 10)
            assert [r.id for r in on["world"].bm25][:1] == [target]

            # bank scoping: another bank keeps the old column
            retrieval_mod.reset_cjk_column_cache()
            m3config(recall_cjk_bm25=True, recall_cjk_bm25_banks=["some-other-bank"], text_search_extension="native")
            scoped = await retrieval_mod.retrieve_semantic_bm25_combined_sql(
                conn, Q, "周会改到哪天了", bank, ["world"], 10
            )
            assert scoped["world"].bm25 == []
        finally:
            await tx.rollback()
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_cjk_keyword_arm_falls_back_when_column_missing(memory, m3config):
    bank = "test_m3_cjk_missing"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        await _insert(conn, bank, "alpha beta gamma")
        m3config(recall_cjk_bm25=True, recall_cjk_bm25_column="no_such_cjk_column", text_search_extension="native")
        res = await retrieval_mod.retrieve_semantic_bm25_combined_sql(conn, Q, "alpha", bank, ["world"], 10)
        assert len(res["world"].bm25) == 1  # default column still searched, no error
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_value_arm_matches_written_variants_only(memory, m3config):
    bank = "test_m3_value"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        a = await _insert(conn, bank, "示例项目合同金额为45万元")
        b = await _insert(conn, bank, "示例项目预算 450,000 元，7月30日签约")
        await _insert(conn, bank, "示例项目报价46万元")
        old = await _insert(conn, bank, "旧记录：金额45万", superseded_by=a)
        await _insert(conn, bank, "观察：45万的合同", fact_type="observation")
        m3config(memory_supersession_enabled=True)
        res = await retrieval_mod.retrieve_value_channel_sql(conn, "45万的合同7月30日签吗", Q, bank, ["world"], 50)
        ids = [r.id for r in res["world"]]
        assert ids[0] == b  # two query values matched
        assert set(ids) == {a, b}  # 46万 is not 45万; superseded and other fact types excluded
        assert old not in ids
        assert res["world"][0].value_matches == 2 and res["world"][0].value_rank == 1
        none = await retrieval_mod.retrieve_value_channel_sql(conn, "合同签了吗", Q, bank, ["world"], 50)
        assert none == {"world": []}
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_value_arm_flows_through_recall_unified(memory, m3config):
    from evolving_profile_api.engine.memories import get_memories

    bank = "test_m3_value_unified"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        target = await _insert(conn, bank, "示例服务升级到 v2.7.1")
    m3config(recall_value_channel=False)
    arms = await get_memories().recall_unified(
        conn=pool, bank_id=bank, fact_types=["world"], query_embedding=Q, query_text="v2.7.1 何时上线", limit=10,
        enable_graph=False,
    )
    assert arms["world"].value == []
    m3config(recall_value_channel=True, recall_value_channel_limit=5)
    arms = await get_memories().recall_unified(
        conn=pool, bank_id=bank, fact_types=["world"], query_embedding=Q, query_text="v2.7.1 何时上线", limit=10,
        enable_graph=False,
    )
    assert [r.id for r in arms["world"].value] == [target]
    async with pool.acquire() as conn:
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_exact_semantic_scan_and_stable_ties(memory, m3config):
    bank = "test_m3_exact"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        # Three duplicates share one embedding: an exact tie on similarity.
        ids = [await _insert(conn, bank, f"重复的示例记录 {i}") for i in range(3)]
        far = await _insert(conn, bank, "较远的示例记录", emb=_vec(0.6, 0.8))
        m3config(recall_semantic_exact=True, recall_stable_ordering=True)
        first = await retrieval_mod.retrieve_semantic_bm25_combined_sql(conn, Q, "示例", bank, ["world"], 10)
        second = await retrieval_mod.retrieve_semantic_bm25_combined_sql(conn, Q, "示例", bank, ["world"], 10)
        order = [r.id for r in first["world"].semantic]
        assert order == [r.id for r in second["world"].semantic]
        assert order[:3] == sorted(ids) and order[3] == far
        m3config(recall_semantic_exact=False, recall_stable_ordering=True)
        ann = await retrieval_mod.retrieve_semantic_bm25_combined_sql(conn, Q, "示例", bank, ["world"], 10)
        assert [r.id for r in ann["world"].semantic][:3] == sorted(ids)  # Python tie-break on the ANN path too
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_coverage_helper_reports_scope_and_cuts(memory):
    bank = "test_m3_coverage"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        for i in range(4):
            await _insert(conn, bank, f"示例记录 {i}")
    cov = await memory._recall_coverage(
        backend=pool,
        bank_id=bank,
        fact_types=["world"],
        arm_counts={"semantic": 4, "bm25": 0, "graph": 0, "temporal": 0, "value": 0},
        saturated_arms=set(),
        per_arm_limit=10,
        fused=4,
        pool_size=100,
        pool_cut=0,
        rerank_limit=20,
        scored=4,
        before_token_budget=4,
        returned=4,
    )
    assert cov["scope_total"] == 4 and cov["exhaustive"] is True
    cut = await memory._recall_coverage(
        backend=pool,
        bank_id=bank,
        fact_types=["world"],
        arm_counts={"semantic": 10},
        saturated_arms={"semantic"},
        per_arm_limit=10,
        fused=10,
        pool_size=5,
        pool_cut=5,
        rerank_limit=20,
        scored=5,
        before_token_budget=5,
        returned=3,
    )
    assert cut["exhaustive"] is False and cut["cut"] == {"pool": 5, "rerank_limit": 0, "token_budget": 2}
    json.dumps(cut)  # serialisable for the HTTP response
    async with pool.acquire() as conn:
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_recall_end_to_end_switches_off_vs_on(memory, request_context, m3config):
    """Full recall: every M3 switch off gives no coverage block; all on still returns the
    memory, adds the coverage report, and repeats identically (D12)."""
    bank = f"test_m3_e2e_{uuid.uuid4().hex[:8]}"
    await memory._ensure_bank_exists(bank, request_context)
    pool = await memory._get_pool()
    emb = memory.embeddings.encode(["示例团队把发布日期定在 2026-08-15，版本 v3.2.0"])[0]
    emb_str = "[" + ",".join(str(float(x)) for x in emb) + "]"
    async with pool.acquire() as conn:
        target = await _insert(conn, bank, "示例团队把发布日期定在 2026-08-15，版本 v3.2.0", emb=emb_str)
        await _insert(conn, bank, "无关记录：午饭吃了面", emb=emb_str)

    m3config(recall_coverage_report=False)
    off = await memory.recall_async(bank_id=bank, query="v3.2.0 什么时候发布", request_context=request_context)
    assert off.coverage is None
    assert target in [r.id for r in off.results]

    m3config(
        recall_coverage_report=True,
        recall_value_channel=True,
        recall_semantic_exact=True,
        recall_stable_ordering=True,
        recall_fusion_weights={"graph": 0.5},
    )
    on = await memory.recall_async(bank_id=bank, query="v3.2.0 什么时候发布", request_context=request_context)
    again = await memory.recall_async(bank_id=bank, query="v3.2.0 什么时候发布", request_context=request_context)
    assert [r.id for r in on.results][:1] == [target]
    assert [r.id for r in on.results] == [r.id for r in again.results]
    cov = on.coverage
    assert cov["scope_total"] == 2 and cov["arm_candidates"]["value"] == 1
    assert cov["returned"] == len(on.results)
    async with pool.acquire() as conn:
        await _clean(conn, bank)


def test_a_code_that_loses_its_digits_does_not_break_the_value_channel():
    # The pattern sees the 3, then backs off to "ab-cd" because a Chinese character follows it.
    values = extract_query_values("ab-cd-3个文件，合同金额45万")
    assert [value.kind for value in values] == ["money"]
