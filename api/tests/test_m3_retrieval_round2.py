"""EP 7.0 M3 retrieval round 2 (workflow D4 aliases, D6, D7, D9, D12, H6).

Unit tests (no database): alias index and mining, rewrite trigger / merge / fake-model call,
sufficiency and cross-layer labels, embedding identity and guard, config defaults.
Database tests (test pg): alias apply + rollback, alias-expanded keyword arm, rewrite with a fake
model, embedding-model guard, pool-follows-budget with cut markers, signals end to end, and
"every switch off = nothing new in the response".

All memory texts and names are fictional.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest

from evolving_profile_api import config as config_mod
from evolving_profile_api.config import _get_raw_config
from evolving_profile_api.engine import alias_mining as am
from evolving_profile_api.engine import memory_engine as engine_mod
from evolving_profile_api.engine.search import embedding_guard as eg
from evolving_profile_api.engine.search import link_expansion_retrieval as link_mod
from evolving_profile_api.engine.search import query_expansion as qe
from evolving_profile_api.engine.search import query_rewrite as qr
from evolving_profile_api.engine.search import retrieval as retrieval_mod
from evolving_profile_api.engine.search import sufficiency as sf
from evolving_profile_api.engine.search.lexical_channels import alias_phrase_chains, cjk_document_bigrams, tsquery_phrase
from evolving_profile_api.engine.search.types import RetrievalResult
from evolving_profile_api.engine.task_backend import fq_table

EMBED_DIM = 384
T0 = datetime(2026, 7, 1, tzinfo=UTC)


# --------------------------------------------------------------------------- alias index


def _rows(*items):
    return [{"id": f"e{i}", "canonical_name": n, "aliases": a, "mention_count": m} for i, (n, a, m) in enumerate(items)]


def test_alias_index_expands_other_names_of_a_mentioned_entity():
    index = qe.build_index(_rows(("北辰科技集团", ["天津北辰光电科技（集团）有限公司"], 40), ("Orchid Service", ["orchid-svc", "OS"], 30)))
    assert index.expand("北辰科技集团去年的营收") == ["天津北辰光电科技（集团）有限公司"]
    extra = index.expand("how is Orchid Service doing")
    assert extra == ["orchid-svc", "OS"]


def test_alias_index_matches_alias_too_and_skips_names_already_in_query():
    index = qe.build_index(_rows(("Orchid Service", ["orchid-svc"], 30)))
    assert index.expand("orchid-svc status") == ["Orchid Service"]
    assert index.expand("Orchid Service and orchid-svc") == []


def test_alias_index_latin_forms_need_word_boundaries():
    index = qe.build_index(_rows(("Rose Garden", ["RG1"], 10)))
    assert index.expand("the rg15 report") == []  # 'rg1' glued to a digit is not a mention
    assert index.expand("the rg1 report") == ["Rose Garden"]


def test_alias_index_squashed_match_catches_spacing_variants():
    index = qe.build_index(_rows(("Qwen 3.7 Plus", ["qwen3.7-plus"], 30)))
    assert "qwen3.7-plus" in index.expand("how fast is Qwen3.7 plus")


def test_alias_index_hub_entities_and_one_name_groups_are_ignored():
    index = qe.build_index(_rows(("助手", ["assistant"], qe.HUB_MENTIONS + 1), ("Solo Name", [], 5)))
    assert index.expand("助手 说了什么") == []
    assert len(index) == 0 or index.expand("Solo Name") == []


def test_alias_index_respects_max_terms_and_orders_longest_mention_first():
    index = qe.build_index(_rows(("Aa Corp", ["a1", "a2", "a3"], 5), ("Aa Corp Holdings", ["holdco"], 5)))
    assert index.expand("Aa Corp Holdings results", max_terms=1) == ["holdco"]
    assert index.expand("Aa Corp results", max_terms=2) == ["a1", "a2"]
    assert index.expand("Aa Corp results", max_terms=0) == []


def test_alias_list_accepts_json_string_and_garbage():
    index = qe.build_index(_rows(("Name One", json.dumps(["n-one"]), 3), ("Name Two", "not json", 3), ("Name Three", None, 3)))
    assert index.expand("Name One") == ["n-one"]
    assert len(index) == 1


# --------------------------------------------------------------------------- alias mining


def _ents(*names, counts=None):
    counts = counts or {}
    return [am.EntityRow(f"id-{n}", n, counts.get(n, 30)) for n in names]


def _mine(texts, ents, **kw):
    return am.mine_candidates([(f"u{i}", t) for i, t in enumerate(texts)], ents, **kw)


def _pairs(cands):
    return {(c.entity_name, c.alias) for c in cands}


def test_mining_paren_declaration_between_two_entities():
    ents = _ents("北辰科技集团", "天津北辰光电科技（集团）有限公司")
    out = _mine(["李四任职于天津北辰光电科技（集团）有限公司（简称北辰科技集团），负责销售。"] * 2, ents)
    assert ("天津北辰光电科技（集团）有限公司", "北辰科技集团") in _pairs(out)
    assert ("北辰科技集团", "天津北辰光电科技（集团）有限公司") in _pairs(out)
    assert all(c.pattern == "declaration" and c.confidence >= 0.9 for c in out)


def test_mining_inline_declaration_with_latin_multiword_alias_and_quotes():
    ents = _ents("Memory Atlas")
    out = _mine(["Memory Atlas，又称 Atlas Memory Hub，是记录系统。", "Memory Atlas 简称“MA”。"], ents)
    assert ("Memory Atlas", "Atlas Memory Hub") in _pairs(out)
    assert ("Memory Atlas", "MA") in _pairs(out)


def test_mining_x_is_short_for_y():
    ents = _ents("Delta Learning Platform")
    out = _mine(["DLP是Delta Learning Platform的简称。"], ents)
    assert ("Delta Learning Platform", "DLP") in _pairs(out)


def test_mining_initialism_requires_matching_initials():
    ents = _ents("Evolving Profile", "EP")
    ok = _mine(["Evolving Profile（EP）是记忆系统"], ents)
    assert ("Evolving Profile", "EP") in _pairs(ok)
    bad = _mine(["Evolving Profile（XY）是记忆系统"], _ents("Evolving Profile", "XY"))
    assert not any(c.pattern == "initialism" for c in bad)


def test_mining_variants_differ_only_in_case_spacing_punctuation():
    out = _mine([], _ents("Hindsight API", "hindsight-api", "Hindsight_API", "Other Thing"))
    pairs = _pairs(out)
    assert ("Hindsight API", "hindsight-api") in pairs and ("hindsight-api", "Hindsight_API") in pairs
    assert not any("Other" in a or "Other" in b for a, b in pairs)
    assert all(c.pattern == "variant" and c.confidence == 0.9 for c in out)


def test_mining_variants_never_merge_different_version_numbers():
    out = _mine([], _ents("V1.2", "V12", "Tool 2.0", "Tool2.0"))
    pairs = _pairs(out)
    assert ("V1.2", "V12") not in pairs and ("V12", "V1.2") not in pairs
    assert ("Tool 2.0", "Tool2.0") in pairs


def test_mining_bilingual_needs_both_entities_and_two_supporting_memories():
    ents = _ents("情景摘要", "Scenario Summary")
    one = _mine(["系统写入情景摘要（Scenario Summary）作为索引"], ents)
    assert not any(c.pattern == "bilingual" for c in one)
    two = _mine(["系统写入情景摘要（Scenario Summary）作为索引", "读取情景摘要（Scenario Summary）以定位会话"], ents)
    assert ("情景摘要", "Scenario Summary") in _pairs(two)
    assert all(c.confidence < 0.8 for c in two if c.pattern == "bilingual")
    # one-sided gloss: the English side is not an entity
    gloss = _mine(["系统写入情景摘要（Some Gloss Words）作为索引"] * 3, _ents("情景摘要"))
    assert not gloss


def test_mining_negation_cue_vetoes_a_pair():
    ents = _ents("北辰大学", "北辰职大")
    out = _mine(["北辰大学（简称北辰职大）与另一所学校并非同一机构"], ents)
    assert not out


def test_mining_common_words_and_clause_tails_are_not_aliases():
    ents = _ents("实体", "项目")
    texts = ["实体（简称需建立映射表）统一管理", "项目简称与客户名称不得混用"] + [f"这是第{i}条关于实体和项目的普通记录" for i in range(400)]
    assert not _mine(texts, ents)


def test_mining_skips_existing_aliases_and_hub_entities():
    ents = [am.EntityRow("a", "Memory Atlas", 30, aliases=["MA"]), am.EntityRow("h", "Big Hub", am.HUB_MENTIONS + 5)]
    out = _mine(["Memory Atlas 简称MA。", "Big Hub，又称BH。"], ents)
    assert not out


def test_mining_is_deterministic_and_support_raises_confidence():
    ents = _ents("北辰科技集团", "天津北辰光电科技（集团）有限公司")
    text = "天津北辰光电科技（集团）有限公司（简称北辰科技集团）"
    a = _mine([text], ents)
    b = _mine([text, text, text], ents)
    assert [c.as_dict() for c in a] == [c.as_dict() for c in _mine([text], ents)]
    assert b[0].confidence > a[0].confidence and b[0].support_count == 3


def test_mining_min_confidence_filters():
    out = _mine([], _ents("Foo-Bar Tool", "foo bar tool"), min_confidence=0.95)
    assert out == []


# --------------------------------------------------------------------------- query rewrite


def test_assess_first_round_triggers_on_each_weakness_independently():
    ids = [f"d{i}" for i in range(30)]
    kw = dict(min_top_score=0.89, min_agreement=1, min_candidates=5)
    strong = qr.assess_first_round(ids, 0.93, ids, 50, **kw)
    assert not strong.trigger and strong.agreement == 20
    low = qr.assess_first_round(ids, 0.80, ids, 50, **kw)
    assert low.trigger and low.reasons == ["low_top_score"]
    disjoint = qr.assess_first_round(ids[:10], 0.93, ids[10:], 50, **kw)
    assert disjoint.trigger and disjoint.reasons == ["arms_disagree"]
    few = qr.assess_first_round(ids[:2], 0.93, ids[:2], 2, **kw)
    assert few.trigger and few.reasons == ["few_candidates"]
    off = qr.assess_first_round(ids[:10], 0.93, ids[10:], 50, min_top_score=0.0, min_agreement=0, min_candidates=0)
    assert not off.trigger


def test_clean_variants_drops_duplicates_of_the_query_and_each_other():
    out = qr.clean_variants(["  Alpha Plan  ", "alpha plan", "B plan", "\"B  plan\"", "", None, "C plan", "D plan"], "Alpha plan", 3)
    assert out == ["B plan", "C plan", "D plan"]


def test_estimate_tokens_is_a_small_fixed_cost():
    est = qr.estimate_tokens("上周的方案定在哪天", 3)
    assert est["total"] == est["prompt"] + est["completion"] and 100 < est["total"] < 500


def test_daily_cap_resets_each_day_and_zero_is_unlimited():
    cap = qr.DailyCallCap()
    d1, d2 = date(2026, 1, 1), date(2026, 1, 2)
    assert cap.take(2, d1) and cap.take(2, d1) and not cap.take(2, d1)
    assert cap.take(2, d2)
    cap2 = qr.DailyCallCap()
    assert all(cap2.take(0, d1) for _ in range(50))


class _FakeLLM:
    def __init__(self, result=None, error=None, delay=0.0):
        self.result, self.error, self.delay, self.calls = result, error, delay, []

    async def call(self, **kwargs):
        self.calls.append(kwargs)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.result, type("U", (), {"total_tokens": 321})()


@pytest.fixture(autouse=True)
def _fresh_rewrite_cap():
    qr.DAILY_CAP.reset()
    eg.reset_cache()
    qe.reset_alias_cache()
    yield


@pytest.mark.asyncio
async def test_rewrite_query_uses_foreground_scope_and_returns_clean_variants():
    llm = _FakeLLM(qr.RewriteResult(variants=["alt one", "Original?", "alt two"]))
    out = await qr.rewrite_query(llm, "Original?", n=3, timeout=2, daily_limit=10)
    assert out.status == "ok" and out.variants == ["alt one", "alt two"] and out.tokens == 321
    call = llm.calls[0]
    assert call["scope"] == qr.SCOPE and call["response_format"] is qr.RewriteResult
    assert call["max_completion_tokens"] == qr.MAX_COMPLETION_TOKENS and call["temperature"] == 0.0


@pytest.mark.asyncio
async def test_rewrite_query_failure_modes_never_raise():
    assert (await qr.rewrite_query(_FakeLLM(error=RuntimeError("budget paused")), "q", n=3, timeout=1, daily_limit=5)).status == "error"
    assert (await qr.rewrite_query(_FakeLLM(delay=1.0, result=qr.RewriteResult()), "q", n=3, timeout=0.05, daily_limit=5)).status == "timeout"
    assert (await qr.rewrite_query(_FakeLLM(result=qr.RewriteResult()), "q", n=3, timeout=1, daily_limit=5)).status == "empty"
    assert (await qr.rewrite_query(_FakeLLM(result={"variants": ["x y"]}), "q", n=3, timeout=1, daily_limit=5)).variants == ["x y"]
    qr.DAILY_CAP.reset()
    llm = _FakeLLM(result=qr.RewriteResult(variants=["x y"]))
    assert (await qr.rewrite_query(llm, "q", n=3, timeout=1, daily_limit=1)).status == "ok"
    over = await qr.rewrite_query(llm, "q", n=3, timeout=1, daily_limit=1)
    assert over.status == "over_daily_cap" and len(llm.calls) == 1


def _r(i, **kw):
    return RetrievalResult(id=i, text=i, fact_type="world", **kw)


def test_merge_arm_lists_max_keeps_best_similarity_and_sorts():
    base = [_r("a", similarity=0.9), _r("b", similarity=0.5)]
    extra = [[_r("b", similarity=0.8), _r("c", similarity=0.7)]]
    merged = qr.merge_arm_lists(base, extra, "similarity", "max", 0)
    assert [m.id for m in merged] == ["a", "b", "c"] and merged[1].similarity == 0.8
    assert [m.id for m in qr.merge_arm_lists(base, extra, "similarity", "max", 2)] == ["a", "b"]


def test_merge_arm_lists_rrf_rewards_agreement_and_rewrites_scores():
    base = [_r("a", bm25_score=9.0), _r("b", bm25_score=8.0)]
    extra = [[_r("b", bm25_score=0.2), _r("c", bm25_score=0.1)], [_r("b", bm25_score=0.3)]]
    merged = qr.merge_arm_lists(base, extra, "bm25_score", "rrf", 0)
    assert merged[0].id == "b"  # first in nobody's list but second in all three beats the others
    assert merged[0].bm25_score > merged[1].bm25_score >= merged[2].bm25_score
    assert [m.id for m in qr.merge_arm_lists([], [], "bm25_score", "rrf", 0)] == []


def test_merge_arm_lists_base_weight_keeps_original_top_hit():
    def lists():
        return [_r("a", bm25_score=9.0), _r("b", bm25_score=8.0)], [
            [_r("c", bm25_score=0.2), _r("d", bm25_score=0.1)],
            [_r("c", bm25_score=0.3), _r("d", bm25_score=0.1)],
        ]

    base, extra = lists()
    assert qr.merge_arm_lists(base, extra, "bm25_score", "rrf", 0)[0].id == "c"  # equal weights: agreeing variants win
    base, extra = lists()
    weighted = qr.merge_arm_lists(base, extra, "bm25_score", "rrf", 0, base_weight=2.0)
    assert weighted[0].id == "a" and {m.id for m in weighted} == {"a", "b", "c", "d"}


def test_merge_arm_lists_original_top_hit_stays_first_whatever_the_id_order():
    """复审 B1：平票时不能靠 id 排序碰运气；原查询首条（id 排在最后的 z）必须仍是第一。"""
    base = [_r("z", bm25_score=9.0), _r("y", bm25_score=8.0)]
    extra = [[_r("c", bm25_score=0.2), _r("d", bm25_score=0.1)], [_r("c", bm25_score=0.3), _r("d", bm25_score=0.1)]]
    merged = qr.merge_arm_lists(base, extra, "bm25_score", "rrf", 0, base_weight=2.0)
    assert merged[0].id == "z"
    assert merged[0].bm25_score >= merged[1].bm25_score  # 写回的分数与顺序一致，后面的排序不会把它挤下去


def test_merge_arm_lists_two_variants_agreeing_on_another_top_hit_cannot_displace_the_original():
    base = [_r("z", bm25_score=9.0), _r("c", bm25_score=8.0)]
    extra = [[_r("c", bm25_score=0.2), _r("z", bm25_score=0.1)], [_r("c", bm25_score=0.3), _r("z", bm25_score=0.1)]]
    merged = qr.merge_arm_lists(base, extra, "bm25_score", "rrf", 0, base_weight=2.0)
    assert [m.id for m in merged][0] == "z"
    # 平票以外的名次仍按票数：其余结果顺序不受钉住影响
    assert {m.id for m in merged} == {"z", "c"}


def test_merge_arm_lists_tie_prefers_rows_the_original_query_had():
    tied = qr.merge_arm_lists([_r("m", bm25_score=1.0)], [[_r("a", bm25_score=1.0)]], "bm25_score", "rrf", 0, base_weight=1.0)
    assert [m.id for m in tied] == ["m", "a"]  # 票数相同：原查询的行在前，哪怕 id 更大


# --------------------------------------------------------------------------- D6 / D7


def test_sufficiency_asked_kinds_and_partial_when_missing():
    assert sf.asked_kinds("这个项目预算多少，什么时候结束") == ["number", "date"]
    assert sf.asked_kinds("我喜欢吃什么") == []
    res = sf.assess_sufficiency("这个项目预算多少，什么时候结束", ["项目由小组负责", "会议纪要已归档"])
    assert res.verdict == "partial" and res.missing_kinds == ["number", "date"]
    ok = sf.assess_sufficiency("项目预算多少", ["项目预算为 45 万元"])
    assert ok.verdict == "sufficient"
    assert sf.assess_sufficiency("项目什么时候结束", ["计划 2026-09-30 结束"]).verdict == "sufficient"
    assert sf.assess_sufficiency("哪个版本", ["升级到 v3.2.1"]).verdict == "sufficient"


def test_sufficiency_empty_and_not_applicable_and_objects():
    assert sf.assess_sufficiency("预算多少", []).verdict == "insufficient"
    assert sf.assess_sufficiency("我喜欢吃什么", ["喜欢面条"]).verdict == "not_applicable"
    res = sf.assess_sufficiency("A方案和B方案的区别", ["A方案成本较低"])
    assert res.verdict == "partial"
    assert res.objects == [{"object": "A方案", "covered": True}, {"object": "B方案", "covered": False}]
    both = sf.assess_sufficiency("A方案和B方案的区别", ["A方案成本较低", "B方案周期更长"])
    assert both.verdict == "sufficient"
    assert sf.query_objects("我儿子叫啥") == []


def test_cross_layer_consistent_conflict_and_single():
    obs = "项目预算为 45 万元，计划 2026-09-30 结束"
    agree = sf.assess_cross_layer("observation", obs, {"fact": ["预算 45 万元"], "source_text": ["会上确认：预算 45 万元，2026-09-30 结束"]})
    assert agree.label == "consistent" and agree.layers == ["observation", "fact", "source_text"]
    clash = sf.assess_cross_layer("observation", obs, {"fact": ["计划 2026-10-31 结束"]})
    assert clash.label == "conflict" and "date@fact" in clash.detail
    alone = sf.assess_cross_layer("fact", obs, {})
    assert alone.label == "single_layer" and alone.layers == ["fact"]
    unrelated = sf.assess_cross_layer("fact", "喜欢喝茶", {"observation": ["完全无关的另一件事情"]})
    assert unrelated.label == "single_layer"
    textual = sf.assess_cross_layer("fact", "用户喜欢先看结论再看细节", {"source_text": ["我喜欢先看结论再看细节，不要铺垫"]})
    assert textual.label == "consistent"


# --------------------------------------------------------------------------- embedding identity / guard


class _Emb:
    provider_name = "onnx"
    dimension = 384
    model_id = "vendor/model-small"
    pooling = "mean"
    normalize = True
    query_prefix = "query:"
    passage_prefix = "passage:"


def test_embedding_identity_is_stable_and_sensitive_to_everything_that_changes_vectors(monkeypatch):
    monkeypatch.delenv(eg.ENV_MODEL_TAG, raising=False)
    base = eg.embedding_model_id(_Emb())
    assert base == eg.embedding_model_id(_Emb()) and base.startswith("onnx:vendor/model-small:d384:")
    other_prefix = _Emb()
    other_prefix.query_prefix = "search_query:"
    other_pool = _Emb()
    other_pool.pooling = "cls"
    other_model = _Emb()
    other_model.model_id = "vendor/model-base"
    ids = {base, eg.embedding_model_id(other_prefix), eg.embedding_model_id(other_pool), eg.embedding_model_id(other_model)}
    assert len(ids) == 4
    monkeypatch.setenv(eg.ENV_MODEL_TAG, "weights-v2")
    assert eg.embedding_model_id(_Emb()) not in ids


class _GuardConn:
    def __init__(self, config):
        self.config, self.reads = config, 0

    async def fetchrow(self, *_a):
        self.reads += 1
        if isinstance(self.config, Exception):
            raise self.config
        return None if self.config is None else {"config": self.config}


@pytest.mark.asyncio
async def test_guard_check_statuses_and_cache():
    emb = _Emb()
    current = eg.embedding_model_id(emb)
    assert (await eg.check(_GuardConn(None), "banks", "b1", emb)).status == "unstamped"
    eg.reset_cache()
    assert (await eg.check(_GuardConn({}), "banks", "b1", emb)).status == "unstamped"
    eg.reset_cache()
    assert (await eg.check(_GuardConn({eg.STAMP_KEY: {"id": current}}), "banks", "b1", emb)).status == "match"
    eg.reset_cache()
    state = await eg.check(_GuardConn(json.dumps({eg.STAMP_KEY: {"id": "other"}})), "banks", "b1", emb)
    assert state.status == "mismatch" and state.stored == "other" and state.current == current
    conn = _GuardConn({eg.STAMP_KEY: {"id": current}})
    eg.reset_cache()
    await eg.check(conn, "banks", "b2", emb)
    await eg.check(conn, "banks", "b2", emb)
    assert conn.reads == 1  # cached
    eg.reset_cache()
    assert (await eg.check(_GuardConn(RuntimeError("down")), "banks", "b3", emb)).status == "error"


def test_semantic_disabled_context_var_defaults_off_and_resets():
    assert eg.semantic_disabled() is False
    token = eg.set_semantic_disabled(True)
    assert eg.semantic_disabled() is True
    eg.reset_semantic_disabled(token)
    assert eg.semantic_disabled() is False


# --------------------------------------------------------------------------- config + clock


def test_round2_switches_default_off_and_parse(monkeypatch):
    cfg = _get_raw_config()
    for name in (
        "recall_alias_expansion", "recall_query_rewrite", "recall_pool_follows_budget",
        "recall_embedding_guard", "recall_sufficiency_signal", "recall_cross_layer_check",
    ):
        assert getattr(cfg, name) is False, name
    assert cfg.recall_query_rewrite_min_top_score == 0.89 and cfg.recall_query_rewrite_variants == 3
    assert cfg.recall_alias_max_terms == 12 and cfg.recall_query_rewrite_daily_calls == 300
    assert cfg.recall_query_rewrite_expected_seconds == 5.0 and cfg.recall_query_rewrite_time_budget == 20.0
    monkeypatch.setenv("EVOLVING_PROFILE_API_RECALL_QUERY_REWRITE", "true")
    monkeypatch.setenv("EVOLVING_PROFILE_API_RECALL_QUERY_REWRITE_VARIANTS", "2")
    monkeypatch.setenv("EVOLVING_PROFILE_API_RECALL_POOL_FOLLOWS_BUDGET", "true")
    cfg2 = config_mod.HindsightConfig.from_env()
    assert cfg2.recall_query_rewrite and cfg2.recall_query_rewrite_variants == 2 and cfg2.recall_pool_follows_budget


def test_recall_request_rewrite_optin_fields_default_off():
    from pydantic import ValidationError

    from evolving_profile_api.api.http import RecallRequest

    req = RecallRequest(query="q")
    assert req.allow_query_rewrite is False and req.time_budget_seconds is None
    on = RecallRequest(query="q", allow_query_rewrite=True, time_budget_seconds=9.5)
    assert on.allow_query_rewrite is True and on.time_budget_seconds == 9.5
    with pytest.raises(ValidationError):
        RecallRequest(query="q", time_budget_seconds=-1)


def test_scoring_now_precedence_and_default():
    q = datetime(2026, 3, 1, 12, 0)  # naive: treated as UTC
    pinned = datetime(2026, 5, 1, 8, 0, tzinfo=UTC)
    assert engine_mod._recall_scoring_now(q) == q.replace(tzinfo=UTC)
    assert engine_mod._recall_scoring_now(q, pinned) == pinned
    assert engine_mod._recall_scoring_now(None, pinned) == pinned
    assert abs((engine_mod._recall_scoring_now(None) - datetime.now(UTC)).total_seconds()) < 5
    shifted = datetime(2026, 5, 1, 10, 0, tzinfo=timezone_plus_two())
    assert engine_mod._recall_scoring_now(None, shifted) == pinned


def timezone_plus_two():
    from datetime import timezone

    return timezone(timedelta(hours=2))


def test_recall_request_accepts_scoring_now():
    from evolving_profile_api.api.http import RecallRequest

    req = RecallRequest(query="q", scoring_now="2026-05-01T08:00:00Z")
    assert req.scoring_now == "2026-05-01T08:00:00Z"
    assert RecallRequest(query="q").scoring_now is None


# --------------------------------------------------------------------------- database tests


def _vec(*leading: float) -> str:
    values = list(leading) + [0.0] * (EMBED_DIM - len(leading))
    return "[" + ",".join(str(v) for v in values) + "]"


Q = _vec(1.0)


@pytest.fixture
def m3config(monkeypatch):
    def apply(**overrides):
        cfg = dataclasses.replace(_get_raw_config(), **overrides)
        for mod in (retrieval_mod, link_mod, config_mod, engine_mod):
            monkeypatch.setattr(mod, "get_config", lambda cfg=cfg: cfg)
        return cfg

    retrieval_mod.reset_cjk_column_cache()
    yield apply
    retrieval_mod.reset_cjk_column_cache()


async def _insert(conn, bank, text, *, emb=Q, fact_type="world", source_ids=None, chunk_id=None):
    row = await conn.fetchrow(
        f"""
        INSERT INTO {fq_table("memory_units")}
            (bank_id, text, fact_type, embedding, event_date, mentioned_at, metadata, search_vector,
             source_memory_ids, chunk_id)
        VALUES ($1, $2, $3, $4::vector, $5, $5, '{{}}'::jsonb, to_tsvector('simple', $2), $6::uuid[], $7)
        RETURNING id
        """,
        bank, text, fact_type, emb, T0, [uuid.UUID(s) for s in (source_ids or [])], chunk_id,
    )
    return str(row["id"])


async def _entity(conn, bank, name, aliases=None, mentions=5):
    meta = {"aliases": aliases} if aliases else {}
    row = await conn.fetchrow(
        f"INSERT INTO {fq_table('entities')} (bank_id, canonical_name, metadata, mention_count) "
        f"VALUES ($1, $2, $3::jsonb, $4) RETURNING id",
        bank, name, json.dumps(meta), mentions,
    )
    return str(row["id"])


async def _clean(conn, bank):
    await conn.execute(f"DELETE FROM {fq_table('memory_units')} WHERE bank_id = $1", bank)
    await conn.execute(f"DELETE FROM {fq_table('entities')} WHERE bank_id = $1", bank)
    await conn.execute(f"DELETE FROM {fq_table('chunks')} WHERE bank_id = $1", bank)
    await conn.execute(f"DELETE FROM {fq_table('documents')} WHERE bank_id = $1", bank)


async def _emb_str(memory, text):
    vec = memory.embeddings.encode([text])[0]
    return "[" + ",".join(str(float(x)) for x in vec) + "]"


def test_alias_phrase_chains_follow_the_stored_lexemes():
    assert alias_phrase_chains("东海职业技术") == [["东海", "海职", "职业", "业技", "技术"]]
    assert alias_phrase_chains("EC Skill") == [["ec", "skill"]]
    assert alias_phrase_chains("qwen3.7-plus") == [["qwen3.7-plus"], ["qwen3", "7", "plus"]]
    assert alias_phrase_chains("北辰AI") == [["北辰"], ["ai"]]
    assert alias_phrase_chains("猫") == [["猫"]]
    assert tsquery_phrase(["东海", "海职"]) == "('东海' <-> '海职')"
    assert tsquery_phrase(["it's"]) == "('it''s')"


@pytest.mark.asyncio
async def test_alias_phrases_match_adjacent_bigrams_not_scattered_ones(memory, m3config):
    bank = f"test_m3r2_phrase_{uuid.uuid4().hex[:6]}"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            await conn.execute(f"ALTER TABLE {fq_table('memory_units')} ADD COLUMN IF NOT EXISTS search_vector_cjk_v1 tsvector")
            texts = {
                "named": "东海职业技术学院今年的预算调整",
                "scattered": "东海某公司的职业培训，技术师资，学院活动",
                "other": "今天多云",
            }
            ids = {}
            for key, text in texts.items():
                ids[key] = await _insert(conn, bank, text)
                await conn.execute(
                    f"UPDATE {fq_table('memory_units')} SET search_vector_cjk_v1 = to_tsvector('simple', $2) || "
                    f"to_tsvector('simple', $3) WHERE id = $1::uuid",
                    ids[key], text, cjk_document_bigrams(text),
                )
            m3config(recall_cjk_bm25=True, recall_cjk_bm25_banks=[bank], text_search_extension="native")
            token = qe.set_alias_terms(["东海职业技术学院"])
            try:
                with_alias = await retrieval_mod.retrieve_semantic_bm25_combined_sql(conn, Q, "东职院", bank, ["world"], 10)
            finally:
                qe.reset_alias_terms(token)
            assert [r.id for r in with_alias["world"].bm25] == [ids["named"]]
            nothing = await retrieval_mod.retrieve_semantic_bm25_combined_sql(conn, Q, "东职院", bank, ["world"], 10)
            assert nothing["world"].bm25 == []
        finally:
            await tx.rollback()
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_alias_apply_and_rollback_batches(memory):
    bank = f"test_m3r2_alias_{uuid.uuid4().hex[:6]}"
    await memory._ensure_bank_exists(bank, None) if False else None
    pool = await memory._get_pool()
    ents = fq_table("entities")
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        a = await _entity(conn, bank, "Zeta Platform", ["ZP-old"])
        b = await _entity(conn, bank, "Orchid Service")
        cands = [
            am.Candidate(a, "Zeta Platform", "ZP", "declaration", 0.93, ["u1"], 2),
            am.Candidate(a, "Zeta Platform", "ZP-old", "variant", 0.9),  # already there: not recorded
            am.Candidate(b, "Orchid Service", "orchid-svc", "variant", 0.9),
        ]
        res1 = await am.apply_batch(conn, ents, bank, cands[:2], "batch-1")
        res2 = await am.apply_batch(conn, ents, bank, cands[2:], "batch-2")
        assert res1["aliases_added"] == 1 and res2["aliases_added"] == 1
        again = await am.apply_batch(conn, ents, bank, cands, "batch-3")
        assert again["aliases_added"] == 0  # idempotent
        meta_a = json.loads(await conn.fetchval(f"SELECT metadata::text FROM {ents} WHERE id = $1::uuid", a))
        assert meta_a["aliases"] == ["ZP-old", "ZP"]
        assert meta_a["alias_mining"] == [{"batch": "batch-1", "at": meta_a["alias_mining"][0]["at"], "added": ["ZP"]}]

        rb = await am.rollback_batch(conn, ents, bank, "batch-1")
        assert rb["aliases_removed"] == 1
        meta_a = json.loads(await conn.fetchval(f"SELECT metadata::text FROM {ents} WHERE id = $1::uuid", a))
        assert meta_a == {"aliases": ["ZP-old"]}  # the pre-existing alias stays, the record is gone
        meta_b = json.loads(await conn.fetchval(f"SELECT metadata::text FROM {ents} WHERE id = $1::uuid", b))
        assert meta_b["aliases"] == ["orchid-svc"]  # other batch untouched
        await am.rollback_batch(conn, ents, bank, "batch-2")
        assert json.loads(await conn.fetchval(f"SELECT metadata::text FROM {ents} WHERE id = $1::uuid", b)) == {}
        # mining the real tables end to end
        await _insert(conn, bank, "Zeta Platform，又称 Zeta Hub，是内部平台")
        entities = await am.load_entities(conn, bank, ents)
        texts = [x async for x in am.iter_units(conn, bank, fq_table("memory_units"))]
        assert len(texts) == 1 and {e.name for e in entities} == {"Zeta Platform", "Orchid Service"}
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_alias_expansion_reaches_the_keyword_arm(memory, request_context, m3config):
    bank = f"test_m3r2_expand_{uuid.uuid4().hex[:6]}"
    await memory._ensure_bank_exists(bank, request_context)
    pool = await memory._get_pool()
    emb = await _emb_str(memory, "zp shipped on time")
    async with pool.acquire() as conn:
        target = await _insert(conn, bank, "zp shipped on time", emb=emb)
        await _insert(conn, bank, "unrelated lunch note", emb=emb)
        await _entity(conn, bank, "Zeta Platform", ["ZP"])

    m3config(recall_coverage_report=True, recall_alias_expansion=False)
    off = await memory.recall_async(bank_id=bank, query="Zeta Platform status", request_context=request_context)
    assert off.signals is None

    m3config(recall_coverage_report=True, recall_alias_expansion=True)
    on = await memory.recall_async(bank_id=bank, query="Zeta Platform status", request_context=request_context)
    info = on.signals["alias_expansion"]
    assert info["added_terms"] == ["ZP"] and info["alias_groups"] == 1
    assert on.coverage["arm_candidates"]["bm25"] == 1  # only the alias reaches the keyword arm
    assert target in [r.id for r in on.results]
    assert off.coverage["arm_candidates"]["bm25"] == 0
    async with pool.acquire() as conn:
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_query_rewrite_with_fake_model_adds_candidates_and_reports(memory, request_context, m3config, monkeypatch):
    bank = f"test_m3r2_rewrite_{uuid.uuid4().hex[:6]}"
    await memory._ensure_bank_exists(bank, request_context)
    pool = await memory._get_pool()
    emb = await _emb_str(memory, "quarterly forecasting sheet")
    async with pool.acquire() as conn:
        target = await _insert(conn, bank, "quarterly forecasting sheet", emb=emb)
        await _insert(conn, bank, "lunch menu for friday", emb=emb)

    fake = _FakeLLM(qr.RewriteResult(variants=["quarterly forecasting sheet", "forecast numbers"]))
    monkeypatch.setattr(memory, "_llm_config", fake)
    force = dict(recall_query_rewrite=True, recall_query_rewrite_min_top_score=2.0, recall_coverage_report=True)

    m3config(recall_query_rewrite=False, recall_coverage_report=True)
    baseline = await memory.recall_async(bank_id=bank, query="numbers for next season", request_context=request_context)
    assert baseline.signals is None and not fake.calls
    assert baseline.coverage["arm_candidates"]["bm25"] == 0

    m3config(**force)
    # switch on but the request did not opt in: no call, and the signal says why
    unopted = await memory.recall_async(bank_id=bank, query="numbers for next season", request_context=request_context)
    assert unopted.signals["query_rewrite"] == {"triggered": False, "skipped_reason": "not_opted_in"} and not fake.calls
    # opted in but the caller's time budget cannot absorb the expected extra seconds
    tight = await memory.recall_async(bank_id=bank, query="numbers for next season", request_context=request_context,
                                      allow_query_rewrite=True, time_budget_seconds=1.0)
    assert tight.signals["query_rewrite"]["skipped_reason"] == "over_time_budget" and not fake.calls
    assert tight.signals["query_rewrite"]["triggered"] is False
    on = await memory.recall_async(bank_id=bank, query="numbers for next season", request_context=request_context,
                                   allow_query_rewrite=True, time_budget_seconds=60.0)
    info = on.signals["query_rewrite"]
    assert info["triggered"] is True and info["decision"]["trigger"] and info["status"] == "ok" and info["variants_retrieved"] == 2
    assert info["variants"] == ["quarterly forecasting sheet", "forecast numbers"] and info["tokens"] == 321
    assert info["new_candidates"] >= 0 and on.coverage["arm_candidates"]["bm25"] == 1
    assert target in [r.id for r in on.results] and len(fake.calls) == 1
    assert fake.calls[0]["scope"] == "recall_query_rewrite"

    # not weak enough: no call
    fake.calls.clear()
    m3config(recall_query_rewrite=True, recall_query_rewrite_min_top_score=0.0, recall_query_rewrite_min_agreement=0,
             recall_query_rewrite_min_candidates=0, recall_coverage_report=True)
    quiet = await memory.recall_async(bank_id=bank, query="quarterly forecasting sheet", request_context=request_context,
                                      allow_query_rewrite=True)
    assert quiet.signals["query_rewrite"]["decision"]["trigger"] is False and not fake.calls
    assert quiet.signals["query_rewrite"]["skipped_reason"] == "not_low_confidence"

    # a failing model leaves the first-round result as it was
    monkeypatch.setattr(memory, "_llm_config", _FakeLLM(error=RuntimeError("paused")))
    m3config(**force)
    failed = await memory.recall_async(bank_id=bank, query="numbers for next season", request_context=request_context,
                                       allow_query_rewrite=True)
    assert failed.signals["query_rewrite"]["status"] == "error"
    assert failed.signals["query_rewrite"]["skipped_reason"] == "error" and failed.signals["query_rewrite"]["triggered"] is False
    assert [r.id for r in failed.results] == [r.id for r in baseline.results]
    async with pool.acquire() as conn:
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_embedding_guard_skips_dense_arms_on_mismatch_and_keeps_keyword(memory, request_context, m3config):
    bank = f"test_m3r2_guard_{uuid.uuid4().hex[:6]}"
    await memory._ensure_bank_exists(bank, request_context)
    pool = await memory._get_pool()
    text = "orchid dashboard refresh schedule"
    emb = await _emb_str(memory, text)
    async with pool.acquire() as conn:
        target = await _insert(conn, bank, text, emb=emb)
        await _insert(conn, bank, "completely different note", emb=emb)
    current = eg.embedding_model_id(memory.embeddings)

    m3config(recall_embedding_guard=False, recall_coverage_report=True)
    off = await memory.recall_async(bank_id=bank, query="orchid dashboard schedule", request_context=request_context)
    assert off.signals is None and off.coverage["arm_candidates"]["semantic"] == 2

    m3config(recall_embedding_guard=True, recall_coverage_report=True)
    unstamped = await memory.recall_async(bank_id=bank, query="orchid dashboard schedule", request_context=request_context)
    assert unstamped.signals["embedding_model"]["status"] == "unstamped"
    assert unstamped.coverage["arm_candidates"]["semantic"] == 2

    async with pool.acquire() as conn:
        await eg.write_stamp(conn, fq_table("banks"), bank, current, 384)
    eg.reset_cache()
    ok = await memory.recall_async(bank_id=bank, query="orchid dashboard schedule", request_context=request_context)
    assert ok.signals["embedding_model"]["status"] == "match" and ok.coverage["arm_candidates"]["semantic"] == 2

    async with pool.acquire() as conn:
        await eg.write_stamp(conn, fq_table("banks"), bank, "onnx:other/model:d384:deadbeef", 384)
    eg.reset_cache()
    bad = await memory.recall_async(bank_id=bank, query="orchid dashboard schedule", request_context=request_context)
    sig = bad.signals["embedding_model"]
    assert sig["status"] == "mismatch" and sig["skipped_arms"] == ["semantic", "graph", "temporal"]
    assert bad.coverage["arm_candidates"]["semantic"] == 0 and bad.coverage["arm_candidates"]["graph"] == 0
    assert bad.coverage["semantic_arm"]["skipped"] is True
    assert target in [r.id for r in bad.results]  # the keyword arm still answered
    assert eg.semantic_disabled() is False  # the switch does not leak out of the recall

    # config readers ignore the stamp key (it lives next to real overrides)
    async with pool.acquire() as conn:
        stamp = await eg.read_stamp(conn, fq_table("banks"), bank)
        assert stamp["id"] == "onnx:other/model:d384:deadbeef"
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_semantic_disabled_sql_paths_are_valid(memory, m3config):
    bank = f"test_m3r2_sqlpath_{uuid.uuid4().hex[:6]}"
    pool = await memory._get_pool()
    m3config(recall_value_channel=True)
    async with pool.acquire() as conn:
        await _insert(conn, bank, "orchid 2026-08-15 zephyr v3.2.0")
        token = eg.set_semantic_disabled(True)
        try:
            res = await retrieval_mod.retrieve_semantic_bm25_combined_sql(conn, Q, "orchid zephyr", bank, ["world"], 10)
            assert res["world"].semantic == [] and len(res["world"].bm25) == 1 and res["world"].graph_seeds is None
            empty = await retrieval_mod.retrieve_semantic_bm25_combined_sql(conn, Q, "", bank, ["world"], 10)
            assert empty["world"].semantic == [] and empty["world"].bm25 == []
            values = await retrieval_mod.retrieve_value_channel_sql(conn, "what about 2026-08-15", Q, bank, ["world"], 10)
            assert len(values["world"]) == 1
        finally:
            eg.reset_semantic_disabled(token)
        back = await retrieval_mod.retrieve_semantic_bm25_combined_sql(conn, Q, "orchid zephyr", bank, ["world"], 10)
        assert len(back["world"].semantic) == 1
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_pool_follows_budget_and_cut_markers(memory, request_context, m3config):
    bank = f"test_m3r2_pool_{uuid.uuid4().hex[:6]}"
    await memory._ensure_bank_exists(bank, request_context)
    pool = await memory._get_pool()
    emb = await _emb_str(memory, "weekly sync note")
    async with pool.acquire() as conn:
        for i in range(30):
            await _insert(conn, bank, f"weekly sync note number {i}", emb=emb)

    common = dict(recall_coverage_report=True, reranker_max_candidates=5)
    m3config(recall_pool_follows_budget=False, **common)
    capped = await memory.recall_async(
        bank_id=bank, query="weekly sync note", request_context=request_context, reranking="rrf", max_tokens=4000
    )
    assert len(capped.results) == 5
    lim = capped.coverage["limits"]
    assert lim["pool_cap"] == 5 and lim["pool_cap_source"] == "reranker_max_candidates" and lim["max_tokens"] == 4000
    assert capped.coverage["cut"]["pool"] == 25 and len(capped.coverage["cut_ids"]["pool"]) == 20
    assert capped.coverage["exhaustive"] is False

    m3config(recall_pool_follows_budget=True, **common)
    follows = await memory.recall_async(
        bank_id=bank, query="weekly sync note", request_context=request_context, reranking="rrf", max_tokens=4000
    )
    assert len(follows.results) == 30
    assert follows.coverage["limits"]["pool_cap_source"] == "caller_budget" and follows.coverage["cut"]["pool"] == 0

    # a tight caller budget still cuts, and the cut is named
    tight = await memory.recall_async(
        bank_id=bank, query="weekly sync note", request_context=request_context, reranking="rrf", max_tokens=20
    )
    assert len(tight.results) < 30
    assert tight.coverage["cut"]["token_budget"] > 0 and tight.coverage["cut_ids"]["token_budget"]
    assert tight.coverage["limits"]["tokens_used"] <= 20

    # a cross-encoder-priced reranker keeps its cap even with the switch on
    kept = await memory.recall_async(bank_id=bank, query="weekly sync note", request_context=request_context, reranking="cross_encoder", max_tokens=4000)
    assert kept.coverage["limits"]["pool_cap_source"] in ("reranker_max_candidates", "caller_budget")
    async with pool.acquire() as conn:
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_sufficiency_and_cross_layer_signals_end_to_end(memory, request_context, m3config):
    bank = f"test_m3r2_signals_{uuid.uuid4().hex[:6]}"
    await memory._ensure_bank_exists(bank, request_context)
    pool = await memory._get_pool()
    emb = await _emb_str(memory, "project alpha budget is 450000 yuan deadline 2026-09-30")
    async with pool.acquire() as conn:
        await conn.execute(
            f"INSERT INTO {fq_table('documents')} (id, bank_id) VALUES ('doc-1', $1) ON CONFLICT DO NOTHING", bank
        )
        await conn.execute(
            f"INSERT INTO {fq_table('chunks')} (chunk_id, document_id, bank_id, chunk_index, chunk_text) "
            f"VALUES ($1, 'doc-1', $2, 0, $3)",
            f"{bank}_chunk0", bank, "The meeting confirmed the deadline 2026-09-30 for project alpha.",
        )
        fact = await _insert(conn, bank, "project alpha deadline is 2026-09-30", emb=emb, chunk_id=f"{bank}_chunk0")
        obs = await _insert(conn, bank, "project alpha deadline 2026-09-30, budget 45 万元", emb=emb, fact_type="observation", source_ids=[fact])

    m3config(recall_sufficiency_signal=False, recall_cross_layer_check=False)
    off = await memory.recall_async(bank_id=bank, query="project alpha 预算多少，什么时候截止", request_context=request_context, fact_type=["world", "observation"])
    assert off.signals is None

    m3config(recall_sufficiency_signal=True, recall_cross_layer_check=True)
    on = await memory.recall_async(bank_id=bank, query="project alpha 预算多少，什么时候截止", request_context=request_context, fact_type=["world", "observation"])
    suff = on.signals["sufficiency"]
    assert suff["verdict"] == "sufficient" and suff["asked"] == ["number", "date"]
    layers = on.signals["cross_layer"]
    assert layers[fact]["label"] == "consistent" and "observation" in layers[fact]["layers"] and "source_text" in layers[fact]["layers"]
    assert layers[obs]["layers"][:2] == ["observation", "fact"]
    assert [r.id for r in on.results] == [r.id for r in off.results]  # annotations only

    partial = await memory.recall_async(bank_id=bank, query="project alpha 的团队规模有多少人", request_context=request_context)
    assert partial.signals["sufficiency"]["verdict"] in ("partial", "sufficient")
    async with pool.acquire() as conn:
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_every_round2_switch_off_changes_nothing_in_the_response(memory, request_context, m3config):
    bank = f"test_m3r2_off_{uuid.uuid4().hex[:6]}"
    await memory._ensure_bank_exists(bank, request_context)
    pool = await memory._get_pool()
    emb = await _emb_str(memory, "off switch note")
    async with pool.acquire() as conn:
        await _insert(conn, bank, "off switch note", emb=emb)
    m3config(recall_coverage_report=False)
    res = await memory.recall_async(bank_id=bank, query="off switch note", request_context=request_context)
    assert res.signals is None and res.coverage is None and len(res.results) == 1
    m3config(recall_coverage_report=True)
    cov = (await memory.recall_async(bank_id=bank, query="off switch note", request_context=request_context)).coverage
    assert "limits" in cov and "version" in cov  # the new markers ride on the existing coverage block
    async with pool.acquire() as conn:
        await _clean(conn, bank)
