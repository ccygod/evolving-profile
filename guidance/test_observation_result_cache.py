"""Reviewed observations are kept between worker runs; only changed ones go back to the model."""
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import guidance_worker  # noqa: E402
import observation_rebuild as ob  # noqa: E402


def item(identifier, text="规则 A", records=None):
    records = records if records is not None else [{"id": "m1", "text": "来源原文", "state": "valid", "document_id": "d1"}]
    return {"id": identifier, "text": text, "context": "ctx", "allowed_evidence_ids": [r["id"] for r in records], "source_records": records}


def row(identifier, reason=None):
    return {"id": identifier, "disposition": "held_insufficient_evidence", "reason": reason}


def test_unchanged_observation_is_reused_and_not_sent_again():
    sig = ob.review_signature()
    cache = {"schema": ob.CACHE_SCHEMA, "entries": {}}
    first = item("o1")
    ob.remember_result(cache, row("o1"), ob.item_cache_key(first, sig))
    state = {"results": {}, "errors": {}}
    reused, _ = ob.reuse_cached_results([item("o1")], state, cache, sig)
    assert reused == 1 and "o1" in state["results"]


def test_changed_text_or_sources_are_reviewed_again():
    sig = ob.review_signature()
    cache = {"schema": ob.CACHE_SCHEMA, "entries": {}}
    ob.remember_result(cache, row("o1"), ob.item_cache_key(item("o1"), sig))
    for changed in (item("o1", text="规则 B"),
                    item("o1", records=[{"id": "m1", "text": "来源被改写", "state": "valid", "document_id": "d1"}]),
                    item("o1", records=[{"id": "m1", "text": "来源原文", "state": "retracted", "document_id": "d1"}])):
        state = {"results": {}, "errors": {}}
        reused, _ = ob.reuse_cached_results([changed], state, cache, sig)
        assert reused == 0, "a changed observation must go back to the model"


def test_a_new_review_prompt_invalidates_every_entry():
    cache = {"schema": ob.CACHE_SCHEMA, "entries": {}}
    ob.remember_result(cache, row("o1"), ob.item_cache_key(item("o1"), "old-prompt"))
    state = {"results": {}, "errors": {}}
    assert ob.reuse_cached_results([item("o1")], state, cache, ob.review_signature())[0] == 0


def test_provider_failures_are_retried_a_few_runs_then_kept():
    sig = ob.review_signature()
    key = ob.item_cache_key(item("o1"), sig)
    cache = {"schema": ob.CACHE_SCHEMA, "entries": {}}
    for _ in range(ob.RETRY_UNRECOVERABLE_RUNS):
        state = {"results": {}, "errors": {}}
        assert ob.reuse_cached_results([item("o1")], state, cache, sig)[0] == 0  # still worth another try
        ob.remember_result(cache, row("o1", "provider_output_unrecoverable"), key)
    state = {"results": {}, "errors": {}}
    assert ob.reuse_cached_results([item("o1")], state, cache, sig)[0] == 1  # given up retrying, kept as held
    assert cache["entries"]["o1"]["attempts"] == ob.RETRY_UNRECOVERABLE_RUNS


def test_cache_round_trips_and_forgets_removed_observations(tmp_path):
    path = tmp_path / "cache.json"
    sig = ob.review_signature()
    cache = {"schema": ob.CACHE_SCHEMA, "entries": {}}
    for ident in ("keep", "gone"):
        ob.remember_result(cache, row(ident), ob.item_cache_key(item(ident), sig))
    ob.save_result_cache(cache, {"keep"}, path)
    assert set(ob.load_result_cache(path)["entries"]) == {"keep"}


def test_damaged_cache_file_is_treated_as_empty(tmp_path):
    path = tmp_path / "cache.json"
    path.write_text("{ not json")
    assert ob.load_result_cache(path) == {"schema": ob.CACHE_SCHEMA, "entries": {}}


def test_already_reviewed_this_run_is_not_overwritten_by_the_cache():
    sig = ob.review_signature()
    cache = {"schema": ob.CACHE_SCHEMA, "entries": {}}
    ob.remember_result(cache, row("o1", "older"), ob.item_cache_key(item("o1"), sig))
    state = {"results": {"o1": row("o1", "fresh")}, "errors": {}}
    assert ob.reuse_cached_results([item("o1")], state, cache, sig)[0] == 0
    assert state["results"]["o1"]["reason"] == "fresh"


# ---- worker state -------------------------------------------------------------------------
def test_worker_exit_75_means_paused_not_failed():
    done = subprocess.CompletedProcess(["x"], 75)
    with patch.object(guidance_worker.subprocess, "run", return_value=done):
        with pytest.raises(guidance_worker.PausedForBudget):
            guidance_worker._run("observation_rebuild.py", env={})


def test_worker_other_failures_still_raise():
    done = subprocess.CompletedProcess(["x"], 1)
    with patch.object(guidance_worker.subprocess, "run", return_value=done):
        with pytest.raises(subprocess.CalledProcessError):
            guidance_worker._run("observation_rebuild.py", env={})


def test_worker_zero_exit_is_success():
    with patch.object(guidance_worker.subprocess, "run", return_value=subprocess.CompletedProcess(["x"], 0)):
        guidance_worker._run("observation_rebuild.py", env={})


# ---- the whole rebuild, end to end ---------------------------------------------------------
@pytest.fixture
def rebuild_env(tmp_path, monkeypatch):
    rows = [{"id": f"o{i}", "text": f"观察 {i}", "context": "c", "source_memory_ids": [f"m{i}"], "metadata": {}, "proof_count": 2} for i in range(3)]
    sources = {f"m{i}": {"id": f"m{i}", "text": f"来源 {i}", "state": "valid", "document_id": f"d{i}", "fact_type": "world"} for i in range(3)}
    monkeypatch.setattr(ob, "fetch_inputs", lambda *a, **k: rows)
    monkeypatch.setattr(ob, "fetch_source_map", lambda observations, path: sources)
    monkeypatch.setattr(ob, "load_env", lambda: {})
    monkeypatch.setattr(ob, "RESULT_CACHE", tmp_path / "cache.json")
    return tmp_path


def good(cfg, batch):
    return [{"id": i["id"], "disposition": "knowledge_observation", "primary_category": None, "related_categories": [], "text": i["text"],
             "applies_when": [], "exceptions": [], "effect_on_action": "", "evidence_ids": [], "reason": "ok"} for i in batch]


def test_second_run_in_a_fresh_directory_makes_no_model_calls(rebuild_env, monkeypatch):
    calls = []
    monkeypatch.setattr(ob, "call_qwen", lambda cfg, batch: calls.append(len(batch)) or good(cfg, batch))
    ob.main(str(rebuild_env / "run-1"))
    first = sum(calls)
    assert first == 3
    calls.clear()
    ob.main(str(rebuild_env / "run-2"))  # what the worker does every half hour: a new directory
    assert calls == [], "reviewed observations must not be sent to the model again"
    report = json.loads((rebuild_env / "run-2" / "observation-dispositions.json").read_text())
    assert report["completed"] == 3 and report["failed"] == 0


def test_budget_pause_stops_cleanly_without_inventing_failed_reviews(rebuild_env, monkeypatch):
    def paused(cfg, batch):
        raise ob.BudgetPaused("hard_cap")
    monkeypatch.setattr(ob, "call_qwen", paused)
    with pytest.raises(SystemExit) as stop:
        ob.main(str(rebuild_env / "run-1"))
    assert stop.value.code == ob.EX_TEMPFAIL
    state = json.loads((rebuild_env / "run-1" / "state.json").read_text())
    assert state["status"] == "paused_budget" and state["paused_tier"] == "hard_cap"
    assert state["results"] == {}, "a budget pause must not be written down as a finished or failed review"
    assert not (rebuild_env / "run-1" / "observation-dispositions.json").exists()  # nothing gets published from a paused run


def test_work_done_before_a_pause_is_kept_for_the_next_run(rebuild_env, monkeypatch):
    calls = []
    monkeypatch.setattr(ob, "call_qwen", lambda cfg, batch: calls.append(len(batch)) or good(cfg, batch))
    ob.main(str(rebuild_env / "run-1"), {"o0", "o1"})  # two of the three reviewed, then the run ends
    calls.clear()
    monkeypatch.setattr(ob, "call_qwen", lambda cfg, batch: calls.append(sorted(i["id"] for i in batch)) or good(cfg, batch))
    ob.main(str(rebuild_env / "run-2"))
    assert calls == [["o2"]], "only the observation not reviewed before is sent"


def test_results_already_in_the_directory_state_are_remembered(rebuild_env, monkeypatch):
    """A copied or resumed state seeds the cache, so progress made anywhere is not repeated."""
    run = rebuild_env / "run-1"
    run.mkdir()
    (run / "state.json").write_text(json.dumps({"schema": "guidance.observation-rebuild.v1", "status": "running",
                                               "results": {"o0": good({}, [{"id": "o0", "text": "观察 0"}])[0]}, "errors": {}}))
    monkeypatch.setattr(ob, "call_qwen", lambda cfg, batch: (_ for _ in ()).throw(ob.BudgetPaused("hard_cap")))
    with pytest.raises(SystemExit):
        ob.main(str(run))
    assert "o0" in ob.load_result_cache()["entries"]


def test_observations_that_failed_before_are_reviewed_last(rebuild_env, monkeypatch):
    order = []
    monkeypatch.setattr(ob, "call_qwen", lambda cfg, batch: order.append([i["id"] for i in batch]) or good(cfg, batch))
    sig = ob.review_signature()
    cache = ob.load_result_cache()
    hard = {"id": "o0", "text": "观察 0", "context": "c", "allowed_evidence_ids": ["m0"],
            "source_records": [{"id": "m0", "text": "来源 0", "state": "valid", "document_id": "d0"}]}
    ob.remember_result(cache, row("o0", "provider_output_unrecoverable"), ob.item_cache_key(hard, sig))
    ob.save_result_cache(cache)
    ob.main(str(rebuild_env / "run-1"))
    flat = [identifier for batch in order for identifier in batch]
    assert flat[-1] == "o0" and set(flat) == {"o0", "o1", "o2"}, flat
