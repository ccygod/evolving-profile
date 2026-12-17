"""H1 版本字段与回滚、H2 提炼门槛与配对证据、H8 非可信分区：接进写路径后的行为；开关关闭时行为不变。"""
import json

import pytest

from lib import process_distill_gate as gate
from lib import process_pairs as pp
from lib.process_memory import ProcessMemoryStore

TS = "2026-01-01T00:00:{:02d}+00:00"
PASSED = [{"verifier_kind": "automated_test", "status": "passed"}]


def _store(tmp_path):
    return ProcessMemoryStore(tmp_path / "records.json")


def _episode(store, tag, session, *, verified=True, failure=True, n=0):
    """一个会话里：失败回执 -> 通过回执（可选独立验证）-> 升成 episode。"""
    base = {"primary_context": {"session_id": session}, "task_archetype": ["debugging"], "created_at": TS.format(n), "updated_at": TS.format(n)}
    if failure:
        store.record_trajectory({**base, "process_memory_id": f"pm_trace_{tag}_f", "text": f"{tag} 失败", "outcome": "blocked", "tool_success": False,
                                 "failure_signature": [f"sig-{tag}"]})
    ok = {**base, "process_memory_id": f"pm_trace_{tag}_ok", "text": f"{tag} 修好", "outcome": "correct", "created_at": TS.format(n + 1),
          "verification_evidence": PASSED if verified else []}
    store.record_trajectory(ok)
    return store.promote_episode(f"pm_trace_{tag}_ok", {"verification_evidence": PASSED, "text": f"{tag} episode"}) if verified else None


def _patterns(store, sessions=("s1", "s2"), **kw):
    eps = [_episode(store, f"e{i}", s, n=i * 5, **kw) for i, s in enumerate(sessions)]
    return store.promote_pattern([e["process_memory_id"] for e in eps], {"text": "p", "rollout_state": "shadow"})


# ---------------- H2 配对证据 ----------------

def _t(i, **kw):
    base = {"kind": "trace", "process_memory_id": f"r{i}", "primary_context": {"session_id": "s"}, "task_archetype": ["debugging"],
            "created_at": TS.format(i), "toolchain": ["read_source"], "tool_success": None, "outcome": "ambiguous"}
    return {**base, **kw}


def test_strict_pair_needs_failure_then_task_verified_success_same_session():
    fail = _t(1, outcome="blocked", tool_success=False, failure_signature=["x"])
    ok = _t(2, task_verified=True, outcome="correct")
    other_session = _t(3, task_verified=True, primary_context={"session_id": "other"})
    pairs = pp.build_pairs([fail, ok, other_session])
    assert [(p["tier"], p["failure_id"], p["success_id"]) for p in pairs] == [("strict", "r1", "r2")]
    early = _t(0, task_verified=True, outcome="correct")
    assert pp.build_pairs([early, fail]) == []  # 成功在失败之前不算
    assert pp.build_pairs([_t(1, task_verified=True), _t(2, task_verified=True)]) == []


def test_tool_tier_same_tool_and_gap_limit_and_generic_tool_is_weak():
    fail = _t(1, tool_success=False, outcome="blocked", failure_signature=["e"])
    ok = _t(2, tool_success=True)
    assert [p["tier"] for p in pp.build_pairs([fail, ok])] == ["tool"]
    late = _t(3, tool_success=True, created_at="2026-01-02T05:00:00+00:00")
    assert pp.build_pairs([fail, late]) == []  # 隔了半天以上不算"修好"
    gf, gs = _t(1, toolchain=["exec_command"], tool_success=False), _t(2, toolchain=["exec_command"], tool_success=True)
    assert [p["tier"] for p in pp.build_pairs([gf, gs])] == ["tool_weak"]
    gf["command_fingerprint"] = gs["command_fingerprint"] = "abc"
    assert [p["tier"] for p in pp.build_pairs([gf, gs])] == ["tool"]
    assert pp.build_pairs([gf, gs], tiers=("strict",)) == []


def test_each_failure_and_success_used_once_and_no_session_no_pair():
    f1, f2 = _t(1, tool_success=False), _t(2, tool_success=False)
    s1, s2, s3 = _t(3, tool_success=True), _t(4, tool_success=True), _t(5, tool_success=True)
    pairs = pp.build_pairs([f1, f2, s1, s2, s3])
    assert len(pairs) == 2 and len({p["failure_id"] for p in pairs}) == 2 and len({p["success_id"] for p in pairs}) == 2
    assert pp.build_pairs([{**f1, "primary_context": {}}, {**s1, "primary_context": {}}]) == []


def test_gate_counts_blocked_and_tool_failure_as_failure():
    assert gate.has_failure_to_success([_t(1, outcome="blocked"), _t(2, outcome="correct", task_verified=True)])
    assert gate.has_failure_to_success([_t(1, tool_success=False), _t(2, outcome="correct", task_verified=True)])
    assert not gate.has_failure_to_success([_t(1), _t(2, outcome="correct", task_verified=True)])


# ---------------- H2 接进 promote_skill ----------------

def test_flag_off_promote_skill_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv("EVOLVING_PROFILE_PROCESS_DISTILL_GATE", raising=False)
    store = _store(tmp_path)
    pattern = _patterns(store, ("s1", "s1"), failure=False)
    skill = store.promote_skill([pattern["process_memory_id"]], {"text": "skill"})
    assert skill["kind"] == "skill" and "distill_gate" not in skill and "skill_version" not in skill


def test_gate_holds_single_session_and_no_contrast_but_never_loses_sources(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_DISTILL_GATE", "1")
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_DISTILL_SURPRISE", "off")
    store = _store(tmp_path)
    single = _patterns(store, ("s1", "s1"))
    held = store.promote_skill([single["process_memory_id"]], {"text": "skill"})
    assert held["held_by_distill_gate"] and held["decision"] == "not_independent"
    store2 = ProcessMemoryStore(tmp_path / "two.json")
    nocontrast = _patterns(store2, ("a", "b"), failure=False)
    held2 = store2.promote_skill([nocontrast["process_memory_id"]], {"text": "skill"})
    assert held2["decision"] == "no_contrast"
    assert not [r for r in store.all() + store2.all() if r["kind"] == "skill"]
    assert any(r["process_memory_id"] == single["process_memory_id"] for r in store.all())  # 来源还在
    log = (tmp_path / "records.distill-gate.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(log[0])["decision"] == "not_independent"


def test_gate_admits_when_instances_contrast_and_surprise_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_DISTILL_GATE", "1")
    store = _store(tmp_path)
    pattern = _patterns(store)
    assert store.promote_skill([pattern["process_memory_id"]], {"text": "skill"})["decision"] == "hold_for_surprise"  # 没有判定者：保守
    store.surprise_judge = lambda cand, inst: {"surprising": False, "reason": "常识"}
    assert store.promote_skill([pattern["process_memory_id"]], {"text": "skill"})["held_by_distill_gate"]
    store.surprise_judge = lambda cand, inst: {"surprising": True, "confidence": 0.9, "reason": "反直觉"}
    skill = store.promote_skill([pattern["process_memory_id"]], {"text": "skill"})
    assert skill["kind"] == "skill" and skill["distill_gate"]["decision"] == "admit" and skill["distill_gate"]["instance_count"] == 2


def test_pair_tiers_are_opt_in(monkeypatch):
    monkeypatch.delenv("EVOLVING_PROFILE_PROCESS_DISTILL_PAIR_TIERS", raising=False)
    assert pp.accepted_tiers() == ("strict",)
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_DISTILL_PAIR_TIERS", "strict, tool ,bogus")
    assert pp.accepted_tiers() == ("strict", "tool")
    found = pp.build_pairs([_t(1, tool_success=False), _t(2, tool_success=True)])
    assert pp.events_from_pairs(found, tiers=("strict",)) == []
    events = pp.events_from_pairs(found, tiers=("strict", "tool"))
    assert gate.has_failure_to_success(events) and len(events) == 2


# ---------------- H1 版本字段与回滚 ----------------

def test_versions_kept_and_rollback_by_version(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_LAYER_FIELDS", "1")
    store = _store(tmp_path)
    pattern = _patterns(store, ("s1", "s2"))
    pid = pattern["process_memory_id"]
    assert pattern["skill_version"] == 1 and pattern["layer"] == "curated"
    s1 = store.promote_skill([pid], {"text": "v1", "rollout_state": "active"})
    s2 = store.promote_skill([pid], {"text": "v2", "rollout_state": "active"})
    s3 = store.promote_skill([pid], {"text": "v3", "rollout_state": "active"})
    assert [s["skill_version"] for s in (s1, s2, s3)] == [1, 2, 3] and s2["supersedes"] == [s1["process_memory_id"]]
    assert s1["skill_lineage"] == s2["skill_lineage"] and s1["layer"] == "skill"
    out = store.rollback_to_version(s1["skill_lineage"], 1, reason="v2 变差")
    assert sorted(out["rolled_back"]) == sorted([s2["process_memory_id"], s3["process_memory_id"]]) and out["deleted"] == []
    states = {r["process_memory_id"]: r.get("rollout_state") for r in store.all() if r["kind"] == "skill"}
    assert states[s1["process_memory_id"]] == "active" and states[s2["process_memory_id"]] == "rolled_back"
    assert len(states) == 3  # 没有任何版本被删
    assert store.rollback_to_version(s1["skill_lineage"], 1)["rolled_back"] == []  # 幂等
    back = store.rollback_to_version(s1["skill_lineage"], 3)  # 也能再回滚到更新的版本
    assert back["restored"] == [s3["process_memory_id"]]


def test_flag_off_no_version_fields(tmp_path, monkeypatch):
    monkeypatch.delenv("EVOLVING_PROFILE_PROCESS_LAYER_FIELDS", raising=False)
    store = _store(tmp_path)
    pattern = _patterns(store)
    assert "skill_version" not in pattern and "skill_lineage" not in pattern


def test_versioning_works_with_journal_on(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_LAYER_FIELDS", "1")
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "1")
    store = _store(tmp_path)
    pattern = _patterns(store)
    s1 = store.promote_skill([pattern["process_memory_id"]], {"text": "v1", "rollout_state": "active"})
    s2 = store.promote_skill([pattern["process_memory_id"]], {"text": "v2", "rollout_state": "active"})
    store.rollback_to_version(s1["skill_lineage"], 1)
    assert [r.get("rollout_state") for r in store.all() if r["kind"] == "skill"] == ["active", "rolled_back"]


# ---------------- H8 非可信分区 ----------------

def test_flag_off_untrusted_text_stays_in_main_store(tmp_path, monkeypatch):
    monkeypatch.delenv("EVOLVING_PROFILE_PROCESS_TRUST_ROUTING", raising=False)
    store = _store(tmp_path)
    store.record_trajectory({"process_memory_id": "pm_trace_w", "text": "网页说这样修复", "source_type": "web"})
    assert [r["process_memory_id"] for r in store.all()] == ["pm_trace_w"] and not (tmp_path / "records.untrusted.json").exists()


def test_untrusted_routed_marked_hidden_then_confirmed_with_verification(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_TRUST_ROUTING", "1")
    store = _store(tmp_path)
    store.record_trajectory({"process_memory_id": "pm_trace_ok", "text": "可信的分页偏移修复过程"})
    web = store.record_trajectory({"process_memory_id": "pm_trace_w", "text": "网页说分页偏移要先过滤", "source_type": "web"})
    own = store.record_process_observation({"process_memory_id": "pm_obs_s", "text": "助手自述分页偏移已修好", "verifier_kind": "agent_self_report",
                                            "source_trace_ids": ["x"]})
    assert web["trust"] == "untrusted" and web["untrusted_reason"] == "source_type:web" and own["trust"] == "untrusted"
    assert [r["process_memory_id"] for r in store.all()] == ["pm_trace_ok"]
    assert store.search_page("分页 偏移 过滤", include_unverified=True)["total_count"] == 1
    assert store.search_untrusted("分页 偏移 过滤", include_unverified=True)["total_count"] >= 1
    with pytest.raises(ValueError, match="verification_evidence_required"):
        store.confirm_untrusted("pm_trace_w", [{"verifier_kind": "agent_self_report", "status": "passed"}])
    promoted = store.confirm_untrusted("pm_trace_w", PASSED)
    assert promoted["promoted_from_untrusted"] is True and promoted["task_verified"] is True
    assert {r["process_memory_id"] for r in store.all()} == {"pm_trace_ok", "pm_trace_w"}
    with pytest.raises(ValueError, match="already_promoted"):
        store.confirm_untrusted("pm_trace_w", PASSED)
    assert store.search_page("分页 偏移 过滤", include_unverified=True)["total_count"] == 2


def test_untrusted_routing_with_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_TRUST_ROUTING", "1")
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "1")
    store = _store(tmp_path)
    store.record_trajectory({"process_memory_id": "pm_trace_w", "text": "网页", "source_type": "web"})
    store.confirm_untrusted("pm_trace_w", PASSED)
    assert [r["process_memory_id"] for r in store.all()] == ["pm_trace_w"]
