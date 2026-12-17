"""分项打分评审（M3 F11 前提）：证据硬条件、分项通过线、网关失败记“未评审”、可复审队列。全部假对象，不联网不调模型。"""
import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import preference_review as r  # noqa: E402
import publish_observation_guidance as p  # noqa: E402


def _memory(role="user", kind="user_statement", state="valid", quote="以后表格都用三线表", host="codex", project="/p/a"):
    return {"state": state, "document_id": "doc-1", "chunk_id": "chunk-1", "mentioned_at": "2026-01-02T03:04:05Z",
            "metadata": {"source_role": role, "statement_kind": kind, "source_quote": quote, "evidence_group_id": "g-" + quote[:3],
                         "origin_agent": host, "project": project, "independent_user_evidence": "true"}}


def test_locator_reports_why_a_source_cannot_be_located():
    assert r.source_locator("m", None)["problem"] == "memory_not_found"
    assert r.source_locator("m", _memory(state="invalidated"))["locatable"] is False
    assert r.source_locator("m", {**_memory(), "document_id": None})["problem"] == "no_document_id"
    assert r.source_locator("m", _memory(), chunk_text="完全无关的原文")["problem"] == "quote_not_in_source"
    ok = r.source_locator("m", _memory(), chunk_text="用户：以后表格都用三线表。")
    assert ok["locatable"] and ok["role"] == "user" and ok["host"] == "codex" and ok["day"] == "2026-01-02"


def test_assistant_self_statement_is_not_a_user_source():
    row = r.source_locator("m", _memory(role="assistant", kind="assistant_claim"))
    assert row["locatable"] and row["role"] == "assistant"
    check = r.precheck({"evidence_ids": ["m"]}, [row])
    assert not check["hard_fail"] and check["user_located"] == 0 and check["assistant_only"]


def test_evidence_is_a_hard_condition():
    none = r.precheck({"evidence_ids": []}, [])
    assert none["hard_fail"] and none["missing"]
    unreadable = r.precheck({"evidence_ids": ["a", "b"]}, [r.source_locator("a", None), r.source_locator("b", None)])
    assert unreadable["hard_fail"]
    result = r.verdict({"user_authored": 1, "generalizable": 1, "clear_with_conditions": 1}, unreadable)
    assert result["status"] == r.NOT_PASSED and result["hard_condition"] == "evidence_locatable" and not result["model_reviewed"]


def _check(user=2):
    rows = [r.source_locator(f"m{i}", _memory(quote=f"第{i}条原话以后都这样")) for i in range(user)]
    return r.precheck({"evidence_ids": [row["memory_id"] for row in rows] or ["x"]}, rows or [r.source_locator("x", _memory(role="assistant"))])


def test_scored_items_pass_on_the_line_instead_of_all_or_nothing():
    good = r.verdict({"evidence_ok": True, "user_authored": 0.9, "generalizable": 0.6, "clear_with_conditions": 0.6}, _check())
    assert good["status"] == r.PASSED and good["score"] >= 0.7  # 0.36+0.21+0.15=0.72：分项不满分也能过
    weak = r.verdict({"evidence_ok": True, "user_authored": 0.9, "generalizable": 0.2, "clear_with_conditions": 0.4,
                      "missing": "需要另一个任务里的用户原话"}, _check())
    assert weak["status"] == r.NOT_PASSED
    assert any("不可泛化" in reason for reason in weak["reasons"]) and weak["missing"] == ["需要另一个任务里的用户原话"]


def test_assistant_only_or_unsupported_quote_never_passes():
    perfect = {"evidence_ok": True, "user_authored": 1, "generalizable": 1, "clear_with_conditions": 1}
    assert r.verdict(perfect, _check(user=0))["status"] == r.NOT_PASSED
    assert r.verdict({**perfect, "evidence_ok": False}, _check())["status"] == r.NOT_PASSED


def test_one_off_and_temporary_are_capped():
    perfect = {"evidence_ok": True, "user_authored": 1, "generalizable": 1, "clear_with_conditions": 1}
    assert r.verdict({**perfect, "one_off": True}, _check())["status"] == r.NOT_PASSED
    assert r.verdict({**perfect, "temporary": True}, _check())["status"] == r.NOT_PASSED
    assert r.verdict({**perfect, "temporary": True, "explicit_enduring": True}, _check())["status"] == r.PASSED


def test_legacy_reviews_are_bucketed_and_provider_errors_are_separated():
    assert r.classify_legacy_review({"reason": "provider_output_unrecoverable:HTTPError"})["bucket"] == "provider_error"
    got = r.classify_legacy_review({"support": "partial", "scope_ok": False, "conditions_preserved": True, "source_role_ok": True,
                                    "hypothetical_only": False, "conflicts": []})
    assert got["bucket"] == "model_partial" and got["failed_flags"] == ["support=partial", "scope_ok"]


def test_semantic_review_adapter_satisfies_the_existing_publish_contract():
    review = r.as_semantic_review("c1", {"evidence": [{"memory_id": "m", "quote": "q"}], "score": 0.8, "scores": {}, "status": "passed"})
    assert p.review_is_valid(review) and review["evidence"] == [{"memory_id": "m", "quote": "q"}]


def test_queue_merges_and_drops_published(tmp_path):
    path = tmp_path / "q.json"
    first = r.merge_queue(path, {"a": {"id": "a"}, "b": {"id": "b"}})
    path.write_text(json.dumps(first))
    second = r.merge_queue(path, {"c": {"id": "c"}}, resolved={"a"})
    assert set(second["items"]) == {"b", "c"} and second["schema"] == r.QUEUE_SCHEMA


# ---------------------------------------------------------------- 发布链路集成（假评审）
class FakeRepo:
    def set_owner(self, token): pass
    def active_units(self): return []
    def active_models(self): return []
    def active_revision(self): return 1


@pytest.fixture
def pub(tmp_path, monkeypatch):
    calls, lock = [], threading.Lock()
    behaviour = {"error": False, "row": {"evidence_ok": True, "user_authored": 0.2, "generalizable": 0.2,
                                         "clear_with_conditions": 0.2, "missing": "需要第二次出现"}}

    def fake_call(cfg, batch):
        with lock:
            calls.append([item["candidate"]["id"] for item in batch])
        if behaviour["error"]:
            return [{"id": item["candidate"]["id"], "support": "uncertain", "reason": "provider_output_unrecoverable:HTTPError"}
                    for item in batch]
        assert all("scored_item" in item and item["scored_item"]["evidence"] for item in batch)
        return [{"id": item["candidate"]["id"], **behaviour["row"]} for item in batch]

    def fake_payload(candidate, source_map, bank_id, with_memory=False):
        sources = [] if candidate["id"] == "c-unreadable" else [
            {"memory_id": mid, "document_id": "d", "chunk_id": "k", "source_text": "用户：以后都这样做事",
             "event_at": "2026-01-01T00:00:00Z", "memory_metadata": _memory(quote="以后都这样做事")["metadata"]}
            for mid in candidate["evidence_ids"]]
        return {"candidate": {"id": candidate["id"], "text": candidate["text"]}, "sources": sources}

    monkeypatch.setattr(p, "call_qwen", fake_call)
    monkeypatch.setattr(p, "source_payload", fake_payload)
    monkeypatch.setattr(p, "load_repository", lambda path: FakeRepo())
    monkeypatch.setattr(p, "load_env", lambda: {"HINDSIGHT_API_LLM_MODEL": "fake"})
    monkeypatch.setattr(p.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("EP_PREF_REVIEW_MODE_SCORED", "1")
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"owner_token": "o", "bank_id": "b"}))
    rows = [{"id": cid, "disposition": "guidance_candidate", "primary_category": "delivery", "text": "示例偏好 " + cid,
             "applies_when": ["示例条件"], "exceptions": [], "effect_on_action": "x", "evidence_ids": [cid + "-1", cid + "-2"]}
            for cid in ("c-unreadable", "c-a", "c-b")]
    dispositions, source_map = tmp_path / "d.json", tmp_path / "s.json"
    dispositions.write_text(json.dumps({"results": rows}))
    source_map.write_text(json.dumps({mid: {"id": mid, "state": "valid", "document_id": "d", "text": "s"}
                                      for row in rows for mid in row["evidence_ids"]}))
    queue = tmp_path / "queue.json"

    def run(name):
        p.main(str(dispositions), str(source_map), str(config), str(tmp_path / name), review_cache=tmp_path / "cache.json",
               review_queue=queue)
        return json.loads((tmp_path / name / "publication-report.json").read_text())

    return {"run": run, "calls": calls, "behaviour": behaviour, "queue": queue}


def test_scored_mode_skips_the_model_when_evidence_cannot_be_located(pub):
    report = pub["run"]("run1")
    sent = [i for batch in pub["calls"] for i in batch]
    assert "c-unreadable" not in sent and set(sent) == {"c-a", "c-b"}
    assert report["held"]["c-unreadable"]["reason"] == "scored_precheck_failed"
    assert report["held"]["c-a"]["reason"] == "scored_review_not_passed"
    queue = json.loads(pub["queue"].read_text())["items"]
    assert set(queue) == {"c-unreadable", "c-a", "c-b"}
    assert queue["c-a"]["missing"] == ["需要第二次出现"] and queue["c-a"]["retryable"]


def test_gateway_failure_is_unreviewed_and_retried_not_a_rejection(pub):
    pub["behaviour"]["error"] = True
    report = pub["run"]("run1")
    assert set(report["unreviewed"]) == {"c-a", "c-b"} and "c-a" not in report["held"]
    assert report["unreviewed"]["c-a"]["retryable"] is True
    assert json.loads(pub["queue"].read_text())["items"]["c-a"]["status"] == r.UNREVIEWED
    pub["calls"].clear(); pub["behaviour"]["error"] = False
    report = pub["run"]("run2")
    assert {i for batch in pub["calls"] for i in batch} == {"c-a", "c-b"}   # 下一轮重试
    assert not report["unreviewed"]


def test_unreviewed_switch_off_keeps_the_old_behaviour(pub, monkeypatch):
    monkeypatch.setenv("EP_PREF_REVIEW_PROVIDER_ERROR_AS_UNREVIEWED", "0")
    pub["behaviour"]["error"] = True
    report = pub["run"]("run1")
    assert not report["unreviewed"] and "c-a" in report["held"]


def test_scored_mode_changes_the_cache_signature(monkeypatch):
    monkeypatch.setenv("EP_PREF_REVIEW_MODE_SCORED", "0")
    legacy = p.review_signature()
    monkeypatch.setenv("EP_PREF_REVIEW_MODE_SCORED", "1")
    assert p.review_signature() != legacy


def test_role_unknown_old_memories_go_to_the_model_instead_of_failing():
    old = {"state": "valid", "document_id": "d", "chunk_id": "k", "text": "用户要求表格统一使用三线表", "metadata": {}}
    row = r.source_locator("m", old, chunk_text="[]")
    assert row["locatable"] and row["role"] == "unknown"
    check = r.precheck({"evidence_ids": ["m"]}, [row])
    assert not check["hard_fail"] and not check["assistant_only"] and check["role_unknown"] == 1
    passed = r.verdict({"evidence_ok": True, "user_authored": 0.9, "generalizable": 0.8, "clear_with_conditions": 0.8}, check)
    assert passed["status"] == r.PASSED


def test_role_is_recovered_from_the_original_chunk_when_metadata_is_missing():
    chunk = json.dumps([{"role": "assistant", "content": "我会改用三线表并统一字号。"},
                        {"role": "user", "content": "以后所有表格都统一使用三线表，不要竖线"}], ensure_ascii=False)
    assert r.role_from_chunk("以后所有表格都统一使用三线表，不要竖线", chunk) == "user"
    assert r.role_from_chunk("我会改用三线表并统一字号", chunk) == "assistant"
    assert r.role_from_chunk("完全不在原文里的一句话内容", chunk) is None


def test_replay_counts_without_network():
    import replay_review_precheck as rp
    memories = {"a1": _memory(quote="以后都用三线表"), "a2": _memory(quote="今后表格也用三线表", host="claude-code"),
                "b1": _memory(role="assistant", kind="assistant_claim")}
    fetch = lambda mid: (memories.get(mid), None)
    reviews = {"a": {"support": "partial", "scope_ok": False, "conditions_preserved": True, "source_role_ok": True,
                     "hypothetical_only": False, "conflicts": []},
               "b": {"reason": "provider_output_unrecoverable:HTTPError"}, "c": {"support": "unsupported"}}
    candidates = {"a": {"id": "a", "evidence_ids": ["a1", "a2"]}, "b": {"id": "b", "evidence_ids": ["b1"]},
                  "c": {"id": "c", "evidence_ids": ["zz"]}}
    out = rp.replay(reviews, candidates, fetch)
    assert out["legacy_buckets"] == {"model_partial": 1, "provider_error": 1, "model_unsupported": 1}
    assert out["new_rule"] == {"model_review_user_confirmed": 1, "assistant_only": 1, "hard_fail_evidence": 1}
    assert out["model_judged"] == 2


def test_user_authored_has_its_own_floor():
    # 另两项满分时 user_authored=0.25 恰好 0.7 过线；单独设门槛后不再放行
    row = {"evidence_ok": True, "user_authored": 0.25, "generalizable": 1, "clear_with_conditions": 1}
    assert r.verdict(row, _check())["status"] == r.NOT_PASSED
    assert r.verdict({**row, "user_authored": 0.5}, _check())["status"] == r.PASSED
    loose = {"review": {**r.load_config()["review"], "min_user_authored": 0.0}}
    assert r.verdict(row, _check(), loose)["status"] == r.PASSED


def test_scored_payload_wiring_uses_memory_text_chunk_text_and_real_state(monkeypatch):
    """chunk 全文只作 chunk_text，记忆自己的正文作 text，状态取真实值：角色才能从 chunk 里认出来，引文不在 chunk 里也能被发现。"""
    chunk = json.dumps([{"role": "assistant", "content": "我建议以后所有表格都统一使用三线表风格"},
                        {"role": "user", "content": "报告里的图表颜色请统一使用蓝灰色系，不要红绿"}], ensure_ascii=False)
    memories = {"m1": {"state": "valid", "document_id": "d", "chunk_id": "k", "text": "报告里的图表颜色请统一使用蓝灰色系",
                       "metadata": {}, "tags": ["host:codex"], "mentioned_at": "2026-01-02T00:00:00Z"},
                "m2": {"state": "valid", "document_id": "d", "chunk_id": "k", "text": "以后所有表格都统一使用三线表风格",
                       "metadata": {}, "mentioned_at": "2026-01-02T00:00:00Z"},
                "m3": {"state": "valid", "document_id": "d", "chunk_id": "k", "text": "x",
                       "metadata": {"source_quote": "不在原文里的引文不在原文里的引文"}, "mentioned_at": "2026-01-02T00:00:00Z"}}

    def fake_get(path, timeout=30):
        if "/chunks/" in path:
            return {"document_id": "d", "chunk_text": chunk}
        return memories[path.rsplit("/", 1)[1]]

    monkeypatch.setattr(p, "get", fake_get)
    payload = p.source_payload({"id": "c", "evidence_ids": ["m1", "m2", "m3"]}, {}, "b", with_memory=True)
    by = {s["memory_id"]: s for s in payload["sources"]}
    assert by["m1"]["memory_text"] == memories["m1"]["text"] and by["m1"]["source_text"] == chunk
    plain = p.source_payload({"id": "c", "evidence_ids": ["m1"]}, {}, "b")
    assert "memory_text" not in plain["sources"][0]  # 旧评审路径的载荷形状不变
    rows = {m: r.source_locator(m, r.locator_memory(by[m]), by[m]["source_text"]) for m in by}
    assert rows["m1"]["role"] == "user" and rows["m1"]["memory_text"].startswith("报告里")
    assert rows["m2"]["role"] == "assistant"  # 靠 chunk_text 认出来；改前永远是 unknown
    assert rows["m3"]["problem"] == "quote_not_in_source" and not rows["m3"]["locatable"]
    item = r.review_item({"id": "c"}, [rows["m1"]], payload["sources"], with_meta=True)
    assert item["evidence"][0]["window_kind"] == "user_segment" and "蓝灰色" in item["evidence"][0]["context"]
