"""B6 轮次检索状态回执与 load_turn_trace 的测试（全部用临时目录，不碰真实状态目录）。"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import turn_trace  # noqa: E402


def _payload(check_id="chk-1"):
    return {
        "hook_invocation_id": check_id,
        "session_id": "s-1",
        "turn_id": "t-1",
        "query_id": "q-1",
        "memory_action": "inject",
        "admission_policy": "v18",
        "candidate_items": [
            {"id": "m1", "type": "world", "score": 0.91, "source": "hook", "mentioned_at": "2026-12-01T00:00:00+00:00",
             "admission": {"decision": "qualified", "reason": "ok"}},
            {"id": "m2", "type": "experience", "score": 0.40, "mentioned_at": "2026-12-05T00:00:00+00:00",
             "admission": {"decision": "rejected", "reason_detail": "缺少独立主题锚点"}},
        ],
        "rejected_items": [{"id": "m2", "admission": {"reason_detail": "缺少独立主题锚点"}}],
        "deferred_items": [{"id": "m3", "score": 0.5}],
        "admission_decisions": [{"record_id": "m4", "record_type": "world", "action": "reject", "reason_detail": "泛词近邻"}],
        "injected_items": [{"id": "m1", "type": "world", "score": 0.91}],
        "injected_ids": ["m1"],
    }


def test_compact_candidates_merges_status_and_reasons():
    out = turn_trace.compact_candidates(_payload())
    rows = {r["id"]: r for r in out["items"]}
    assert out["total"] == 4 and out["injected_count"] == 1
    assert rows["m1"]["injected"] and rows["m1"]["score"] == 0.91
    assert rows["m2"]["status"] == "rejected" and "锚点" in rows["m2"]["filter_reason"]
    assert rows["m3"]["status"] == "deferred"
    assert rows["m4"]["status"] == "rejected" and rows["m4"]["type"] == "world"
    assert out["max_mentioned_at"].startswith("2026-12-05")
    assert out["items"][0]["id"] == "m1"  # 注入的排最前


def test_candidate_cap_and_record_size(tmp_path):
    payload = _payload()
    payload["candidate_items"] = [{"id": f"x{i}", "score": i / 1000, "source": "s" * 200,
                                   "admission": {"reason_detail": "r" * 500}} for i in range(1000)]
    state = turn_trace.retrieval_state(payload, config={"apiToken": "secret"})
    assert state["candidates"]["total"] == 1004
    assert state["candidates"]["truncated"] and len(state["candidates"]["items"]) == turn_trace.MAX_CANDIDATES
    assert turn_trace.append_trace({"kind": "injection", "check_id": "c", "retrieval_state": state}, root=tmp_path)
    line = next(tmp_path.glob("*.jsonl")).read_text(encoding="utf-8")
    assert len(line.encode()) < turn_trace.MAX_RECORD_BYTES


def test_retrieval_state_fields(monkeypatch, tmp_path):
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path))
    (tmp_path / "retention").mkdir()
    (tmp_path / "retention" / "worker-state.json").write_text(json.dumps({"completed_total": 42, "at": "x"}))
    (tmp_path / "memory-contract-v5.json").write_text("{}")
    monkeypatch.setenv("EVOLVING_PROFILE_MODEL_ID", "model-x")
    monkeypatch.setenv("EVOLVING_PROFILE_HOST_ID", "host-y")
    state = turn_trace.retrieval_state(_payload(), config={"autoRecall": True, "evolvingProfileApiToken": "t"})
    assert state["host_id"] == "host-y" and state["model_id"] == "model-x"
    assert state["check_id"] == "chk-1"
    assert state["bank_snapshot"]["retention_completed_total"] == 42
    assert state["policy"]["files"]["memory_contract"] and state["policy"]["config_sha"]
    assert state["code"]["recall_sha"] and state["code"]["stat_fingerprint"]
    # 密钥字段不影响配置哈希
    other = turn_trace.config_fingerprint({"autoRecall": True, "evolvingProfileApiToken": "different"})
    assert other == state["policy"]["config_sha"]


def test_append_trace_never_raises(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert turn_trace.append_trace({"kind": "injection"}, root=blocker / "sub") is False


def test_append_skipped_in_pytest_without_explicit_root(monkeypatch):
    monkeypatch.delenv("EVOLVING_PROFILE_TURN_TRACE_ROOT", raising=False)
    assert turn_trace.append_trace({"kind": "injection"}) is False


def test_load_turn_trace_joins_injection_and_tool_calls(monkeypatch, tmp_path):
    root = tmp_path / "traces"
    monkeypatch.setenv("EVOLVING_PROFILE_TURN_TRACE_ROOT", str(root))
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path))
    state = turn_trace.record_injection(_payload("chk-9"), config={})
    assert state and state["candidates"]["injected_count"] == 1
    turn_trace.record_tool_call({"tool": "recall", "check_id": "chk-9", "tool_call_id": "c1", "returned_count": 2},
                                {"memories": [{"id": "m1", "score": 0.8}, {"id": "m7"}], "candidate_count": 9})
    turn_trace.record_tool_call({"tool": "read_source", "check_id": "chk-9", "tool_call_id": "c2"}, {})
    turn_trace.record_tool_call({"tool": "recall", "check_id": "other", "tool_call_id": "c3"}, {})
    trace = turn_trace.load_turn_trace("chk-9", audit_root=tmp_path / "audit")
    assert trace["complete"] and trace["injection"]["kind"] == "injection"
    assert [c["tool_call_id"] for c in trace["tool_calls"]] == ["c1", "c2"]
    first = trace["tool_calls"][0]["retrieval_state"]["candidates"]
    assert first["discovered"] == 9 and first["items"][0] == {"id": "m1", "list": "memories", "returned": True, "score": 0.8}
    assert trace["sources"] == ["turn-traces"]


def test_load_turn_trace_legacy_fallback(tmp_path):
    audit = tmp_path / "audit"
    (audit / "memory-route-receipts").mkdir(parents=True)
    (audit / "hook-output-receipts" / "production").mkdir(parents=True)
    cid = "legacy-1"
    (audit / "memory-route-receipts" / (hashlib.sha256(cid.encode()).hexdigest() + ".json")).write_text(json.dumps(
        {"check_id": cid, "tool_events": [{"tool": "recall", "tool_call_id": "a", "at": "2"}], "delivery_state": "returned"}))
    (audit / "hook-output-receipts" / "production" / "r.json").write_text(json.dumps(
        {**_payload(cid), "session_id": "s"}))
    trace = turn_trace.load_turn_trace(cid, root=tmp_path / "none", audit_root=audit)
    assert trace["injection"]["legacy"] and trace["tool_calls"][0]["legacy"]
    assert set(trace["sources"]) == {"memory-route-receipts", "hook-output-receipts"}
    assert not trace["complete"]  # 旧回执没有策略/代码版本，不能算可完整还原


def test_record_injection_is_cheap(monkeypatch, tmp_path):
    monkeypatch.setenv("EVOLVING_PROFILE_TURN_TRACE_ROOT", str(tmp_path))
    payload = _payload()
    payload["candidate_items"] = [{"id": f"x{i}", "score": 0.1, "admission": {"reason": "r"}} for i in range(200)]
    turn_trace.record_injection(payload, config={})
    started = time.perf_counter()
    for _ in range(20):
        turn_trace.record_injection(payload, config={})
    assert (time.perf_counter() - started) / 20 < 0.05
