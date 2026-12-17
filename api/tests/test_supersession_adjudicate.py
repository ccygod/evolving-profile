"""EP 7.0 M2 E3 (second half): role screen and backlog adjudication with a fake model.

All memory texts are fictional. The DB tests run against the test pg0 instance.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from evolving_profile_api.engine.llm_interface import ProviderRateLimitResetError
from evolving_profile_api.engine.memories import supersession_backfill as bf
from evolving_profile_api.engine.memories.supersession_adjudicate import (
    AdjudicationCheckpoint,
    adjudicate_backlog,
    load_verdict_keys,
)
from evolving_profile_api.engine.memories.supersession_pass import ADJUDICATION_PROMPT, SupersessionVerdict
from evolving_profile_api.engine.memories.supersession_rules import (
    MemoryRow,
    candidate_pair,
    extract_claims,
    roles_incompatible,
)
from evolving_profile_api.engine.memories.supersession_store import rollback_batch
from evolving_profile_api.engine.multi_llm import DailyBudgetPausedError
from evolving_profile_api.engine.task_backend import fq_table

from .test_supersession_db import _clean, _entity, _insert, _load_tool, _snapshot

T0 = datetime(2026, 7, 1, tzinfo=UTC)


def _row(i, text, days=0):
    return MemoryRow(id=f"00000000-0000-0000-0000-{i:012d}", text=text, fact_type="world", known_at=T0 + timedelta(days=days), authority="user_stated")


# --------------------------------------------------------------------------- role screen (pure)


def test_claim_roles():
    rate = extract_claims("示例开发单价为1.2万元/人月")[0]
    assert rate.role == "rate"
    bound = extract_claims("示例模块费用不得超过20万元")[0]
    assert bound.role == "bound"
    total = extract_claims("示例项目预算合计45万元")[0]
    assert total.role == "total"
    plain = extract_claims("示例项目预算45万元")[0]
    assert plain.role == ""
    assert roles_incompatible(rate, plain) == "rate_vs_total"
    assert roles_incompatible(bound, total) == "bound_vs_value"
    assert roles_incompatible(total, plain) is None
    # total vs. line item is deliberately NOT screened (see _INCOMPATIBLE_ROLES)
    sub = extract_claims("示例项目预算中平台购置费28万元")[0]
    assert roles_incompatible(sub, total) is None


def test_candidate_pair_role_screen_and_generic_subject():
    drops: dict[str, int] = {}
    assert candidate_pair(_row(1, "示例开发单价为1.2万元/人月"), _row(2, "示例开发预算为5万元", 1), ["示例项目"], drops) is None
    assert drops == {"rate_vs_total": 1}
    assert candidate_pair(_row(1, "示例模块预算不得超过20万元"), _row(2, "示例项目预算为45万元", 1), ["示例项目"]) is None
    # same role on both sides: still a candidate
    assert candidate_pair(_row(1, "示例项目预算为45万元"), _row(2, "示例项目预算为50万元", 1), ["示例项目"]) is not None
    # a conversational role is not a subject
    assert candidate_pair(_row(1, "示例项目预算为45万元"), _row(2, "示例项目预算为50万元", 1), ["用户", "assistant"]) is None


def test_prompt_template_is_shared():
    """The backlog path has no prompt of its own: it imports the online template."""
    import evolving_profile_api.engine.memories.supersession_adjudicate as adj

    assert "ADJUDICATION_PROMPT" not in vars(adj)
    assert "supersede" in ADJUDICATION_PROMPT


# --------------------------------------------------------------------------- DB


class _ScriptedLLM:
    """Answers by the newer text: '冲突' -> conflict, '无关' -> coexist, otherwise supersede."""

    def __init__(self, fail_after: int | None = None, exc: Exception | None = None):
        self.calls = 0
        self.fail_after = fail_after
        self.exc = exc

    async def call(self, messages, response_format=None, **kwargs):
        assert kwargs.get("scope") == "supersession_adjudication"
        if self.fail_after is not None and self.calls >= self.fail_after:
            raise self.exc
        self.calls += 1
        text = messages[0]["content"].split("Newer memory B", 1)[1]
        if "冲突" in text:
            return SupersessionVerdict(verdict="conflict", reason="fake conflict")
        if "无关" in text:
            return SupersessionVerdict(verdict="coexist", reason="fake coexist")
        return SupersessionVerdict(verdict="supersede", reason="fake supersede")


async def _three_pairs(conn, bank):
    a1 = await _insert(conn, bank, "示例甲项目预算为45万元", when=T0)
    a2 = await _insert(conn, bank, "示例甲项目预算为50万元", when=T0 + timedelta(days=2))
    await _entity(conn, bank, "示例甲项目", [a1, a2])
    b1 = await _insert(conn, bank, "示例乙产品版本 v1.2.0", when=T0)
    b2 = await _insert(conn, bank, "示例乙产品版本 v1.3.0 冲突", when=T0 + timedelta(days=1))
    await _entity(conn, bank, "示例乙产品", [b1, b2])
    c1 = await _insert(conn, bank, "示例丙行程出发日期为7月29日", when=T0)
    c2 = await _insert(conn, bank, "示例丙行程出发日期为8月3日 无关", when=T0 + timedelta(days=1))
    await _entity(conn, bank, "示例丙行程", [c1, c2])
    return (a1, a2), (b1, b2), (c1, c2)


@pytest.mark.asyncio
async def test_backlog_adjudication_writes_skips_and_rolls_back(memory, tmp_path):
    bank = "test_m2_adjudicate"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        (a1, a2), (b1, b2), (c1, c2) = await _three_pairs(conn, bank)
        before = await _snapshot(conn, bank)
        pairs = await bf.load_value_candidates(conn, fq_table, bank)
    assert len(pairs) == 3

    llm = _ScriptedLLM()
    verdicts = tmp_path / "verdicts.jsonl"
    cp_path = tmp_path / "cp.json"
    journal: list[dict] = []
    rep = await adjudicate_backlog(
        pool, fq_table, bank_id=bank, pairs=pairs, llm_config=llm, max_calls=40, batch_size=2,
        checkpoint=AdjudicationCheckpoint(), checkpoint_path=cp_path, journal=journal.append, verdicts_out=verdicts,
    )
    assert llm.calls == 3 and rep.model_calls == 3
    assert (rep.superseded, rep.conflicts, rep.coexist) == (1, 1, 1)
    assert len(rep.batches) == 2  # batch_size 2 -> two transactions, two batch ids
    lines = [json.loads(x) for x in verdicts.read_text().splitlines()]
    assert {(l["old"], l["new"], l["action"]) for l in lines} == {(a1, a2, "supersede"), (b1, b2, "conflict"), (c1, c2, "none")}
    assert all(l["decided_by"].startswith("model:supersession_adjudication") for l in lines)
    async with pool.acquire() as conn:
        rows = {r[0]: r for r in await _snapshot(conn, bank)}
    assert str(rows[a1][1]) == a2
    assert rows[b1][4]["ep_conflict_with"] == b2
    assert rows[c1][4]["ep_coexist_log"].startswith(c2 + "@")

    # re-run with fresh files: the DB marks alone make it skip everything (no model call)
    llm2 = _ScriptedLLM()
    async with pool.acquire() as conn:
        pairs2 = await bf.load_value_candidates(conn, fq_table, bank)
    rep2 = await adjudicate_backlog(
        pool, fq_table, bank_id=bank, pairs=pairs2, llm_config=llm2, max_calls=40,
        checkpoint=AdjudicationCheckpoint(), verdicts_out=tmp_path / "other.jsonl",
    )
    assert llm2.calls == 0 and rep2.model_calls == 0
    # the verdicts log is replayable input for --apply decisions and a skip list
    assert load_verdict_keys(verdicts) == {f"{a1}>{a2}", f"{b1}>{b2}", f"{c1}>{c2}"}

    # --rollback of every adjudicate batch restores the rows exactly
    async with pool.acquire() as conn:
        for batch_id in rep.batches:
            async with conn.transaction():
                await rollback_batch(conn, fq_table, bank_id=bank, batch_id=batch_id)
        assert await _snapshot(conn, bank) == before
        await _clean(conn, bank)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["gate", "wrapper"])
async def test_backlog_adjudication_pauses_on_budget_and_resumes(memory, tmp_path, how):
    bank = f"test_m2_adjudicate_pause_{how}"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        await _three_pairs(conn, bank)
        pairs = await bf.load_value_candidates(conn, fq_table, bank)
        before = await _snapshot(conn, bank)

    cp_path = tmp_path / "cp.json"
    verdicts = tmp_path / "v.jsonl"
    state = {"n": 0}

    async def gate():
        state["n"] += 1
        return "daily_token_budget_hard_cap:1" if state["n"] > 1 else None

    if how == "gate":
        llm, budget_gate = _ScriptedLLM(), gate
    else:
        llm = _ScriptedLLM(fail_after=1, exc=DailyBudgetPausedError(datetime.now(UTC) + timedelta(hours=1), "daily_token_budget_hard_cap"))
        budget_gate = None
    rep = await adjudicate_backlog(
        pool, fq_table, bank_id=bank, pairs=pairs, llm_config=llm, max_calls=40, batch_size=10,
        checkpoint=AdjudicationCheckpoint(), checkpoint_path=cp_path, verdicts_out=verdicts, budget_gate=budget_gate,
    )
    assert rep.stopped == "budget" and rep.model_calls == 1
    saved = AdjudicationCheckpoint.load(cp_path)
    assert saved.paused and saved.paused["kind"] == "budget"
    assert len(saved.done) == 1  # the one adjudicated pair was written before exiting
    async with pool.acquire() as conn:
        after = {r[0]: r for r in await _snapshot(conn, bank)}
    changed = [rid for rid, *_rest in before if after[rid] != next(b for b in before if b[0] == rid)]
    assert len(changed) == 2  # exactly the two rows of the adjudicated pair; the rest carry no mark

    # resume after the reset: only the remaining pairs are asked
    llm2 = _ScriptedLLM()
    rep2 = await adjudicate_backlog(
        pool, fq_table, bank_id=bank, pairs=pairs, llm_config=llm2, max_calls=40,
        checkpoint=AdjudicationCheckpoint.load(cp_path), checkpoint_path=cp_path, verdicts_out=verdicts,
    )
    assert llm2.calls == 2 and rep2.stopped == "" and AdjudicationCheckpoint.load(cp_path).paused is None
    async with pool.acquire() as conn:
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_backlog_adjudication_max_calls_and_provider_errors(memory, tmp_path):
    bank = "test_m2_adjudicate_cap"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        await _three_pairs(conn, bank)
        pairs = await bf.load_value_candidates(conn, fq_table, bank)
    rep = await adjudicate_backlog(
        pool, fq_table, bank_id=bank, pairs=pairs, llm_config=_ScriptedLLM(), max_calls=1, checkpoint=AdjudicationCheckpoint()
    )
    assert rep.model_calls == 1 and rep.stopped == "max_calls"

    class _Broken:
        async def call(self, *a, **k):
            raise RuntimeError("provider 500")

    rep2 = await adjudicate_backlog(
        pool, fq_table, bank_id=bank, pairs=pairs, llm_config=_Broken(), max_calls=40, checkpoint=AdjudicationCheckpoint()
    )
    assert rep2.errors == 2 and rep2.superseded == rep2.conflicts == rep2.coexist == 0
    assert not isinstance(RuntimeError(), ProviderRateLimitResetError)
    async with pool.acquire() as conn:
        await _clean(conn, bank)


@pytest.mark.asyncio
async def test_value_candidates_walk_back_past_incompatible_role(memory):
    """total(45) -> rate -> total(50): the rate must not hide the total -> total pair."""
    bank = "test_m2_walkback"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        t1 = await _insert(conn, bank, "示例丁项目预算为45万元", when=T0)
        r = await _insert(conn, bank, "示例丁项目开发单价为1.2万元/人月", when=T0 + timedelta(days=1))
        t2 = await _insert(conn, bank, "示例丁项目预算为50万元", when=T0 + timedelta(days=2))
        await _entity(conn, bank, "示例丁项目", [t1, r, t2])
        u = await _entity(conn, bank, "用户", [t1, t2])
        drops: dict[str, int] = {}
        pairs = await bf.load_value_candidates(conn, fq_table, bank, drops=drops)
        legacy = await bf.load_value_candidates(conn, fq_table, bank, role_screen=False)
        await _clean(conn, bank)
    assert [(p.old_id, p.new_id) for p in pairs] == [(t1, t2)]
    assert drops.get("rate_vs_total") == 2 and drops.get("generic_subject_entities") == 1  # r vs t1, t2 vs r
    assert {(p.old_id, p.new_id) for p in legacy} >= {(t1, r), (r, t2)}
    assert u


@pytest.mark.asyncio
async def test_tool_adjudicate_dry_run_is_read_only(memory, pg0_db_url, tmp_path):
    bank = "test_m2_adjudicate_tool"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        await _three_pairs(conn, bank)
        before = await _snapshot(conn, bank)
    tool = _load_tool()
    args = tool.parse_args(
        ["--dsn", pg0_db_url, "--bank-id", bank, "--apply", "adjudicate", "--dry-run", "--max-calls", "2",
         "--attribute", "price,version", "--checkpoint", str(tmp_path / "cp.json"), "--verdicts-out", str(tmp_path / "v.jsonl")]
    )
    report = await tool.run(args)
    assert report["mode"] == "adjudicate-dry-run"
    assert report["pending"] == 2 and report["this_run_calls"] == 2  # date excluded by --attribute
    assert report["est_tokens_this_run"] > 0
    assert not (tmp_path / "cp.json").exists() and not (tmp_path / "v.jsonl").exists()
    async with pool.acquire() as conn:
        assert await _snapshot(conn, bank) == before
        await _clean(conn, bank)
