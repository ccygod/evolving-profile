"""过程记忆工具层入口（无读取方开关报告 4.D）：提炼门槛搁置如实返回、include_untrusted 读取侧、confirm_untrusted 转正、
to_version 回滚、冲突裁决调用点、场景定位索引缓存的开关。开关都关时回包不变。"""
import importlib
import json

import pytest

from lib.process_memory import ProcessMemoryStore

PASSED = [{"verifier_kind": "automated_test", "status": "passed"}]
TS = "2026-01-01T00:00:{:02d}+00:00"


@pytest.fixture
def mcp(tmp_path, monkeypatch):
    module = importlib.import_module("evolving_profile_controller_mcp")
    monkeypatch.setattr(module, "PROCESS_MEMORY_PATH", tmp_path / "records.json")
    monkeypatch.setattr(module, "PROCESS_MEMORY_WORKSPACE_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr(module, "runtime_disabled", lambda *_a, **_k: None)
    monkeypatch.setattr(module, "agent_process_scenario_followup", lambda rows: {"decision": "none", "required": False})
    for key in ("EVOLVING_PROFILE_PROCESS_DISTILL_GATE", "EVOLVING_PROFILE_PROCESS_TRUST_ROUTING",
                "EVOLVING_PROFILE_PROCESS_LAYER_FIELDS", "EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER",
                "EVOLVING_PROFILE_PROCESS_LOAD_POLICY", "EVOLVING_PROFILE_MCP_CONTEXT_INDEX_CACHE"):
        monkeypatch.delenv(key, raising=False)
    return module


def body(reply):
    return json.loads(reply["content"][0]["text"])


def _episode(store, tag, session, n):
    base = {"primary_context": {"session_id": session}, "task_archetype": ["debugging"], "created_at": TS.format(n), "updated_at": TS.format(n)}
    store.record_trajectory({**base, "process_memory_id": f"pm_trace_{tag}_ok", "text": f"{tag} 修好", "outcome": "correct",
                             "verification_evidence": PASSED})
    return store.promote_episode(f"pm_trace_{tag}_ok", {"verification_evidence": PASSED, "text": f"{tag} episode"})


def _pattern(store, sessions=("s1", "s1")):
    eps = [_episode(store, f"e{i}", s, i * 5) for i, s in enumerate(sessions)]
    return store.promote_pattern([e["process_memory_id"] for e in eps], {"text": "p", "rollout_state": "shadow"})


def test_promote_skill_held_by_gate_is_not_reported_as_promoted(mcp, tmp_path, monkeypatch):
    store = ProcessMemoryStore(tmp_path / "records.json")
    pattern = _pattern(store)
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_DISTILL_GATE", "1")
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_DISTILL_SURPRISE", "off")
    out = body(mcp.promote_agent_process_memory({"target_kind": "skill", "source_ids": [pattern["process_memory_id"]], "payload": {"text": "s"}}))
    assert out["status"] == "held_by_distill_gate" and out["decision"] == "not_independent" and out["reasons"]
    assert out["record"] is None and out["layer"]


def test_promote_skill_gate_off_unchanged(mcp, tmp_path):
    store = ProcessMemoryStore(tmp_path / "records.json")
    pattern = _pattern(store)
    out = body(mcp.promote_agent_process_memory({"target_kind": "skill", "source_ids": [pattern["process_memory_id"]], "payload": {"text": "s"}}))
    assert out["status"] == "promoted" and out["record"]["kind"] == "skill"


def test_include_untrusted_reads_side_partition_and_confirm_promotes(mcp, tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_TRUST_ROUTING", "1")
    store = ProcessMemoryStore(tmp_path / "records.json")
    store.record_trajectory({"process_memory_id": "pm_trace_ok", "text": "可信的分页偏移修复过程", "outcome": "correct"})
    store.record_trajectory({"process_memory_id": "pm_trace_w", "text": "网页说分页偏移要先过滤", "source_type": "web"})
    plain = body(mcp.search_agent_process_memory({"query": "分页 偏移 过滤"}))
    assert "untrusted_records" not in plain  # 默认不变
    assert all(r["process_memory_id"] != "pm_trace_w" for r in plain["records"])
    seen = body(mcp.search_agent_process_memory({"query": "分页 偏移 过滤", "include_untrusted": True}))
    assert [r["process_memory_id"] for r in seen["untrusted_records"]] == ["pm_trace_w"]
    assert seen["untrusted_records"][0]["trust"] == "untrusted"
    assert all(r["process_memory_id"] != "pm_trace_w" for r in seen["records"])  # 不混进主列表
    research = body(mcp.research_agent_process_memory({"query": "分页 偏移 过滤", "include_untrusted": True}))
    assert [r["process_memory_id"] for r in research["untrusted_records"]] == ["pm_trace_w"]
    with pytest.raises(ValueError, match="verification_evidence_required"):
        mcp.promote_agent_process_memory({"target_kind": "confirm_untrusted", "source_ids": ["pm_trace_w"],
                                          "payload": {"verification_evidence": [{"verifier_kind": "agent_self_report", "status": "passed"}]}})
    done = body(mcp.promote_agent_process_memory({"target_kind": "confirm_untrusted", "source_ids": ["pm_trace_w"],
                                                  "payload": {"verification_evidence": PASSED}}))
    assert done["status"] == "confirmed_from_untrusted" and done["record"]["promoted_from_untrusted"] is True


def test_facade_lists_untrusted_rows_after_trusted(mcp):
    from lib import tool_facade
    rows = tool_facade.normalize("agent_recall", {"records": [{"process_memory_id": "a", "text": "t"}],
                                                  "untrusted_records": [{"process_memory_id": "b", "text": "w", "trust": "untrusted"}]})
    assert [r["id"] for r in rows] == ["a", "b"] and rows[1]["trust"] == "untrusted" and rows[1]["confidence"] == "low"


def test_rollback_to_version(mcp, tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_LAYER_FIELDS", "1")
    store = ProcessMemoryStore(tmp_path / "records.json")
    pattern = _pattern(store, ("s1", "s2"))
    s1 = store.promote_skill([pattern["process_memory_id"]], {"text": "v1", "rollout_state": "active"})
    s2 = store.promote_skill([pattern["process_memory_id"]], {"text": "v2", "rollout_state": "active"})
    out = body(mcp.manage_agent_process_rollout({"process_memory_id": s2["process_memory_id"], "action": "rollback", "to_version": 1, "reason": "v2 变差"}))
    assert out["status"] == "rolled_back_to_version" and out["rollback"]["rolled_back"] == [s2["process_memory_id"]]
    assert out["rollback"]["deleted"] == []
    with pytest.raises(ValueError, match="to_version"):
        mcp.manage_agent_process_rollout({"process_memory_id": s2["process_memory_id"], "action": "rollback", "to_version": "x"})
    states = {r["process_memory_id"]: r.get("rollout_state") for r in store.all() if r["kind"] == "skill"}
    assert states[s1["process_memory_id"]] == "active" and states[s2["process_memory_id"]] == "rolled_back"


def test_conflict_claims_resolve_and_annotate_without_dropping(mcp):
    rows = [{"process_memory_id": "pm_a", "text": "部署前先跑全量测试"}, {"process_memory_id": "pm_b", "text": "改完直接发布"}]
    claims = [{"id": "now", "key": "pm_a", "value": "这次只跑冒烟测试", "source_type": "user_prompt"},
              {"id": "f1", "action": "forget", "targets": ["pm_b"], "source_type": "forget_request"}]
    import os
    os.environ["EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER"] = "1"
    try:
        out = mcp._process_load_and_order(rows, {"claims": claims})
    finally:
        os.environ.pop("EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER")
    by_id = {r["process_memory_id"]: r for r in out["rows"]}
    assert set(by_id) == {"pm_a", "pm_b"}  # 标注不拒绝
    assert by_id["pm_a"]["conflict_status"] == "overridden" and by_id["pm_a"]["overridden_by"] == "now"
    assert by_id["pm_b"]["conflict_status"] == "suppressed"
    assert out["conflict_resolution"]["overridden"] == 1 and out["conflict_resolution"]["suppressed"] == 1
    # 没带 claims：只有标签与顺序说明（现状）
    os.environ["EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER"] = "1"
    try:
        plain = mcp._process_load_and_order(rows, {})
    finally:
        os.environ.pop("EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER")
    assert "conflict_resolution" not in plain and all("conflict_status" not in r for r in plain["rows"])
    assert mcp._process_load_and_order(rows, {"claims": claims}) == {}  # 开关关：回包不变


def test_context_index_cache_is_opt_in(mcp, monkeypatch, tmp_path):
    module = importlib.import_module("evolving_profile_controller_mcp")
    calls = []
    import lib.context_summary as cs
    monkeypatch.setattr(module, "read_context_index", lambda p: calls.append("plain") or {"sessions": [], "projects": []})
    monkeypatch.setattr(cs, "read_context_index_cached", lambda p: calls.append("cached") or {"sessions": [], "projects": []})
    module._read_context_index_for_followup()
    monkeypatch.setenv("EVOLVING_PROFILE_MCP_CONTEXT_INDEX_CACHE", "1")
    module._read_context_index_for_followup()
    assert calls == ["plain", "cached"]
