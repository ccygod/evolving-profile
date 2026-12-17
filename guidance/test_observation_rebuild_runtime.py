"""A run must stop inside its time budget, keep every result it paid for, and never clobber another run's cache."""
import json, sys, threading, time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import observation_rebuild as o  # noqa: E402


def _obs(n):
    return [{"id": f"o{i}", "text": f"t{i}", "context": "", "source_memory_ids": []} for i in range(n)]


@pytest.fixture
def env(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(o, "RESULT_CACHE", tmp_path / "cache.json")
    monkeypatch.setattr(o, "fetch_inputs", lambda: _obs(40))
    monkeypatch.setattr(o, "fetch_source_map", lambda observations, path: {})
    monkeypatch.setattr(o, "load_env", lambda: {})
    monkeypatch.setattr(o, "_is_unconfirmed_assistant_observation", lambda item: False)
    o._TOUCHED.clear()

    def fake_call(cfg, batch):
        calls.append([item["id"] for item in batch]); time.sleep(0.1)
        return [{"id": item["id"], "disposition": "downgrade_world", "primary_category": None, "related_categories": [],
                 "text": item["text"], "applies_when": [], "exceptions": [], "effect_on_action": "", "evidence_ids": [], "reason": "r"}
                for item in batch]
    monkeypatch.setattr(o, "call_qwen", fake_call)
    return tmp_path, calls


def test_time_budget_stops_dispatch_and_keeps_paid_results(env, monkeypatch):
    tmp_path, calls = env
    monkeypatch.setattr(o, "RUN_SECONDS", 0.12)
    with pytest.raises(SystemExit) as stopped:
        o.main(str(tmp_path / "run"))
    assert stopped.value.code == o.EX_PARTIAL
    assert 0 < len(calls) < 5                      # stopped early: 5 batches exist
    cache = json.loads((tmp_path / "cache.json").read_text())["entries"]
    assert set(cache) == {i for batch in calls for i in batch}   # every paid batch was kept


def test_a_closed_stdout_does_not_stop_recording(env, monkeypatch):
    tmp_path, calls = env
    def broken(*a, **k): raise BrokenPipeError
    monkeypatch.setattr("builtins.print", broken)
    o.main(str(tmp_path / "run"))
    assert len(json.loads((tmp_path / "cache.json").read_text())["entries"]) == 40


def test_saving_merges_with_entries_another_run_wrote(tmp_path):
    path = tmp_path / "cache.json"
    o._TOUCHED.clear()
    other = {"schema": o.CACHE_SCHEMA, "entries": {"a": {"key": "k", "row": {"id": "a"}, "attempts": 1}}}
    path.write_text(json.dumps(other))
    mine = {"schema": o.CACHE_SCHEMA, "entries": {}}          # loaded before the other run saved
    o.remember_result(mine, {"id": "b"}, "k2")
    o.save_result_cache(mine, path=path)
    assert set(json.loads(path.read_text())["entries"]) == {"a", "b"}
