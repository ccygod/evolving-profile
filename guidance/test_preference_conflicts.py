"""F4 冲突配对：预筛、模型裁决（假对象）、并存/取代/待定落地与回退、开关关闭时行为不变。虚构数据，不联网不调模型。"""
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import preference_conflicts as pc  # noqa: E402
import preference_governance as g  # noqa: E402
from llm_budget_guard import BudgetPaused  # noqa: E402
from repository import GuidanceRepository  # noqa: E402


def unit(uid, text, cond="", category="delivery", **extra):
    return {"id": uid, "revision": "v-" + uid, "text": text, "applies_when": [cond] if cond else [], "exceptions": [],
            "scope": {}, "primary_category": category, "nature": "explicit_requirement", "scope_level": "global",
            "preference_audit": {"state": "approved"}, "evidence_refs": [], **extra}


A = unit("a", "汇报材料不要写太长，必须保持简洁", "撰写汇报材料")
B = unit("b", "汇报材料需要写得详细完整，越详细越好", "撰写汇报材料")
C = unit("c", "汇报材料必须保持简洁", "撰写汇报材料", category="communication")  # 维度不同
D = unit("d", "写代码时先确认方案", "编程")                                          # 无共词


def test_prefilter_requires_dimension_scope_terms_and_opposite_direction():
    va, vb, vc, vd = (pc.view(x) for x in (A, B, C, D))
    hit = pc.prefilter(va, vb)
    assert hit and any(h.startswith("antonym") for h in hit["opposition"])
    assert pc.prefilter(va, vc) is None            # 维度不同
    assert pc.prefilter(va, vd) is None            # 没有共同词面
    assert pc.prefilter(va, va) is None            # 自己不和自己配
    same_direction = unit("e", "汇报材料必须保持简洁明了", "撰写汇报材料")
    assert pc.prefilter(va, pc.view(same_direction)) is None


def test_scope_disjoint_is_not_a_conflict_candidate():
    x = unit("x", "汇报材料不要写太长，必须保持简洁", "撰写汇报材料", governance={"scope": {"media": ["pptx"], "domains": [], "project_ids": []}})
    y = unit("y", "汇报材料需要写得详细完整，越详细越好", "撰写汇报材料", governance={"scope": {"media": ["docx"], "domains": [], "project_ids": []}})
    assert pc.prefilter(pc.view(x), pc.view(y)) is None


def test_negation_against_affirmation_on_the_same_object():
    n = unit("n", "提交前不要省略测试输出的原文粘贴", "提交代码")
    m = unit("m", "提交前必须附上测试输出的原文粘贴", "提交代码")
    hit = pc.prefilter(pc.view(n), pc.view(m))
    assert hit and hit["opposition"][0].startswith("negation_vs_affirm")


def _fake(decisions):
    """假的模型入口：按 pair id 返回给定裁决，同时记录提示词。"""
    seen = []

    def call(request, timeout, *, caller, priority):
        assert caller == "preference_conflicts" and priority == "background"
        prompt = json.loads(request.data)["messages"][0]["content"]
        seen.append(prompt)
        ids = [i["id"] for i in json.loads(prompt.split("输入：\n", 1)[1])]
        body = {"choices": [{"message": {"content": json.dumps({"results": [{"id": i, **decisions.get(i, {"decision": "pending"})} for i in ids]})}}]}
        return io.BytesIO(json.dumps(body).encode())
    return call, seen


CFG = {"HINDSIGHT_API_LLM_MODEL": "m", "HINDSIGHT_API_LLM_BASE_URL": "http://x", "HINDSIGHT_API_LLM_API_KEY": "k"}


def test_no_prefilter_hit_means_no_model_call():
    call, seen = _fake({})
    result = pc.check_new_candidate(D, [A, B], CFG, call=call)
    assert result == {"pairs": 0, "plans": []} and not seen


def test_model_is_only_asked_about_prefiltered_pairs_and_unknown_answers_stay_pending():
    call, seen = _fake({"a|b": {"decision": "weird"}})
    result = pc.check_new_candidate({**A}, [B, D], CFG, call=call)
    assert result["pairs"] == 1 and len(seen) == 1
    assert [p["action"] for p in result["plans"]] == ["pending"]


def test_coexist_without_both_conditions_is_not_trusted():
    row = pc.normalize_decision({"decision": "coexist", "new_condition": "给领导汇报时", "old_condition": ""})
    assert row["decision"] == "pending"
    ok = pc.normalize_decision({"decision": "coexist", "new_condition": "给领导汇报时", "old_condition": "写周报时"})
    assert ok["decision"] == "coexist"


def test_supersede_is_downgraded_to_pending_unless_auto_supersede_is_on():
    call, _ = _fake({"a|b": {"decision": "supersede", "reason": "用户后来改了主意"}})
    off = pc.check_new_candidate(A, [B], CFG, call=call, auto_supersede=False)["plans"][0]
    assert off["action"] == "pending" and off["downgraded_from"] == "supersede"
    on = pc.check_new_candidate(A, [B], CFG, call=call, auto_supersede=True)["plans"][0]
    assert on["action"] == "supersede"


def test_budget_pause_propagates_so_the_publisher_can_defer():
    def paused(request, timeout, *, caller, priority):
        raise BudgetPaused("hard_cap")
    with pytest.raises(BudgetPaused):
        pc.check_new_candidate(A, [B], CFG, call=paused)


def _repo(tmp_path, rows):
    repo = GuidanceRepository(tmp_path / "g.sqlite3", "bank-test")
    for row in rows:
        repo.store_active_unit_for_migration({k: v for k, v in row.items() if k != "preference_audit"})
        repo.set_unit_audit(row["id"], row["revision"], {"state": "approved", "reason": "fixture"})
    return repo


def _plan(action, **extra):
    return {"pair_id": "a|b", "old_id": "b", "action": action, "decision": action, "new_condition": "给领导汇报时",
            "old_condition": "写周报时", "reason": "r", "at": "2026-12-17T00:00:00+00:00", **extra}


def test_coexist_adds_a_distinguishing_condition_to_both_and_rolls_back(tmp_path):
    repo = _repo(tmp_path, [B])
    plan = _plan("coexist")
    new = pc.apply_to_new_proposal({"target_id": "a", "applies_when": ["撰写汇报材料"]}, [plan])
    assert new["applies_when"] == ["撰写汇报材料", "给领导汇报时"] and new["governance"]["conflicts_with"][0]["status"] == "coexist"
    log = tmp_path / "log" / "decisions.jsonl"
    receipts = pc.apply_to_old_units(repo, [plan], new_id="a", log_path=log)
    old = {u["id"]: u for u in repo.active_units()}["b"]
    assert "写周报时" in old["applies_when"] and old["governance"]["conflicts_with"][0]["id"] == "a"
    assert old["preference_audit"]["state"] == "approved" and len(repo.unit_history("b")) == 2   # 旧修订保留
    assert json.loads(log.read_text().splitlines()[0])["pair_id"] == "a|b"
    pc.rollback_receipt(repo, receipts[0])
    restored = {u["id"]: u for u in repo.active_units()}["b"]
    assert restored["revision"] == B["revision"] and "写周报时" not in restored["applies_when"]


def test_pending_marks_both_and_goes_to_the_review_queue(tmp_path):
    repo = _repo(tmp_path, [B])
    plan = _plan("pending")
    new = pc.apply_to_new_proposal({"target_id": "a", "applies_when": []}, [plan])
    assert new["governance"]["conflicts_with"][0]["status"] == "pending" and new["applies_when"] == []
    pc.apply_to_old_units(repo, [plan], new_id="a")
    old = {u["id"]: u for u in repo.active_units()}["b"]
    assert old["governance"]["conflicts_with"][0]["status"] == "pending" and old["applies_when"] == ["撰写汇报材料"]
    entries = pc.queue_entries([plan], "a")
    assert entries["conflict:a:b"]["status"] == pc.CONFLICT_QUEUE_STATUS and entries["conflict:a:b"]["retryable"]


def test_supersede_keeps_the_old_unit_and_can_be_rolled_back(tmp_path):
    repo = _repo(tmp_path, [B])
    plan = _plan("supersede")
    receipts = pc.apply_to_old_units(repo, [plan], new_id="a")
    assert {x["unit_id"]: x["state"] for x in repo.unit_audits()}["b"] == "superseded"
    assert len(repo.unit_history("b")) == 1                                 # 没删
    pc.rollback_receipt(repo, receipts[0])
    assert {x["unit_id"]: x["state"] for x in repo.unit_audits()}["b"] == "approved"


def test_switch_defaults_and_config_are_present(monkeypatch):
    monkeypatch.delenv("EP_PREF_CONFLICT_PAIRING", raising=False)
    assert g.switch("conflict_pairing") is False
    assert g.load_config()["conflicts"]["min_shared_terms"] >= 1


def test_replay_counts_stages_without_calling_a_model():
    out = pc.replay([A, B, C, D])
    assert out["pairs"] == 1 and out["stages"]["all"] == 6 and out["model_estimate"]["pairs"] == 1
