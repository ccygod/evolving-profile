"""F11 重评试跑：分层抽样、提示词结构（不发送）、小样本评审与汇总、片段截取。虚构数据，不联网不调模型。"""
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import preference_backfill as bf  # noqa: E402
import preference_review as r  # noqa: E402


def old_review(kind):
    base = {"scope_ok": True, "conditions_preserved": True, "source_role_ok": True, "hypothetical_only": False, "conflicts": []}
    if kind == "error":
        return {"id": "x", "support": "uncertain", "reason": "provider_output_unrecoverable:HTTPError"}
    return {**base, "id": "x", "support": kind, "reason": ""}


REVIEWS = {**{f"p{i}": old_review("partial") for i in range(6)}, **{f"u{i}": old_review("unsupported") for i in range(6)},
           **{f"e{i}": old_review("error") for i in range(2)}, "s0": old_review("supported")}


def test_sample_is_stratified_seeded_and_skips_empty_strata():
    out = bf.stratified_sample(REVIEWS, 8, "7")
    kinds = [name for name, _ in out["picked"]]
    assert len(out["picked"]) == 8 and {"model_partial", "model_unsupported", "provider_error"} <= set(kinds)
    assert out["picked"] == bf.stratified_sample(REVIEWS, 8, "7")["picked"]                # 同种子可复现
    assert out["picked"] != bf.stratified_sample(REVIEWS, 8, "8")["picked"]
    without_errors = {k: v for k, v in REVIEWS.items() if not k.startswith("e")}
    assert bf.stratified_sample(without_errors, 5, "1")["empty_strata"] == ["provider_error"]
    assert len(bf.stratified_sample(REVIEWS, 100, "1")["picked"]) == len(REVIEWS)           # 不够就全取


CHUNK = "[session=s]\n[role: user]\n以后汇报材料一律先给结论再给细节，不要铺垫\n[user:end]\n\n[role: assistant]\n好的，" + "我会这样做。" * 300


def memory(text="用户要求汇报材料先给结论再给细节", doc="d", **meta):
    return {"id": "m", "text": text, "document_id": doc, "chunk_id": "k", "state": "valid", "metadata": meta, "tags": ["host:codex"],
            "mentioned_at": "2026-01-02T00:00:00Z"}


def fetcher(chunks=None):
    def fetch(memory_id):
        return memory(), (chunks or {}).get(memory_id, CHUNK)
    return fetch


CANDS = {cid: {"id": cid, "text": "汇报先给结论", "applies_when": ["写汇报"], "exceptions": [], "effect_on_action": "x",
               "evidence_ids": [cid + "-1", cid + "-2"]} for cid in REVIEWS}


def test_window_is_centred_on_the_users_words_not_the_chunk_head():
    padded = "[role: assistant]\n" + "无关的开头内容。" * 200 + "\n\n" + CHUNK
    window = r.best_user_window(padded, "用户要求汇报材料先给结论再给细节")
    assert window and "先给结论再给细节" in window and len(window) < 1700
    assert r.best_user_window(CHUNK, "完全不相干的文字内容在这里") is None                   # 不相关则不冒充
    assert r.best_user_window("刘某在某日要求汇报先给结论（叙述性的改写句）", "汇报先给结论") is None  # 没有用户消息
    json_chunk = json.dumps([{"role": "assistant", "content": "x" * 50}, {"role": "user", "content": "汇报材料以后先给结论再给细节"}])
    assert "先给结论再给细节" in r.best_user_window(json_chunk, "汇报材料先给结论再给细节")


def test_review_item_reports_window_kinds_without_changing_the_prompt_payload():
    loc = [r.source_locator("c-1", memory(), CHUNK)]
    item = r.review_item(CANDS["p0"], loc, [{"memory_id": "c-1", "source_text": CHUNK}], with_meta=True)
    assert item["evidence"][0]["window_kind"] == "user_segment"
    plain = r.review_item(CANDS["p0"], loc, [{"memory_id": "c-1", "source_text": CHUNK}])
    assert "window_kind" not in plain["evidence"][0]
    quoted = r.source_locator("c-1", memory(source_quote="以后汇报材料一律先给结论再给细节"), CHUNK)
    assert r.review_item(CANDS["p0"], [quoted], [{"memory_id": "c-1", "source_text": CHUNK}], with_meta=True)["evidence"][0]["window_kind"] == "quote"


def test_dry_run_prompts_describe_structure_and_never_call_the_model(monkeypatch):
    monkeypatch.setattr(bf, "run_model", lambda *a, **k: pytest.fail("dry run must not call the model"))
    picked = bf.stratified_sample(REVIEWS, 6, "1")["picked"]
    built = bf.build_sample_items(picked, CANDS, fetcher())
    structure = bf.prompt_structure(built["to_model"], batch_size=4)
    assert len(structure["batches"]) == 2 and structure["total_tokens"] > structure["output_tokens"] > 0
    assert structure["window_kinds"]["user_segment"] == 12                                 # 6 条 × 2 来源
    assert all(b["prompt_chars"] > 0 and len(b["evidence_per_item"]) == b["items"] for b in structure["batches"])
    assert "汇报" not in json.dumps(structure, ensure_ascii=False)                          # 只有长度与结构，没有正文


def test_precheck_failures_are_decided_without_the_model():
    picked = [("model_partial", "p0"), ("model_partial", "p1")]
    broken = lambda memory_id: (None, None) if memory_id.startswith("p0") else (memory(), CHUNK)  # noqa: E731
    built = bf.build_sample_items(picked, CANDS, broken)
    assert [row["id"] for row in built["prechecked"]] == ["p0"] and [row["id"] for row in built["to_model"]] == ["p1"]
    assert built["prechecked"][0]["verdict"]["status"] == r.NOT_PASSED and not built["prechecked"][0]["verdict"]["model_reviewed"]


def fake_call(answers):
    def call(request, timeout, *, caller, priority):
        assert caller == "preference_backfill" and priority == "background"
        prompt = json.loads(request.data)["messages"][0]["content"]
        ids = [i["candidate"]["id"] for i in json.loads(prompt.split("输入：\n", 1)[1])]
        rows = [{"id": i, **answers(i)} for i in ids]
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps({"results": rows})}}]}).encode())
    return call


CFG = {"HINDSIGHT_API_LLM_MODEL": "m", "HINDSIGHT_API_LLM_BASE_URL": "http://x", "HINDSIGHT_API_LLM_API_KEY": "k"}


def test_judging_a_sample_scores_each_item_and_summarises_without_original_text():
    picked = bf.stratified_sample(REVIEWS, 6, "1")["picked"]
    built = bf.build_sample_items(picked, CANDS, fetcher())
    good = {"evidence_ok": True, "user_authored": 0.9, "generalizable": 0.9, "clear_with_conditions": 0.8, "explicit_enduring": True,
            "evidence": [], "reason": "ok"}
    bad = {"evidence_ok": True, "user_authored": 0.2, "generalizable": 0.2, "clear_with_conditions": 0.2, "missing": "需要第二次出现"}
    judged = bf.judge_sample(built["to_model"], CFG, call=fake_call(lambda i: good if i.startswith("p") else bad))
    report = bf.sample_report(built["prechecked"] + judged, "1", 6)
    assert report["sampled"] == 6 and report["model_judged"] == 6
    assert 0 < report["pass_rate"] < 1 and report["band"] == "reasonable"
    assert report["by_stratum"]["model_partial"]["passed"] == report["by_stratum"]["model_partial"]["n"]
    assert set(report["mean_scores"]) == {"user_authored", "generalizable", "clear_with_conditions"}
    assert all(set(v) >= {"id", "scores", "status", "missing"} for v in report["verdicts"])
    assert "汇报先给结论" not in json.dumps(report, ensure_ascii=False)


def test_band_flags_all_pass_and_none_pass():
    def fake(status):
        return [{"id": str(i), "stratum": "s", "verdict": {"status": status, "score": 0.0, "model_reviewed": True, "scores": {}}} for i in range(10)]
    assert bf.sample_report(fake("passed"), "1", 10)["band"] == "too_high"
    assert bf.sample_report(fake("not_passed"), "1", 10)["band"] == "too_low"


def test_inputs_fall_back_to_the_cross_run_caches(tmp_path):
    rev, res = tmp_path / "rev.json", tmp_path / "res.json"
    rev.write_text(json.dumps({"entries": {"a": {"review": old_review("partial")}, "b": {"review": old_review("unsupported")}}}))
    res.write_text(json.dumps({"entries": {"a": {"row": {"id": "a", "disposition": "guidance_candidate", "text": "t"}},
                                            "b": {"row": {"id": "b", "disposition": "downgrade_world"}}}}))
    reviews, candidates = bf.load_rereview_inputs(None, str(rev), str(res))
    assert set(reviews) == {"a"} and set(candidates) == {"a"}
