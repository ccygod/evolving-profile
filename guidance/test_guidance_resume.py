"""The guidance worker resumes instead of starting over (WP-711).

Publication reviews survive between runs, a time budget or a budget refusal exits cleanly with the
progress kept, the baseline cannot be wiped by a status write, a finished run leaves only small files,
and the one-off seed script writes nothing in a dry run. All fakes: no model, no network, no sleeping.
"""
import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import guidance_worker as w  # noqa: E402
import observation_rebuild as rebuild  # noqa: E402
import publish_observation_guidance as p  # noqa: E402
import seed_worker_baseline as seed  # noqa: E402
from llm_budget_guard import BudgetPaused, EX_TEMPFAIL  # noqa: E402


# ---------------------------------------------------------------- publication step
class FakeRepo:
    def set_owner(self, token): pass
    def active_units(self): return []
    def active_models(self): return []
    def active_revision(self): return 1


def _candidate(i, text=None):
    return {"id": f"c{i}", "disposition": "guidance_candidate", "primary_category": "delivery",
            "text": text or f"candidate {i}", "applies_when": [], "exceptions": [], "effect_on_action": "x",
            "evidence_ids": [f"m{i}a", f"m{i}b"]}


@pytest.fixture
def pub(tmp_path, monkeypatch):
    """A publication run over 20 candidates whose reviewer is a fake with a fake clock."""
    clock = {"now": 0.0}
    calls = []
    lock = threading.Lock()
    behaviour = {"fail_on_call": None, "step": 0.0, "reason": "not enough"}

    def fake_call(cfg, batch):
        with lock:
            calls.append([item["candidate"]["id"] for item in batch])
            number = len(calls)
            clock["now"] += behaviour["step"]
        if behaviour["fail_on_call"] is not None and number >= behaviour["fail_on_call"]:
            raise BudgetPaused("downgrade", "guidance_publish")
        return [{"id": item["candidate"]["id"], "support": "unsupported", "scope_ok": False, "conditions_preserved": False,
                 "source_role_ok": True, "hypothetical_only": False, "conflicts": [], "evidence": [], "reason": behaviour["reason"]}
                for item in batch]

    def fake_payload(candidate, source_map, bank_id):
        return {"candidate": {"id": candidate["id"], "text": candidate["text"]},
                "sources": [{"memory_id": mid, "source_text": "t"} for mid in candidate["evidence_ids"]]}

    monkeypatch.setattr(p, "call_qwen", fake_call)
    monkeypatch.setattr(p, "source_payload", fake_payload)
    monkeypatch.setattr(p, "load_repository", lambda path: FakeRepo())
    monkeypatch.setattr(p, "load_env", lambda: {"HINDSIGHT_API_LLM_MODEL": "fake"})
    monkeypatch.setattr(p, "_monotonic", lambda: clock["now"])
    monkeypatch.setattr(p.time, "sleep", lambda seconds: None)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"owner_token": "o", "bank_id": "b"}))
    dispositions, source_map = tmp_path / "dispositions.json", tmp_path / "source-map.json"

    def write_candidates(rows):
        dispositions.write_text(json.dumps({"results": rows}))
        source_map.write_text(json.dumps({mid: {"id": mid, "state": "valid", "document_id": "d" + mid, "text": "s"}
                                          for row in rows for mid in row["evidence_ids"]}))

    write_candidates([_candidate(i) for i in range(20)])
    cache = tmp_path / "review-cache.json"

    def run(name, **kwargs):
        p.main(str(dispositions), str(source_map), str(config), str(tmp_path / name), review_cache=cache, **kwargs)

    return {"run": run, "calls": calls, "clock": clock, "behaviour": behaviour, "cache": cache,
            "write": write_candidates, "root": tmp_path}


def _ids(calls):
    return [identifier for batch in calls for identifier in batch]


def test_time_budget_exits_79_and_next_run_reviews_only_the_rest(pub):
    pub["behaviour"]["step"] = 100.0           # each review "takes" 100 s on the fake clock
    with pytest.raises(SystemExit) as stopped:
        pub["run"]("run1", run_seconds=150)
    assert stopped.value.code == p.EX_PARTIAL == w.EX_PARTIAL
    first = _ids(pub["calls"])
    assert 0 < len(first) < 20
    assert not (pub["root"] / "run1" / "publication-report.json").exists()   # not "completed"
    assert set(json.loads(pub["cache"].read_text())["entries"]) == set(first)  # every paid review kept

    pub["calls"].clear(); pub["behaviour"]["step"] = 0.0
    pub["run"]("run2", run_seconds=150)
    second = _ids(pub["calls"])
    assert set(first).isdisjoint(second)            # already reviewed: 0 calls
    assert set(first) | set(second) == {f"c{i}" for i in range(20)}
    report = json.loads((pub["root"] / "run2" / "publication-report.json").read_text())
    assert report["held_count"] == 20 and report["reused_reviews"] == len(first)


def test_budget_refusal_exits_like_the_worker_expects_and_keeps_progress(pub):
    pub["behaviour"]["fail_on_call"] = 3
    with pytest.raises(SystemExit) as stopped:
        pub["run"]("run1")
    assert stopped.value.code == EX_TEMPFAIL       # guidance_worker._run maps this to PausedForBudget
    kept = set(json.loads(pub["cache"].read_text())["entries"])
    assert kept and len(kept) < 20
    state = json.loads((pub["root"] / "run1" / "state.json").read_text())
    assert state["status"] == "paused_budget"

    pub["calls"].clear(); pub["behaviour"]["fail_on_call"] = None
    pub["run"]("run2")
    assert kept.isdisjoint(_ids(pub["calls"]))
    assert kept | set(_ids(pub["calls"])) == {f"c{i}" for i in range(20)}


def test_a_changed_candidate_is_the_only_one_reviewed_again(pub):
    pub["run"]("run1")
    assert len(_ids(pub["calls"])) == 20
    pub["calls"].clear()
    pub["run"]("run2")
    assert pub["calls"] == []                      # nothing changed: no model call at all
    rows = [_candidate(i) for i in range(20)]
    rows[7] = _candidate(7, text="candidate 7, reworded")
    pub["write"](rows)
    pub["run"]("run3")
    assert _ids(pub["calls"]) == ["c7"]


def test_a_provider_failure_is_retried_in_a_later_run(pub):
    pub["behaviour"]["reason"] = "provider_output_unrecoverable:HTTPError"
    pub["run"]("run1")
    pub["calls"].clear(); pub["behaviour"]["reason"] = "not enough"
    pub["run"]("run2")
    assert len(_ids(pub["calls"])) == 20


def test_without_a_cache_the_old_in_directory_resume_still_works(pub, tmp_path):
    p.main(str(tmp_path / "dispositions.json"), str(tmp_path / "source-map.json"), str(tmp_path / "config.json"), str(tmp_path / "plain"))
    assert (tmp_path / "plain" / "publication-report.json").exists()
    assert not pub["cache"].exists()


# ---------------------------------------------------------------- worker
def _observation(identifier, text="t"):
    return {"id": identifier, "text": text, "context": "", "state": "valid", "updated_at": "u",
            "source_memory_ids": [], "proof_count": 1}


@pytest.fixture
def worker(tmp_path, monkeypatch):
    root = tmp_path / "guidance-v1"; root.mkdir()
    for name, value in {"ROOT": root, "LOCK": root / "worker.lock", "STATE": root / "worker-state.json",
                        "BASELINE": root / "worker-baseline.json", "RUNS": root / "worker-runs",
                        "REVIEW_CACHE": root / "publication-review-cache.json", "SOURCE_CACHE": root / "source-memory-cache.json",
                        "CONFIG": root / "guidance-v1.json"}.items():
        monkeypatch.setattr(w, name, value)
    observations = {"rows": [_observation(i) for i in ("a", "b", "c")]}
    steps = {"rebuild_ids": [], "publish_calls": 0, "model_calls": 0, "publish_exit": None}
    monkeypatch.setattr(w, "fetch_inputs", lambda: observations["rows"])
    monkeypatch.setattr(w, "load_repository", lambda path: FakeRepo())
    monkeypatch.setattr(w, "prewarm_semantic_cache", lambda env: {"status": "ok"})
    monkeypatch.setattr(w, "consolidate_if_changed", lambda: {"status": "unchanged"})

    def fake_run(script, *args, env):
        if script == "observation_rebuild.py":
            out = Path(args[0]); out.mkdir(parents=True, exist_ok=True)
            ids = json.loads(Path(args[2]).read_text())
            steps["rebuild_ids"].append(ids); steps["model_calls"] += len(ids)
            (out / "state.json").write_text("x" * 100_000)
            (out / "source-map.json").write_text("x" * 100_000)
            (out / "observation-dispositions.json").write_text(json.dumps({"results": []}))
        elif script == "publish_observation_guidance.py":
            steps["publish_calls"] += 1
            assert "--review-cache" in args and "--run-seconds" in args
            if steps["publish_exit"] == w.EX_PARTIAL:
                raise w.PartialProgress(script)
            out = Path(args[3]); out.mkdir(parents=True, exist_ok=True)
            (out / "state.json").write_text("x" * 50_000)
            (out / "publication-report.json").write_text(json.dumps({"candidate_count": 0, "active_published": 0, "held_count": 0, "failed": 0}))
        else:
            raise AssertionError(script)
    monkeypatch.setattr(w, "_run", fake_run)
    return {"root": root, "observations": observations, "steps": steps}


def _run_dirs(root):
    runs = root / "worker-runs"
    return sorted(path.name for path in runs.iterdir()) if runs.exists() else []


def test_a_status_file_without_baseline_does_not_make_everything_new(worker):
    root = worker["root"]
    fingerprints = {row["id"]: rebuild.observation_fingerprint(row) for row in worker["observations"]["rows"]}
    (root / "worker-baseline.json").write_text(json.dumps({"seen_observation_fingerprints": fingerprints}))
    # The 2026-12-11 failure: something rewrote the status file as "rebuilding" with no baseline in it.
    (root / "worker-state.json").write_text(json.dumps({"status": "rebuilding", "pending": 9597}))
    worker["observations"]["rows"] = [_observation("a"), _observation("b", text="edited"), _observation("c"), _observation("d")]
    w.main()
    assert worker["steps"]["rebuild_ids"] == [["b", "d"]]


def test_a_full_run_writes_the_baseline_then_the_next_run_is_idle(worker):
    root = worker["root"]
    w.main()                                       # no baseline at all: everything is new once
    assert worker["steps"]["rebuild_ids"] == [["a", "b", "c"]]
    baseline = json.loads((root / "worker-baseline.json").read_text())
    assert set(baseline["seen_observation_fingerprints"]) == {"a", "b", "c"}
    (run,) = _run_dirs(root)
    left = sorted(str(path.relative_to(root / "worker-runs" / run)) for path in (root / "worker-runs" / run).rglob("*") if path.is_file())
    assert left == ["observation-ids.json", "observation-publication/publication-report.json"]
    assert w.last_completed_summary({}) is not None  # the lifecycle/summary readers still find the report

    worker["steps"]["model_calls"] = 0
    w.main()
    state = json.loads((root / "worker-state.json").read_text())
    assert state["status"] == "idle_up_to_date" and state["llm_calls"] == 0
    assert worker["steps"]["model_calls"] == 0 and len(worker["steps"]["rebuild_ids"]) == 1
    assert _run_dirs(root) == [run]                # no new run directory, no new large files


def test_an_unfinished_publication_leaves_the_baseline_alone(worker):
    root = worker["root"]
    old = {"seen_observation_fingerprints": {"a": "sha256:old"}}
    (root / "worker-baseline.json").write_text(json.dumps(old))
    worker["steps"]["publish_exit"] = w.EX_PARTIAL
    with pytest.raises(w.PartialProgress):
        w.main()
    assert json.loads((root / "worker-baseline.json").read_text()) == old
    (run,) = _run_dirs(root)
    assert not (root / "worker-runs" / run / "observation-rebuild" / "source-map.json").exists()


def test_a_candidate_no_model_could_judge_comes_back_by_itself(worker):
    root = worker["root"]
    w.main()                                       # everything is in the baseline now: a, b, c count as seen
    pending = root / "preference-evidence-pending.json"
    w.evidence_gate.save_pending(pending, {"b": "model_unavailable", "deleted": "model_unavailable"}, set(), now=0.0)
    w.main()
    assert worker["steps"]["rebuild_ids"] == [["a", "b", "c"], ["b"]]
    assert set(w.evidence_gate.load_pending(pending)) == {"b"}   # the observation behind "deleted" is gone


def test_a_legacy_state_file_baseline_is_still_read(worker):
    root = worker["root"]
    fingerprints = {row["id"]: rebuild.observation_fingerprint(row) for row in worker["observations"]["rows"][:2]}
    (root / "worker-state.json").write_text(json.dumps({"status": "completed", "seen_observation_fingerprints": fingerprints}))
    w.main()
    assert worker["steps"]["rebuild_ids"] == [["c"]]


def test_no_time_left_for_publication_stops_before_it(worker, monkeypatch):
    monkeypatch.setattr(w, "RUN_SECONDS", 0.0)
    with pytest.raises(w.PartialProgress):
        w.main()
    assert worker["steps"]["publish_calls"] == 0


# ---------------------------------------------------------------- seed script
def _seed_world(tmp_path, monkeypatch):
    root = tmp_path / "guidance-v1"; root.mkdir()
    observations = [dict(_observation(f"o{i}"), source_memory_ids=[f"m{i}"]) for i in range(6)]
    sources = {f"m{i}": {"id": f"m{i}", "text": "s", "state": "valid", "document_id": f"d{i}"} for i in range(6)}
    signature = rebuild.review_signature()
    keys = {item["id"]: rebuild.item_cache_key(item, signature) for item in rebuild.build_items(observations, sources)}
    row = lambda i, disposition="downgrade_world", reason="r": {"id": f"o{i}", "disposition": disposition, "reason": reason}
    entries = {
        "o0": {"key": keys["o0"], "row": row(0), "attempts": 1},
        "o1": {"key": keys["o1"], "row": row(1, "guidance_candidate"), "attempts": 1},   # candidate, never reviewed
        "o2": {"key": "stale", "row": row(2), "attempts": 1},                             # content changed since
        "o3": {"key": keys["o3"], "row": row(3, reason="provider_output_unrecoverable"), "attempts": 1},
        "o4": {"key": keys["o4"], "row": row(4), "attempts": 1},
    }                                                                                     # o5: not in the cache
    (root / "observation-result-cache.json").write_text(json.dumps({"schema": rebuild.CACHE_SCHEMA, "entries": entries}))
    (root / "worker-state.json").write_text(json.dumps({"status": "paused_budget", "changed_observation_ids": ["o0"]}))
    (root / "worker.lock").write_text("")
    monkeypatch.setattr(seed.rebuild, "fetch_inputs", lambda: observations)
    monkeypatch.setattr(seed.rebuild, "fetch_source_rows", lambda ids: {mid: sources[mid] for mid in ids})
    monkeypatch.setattr(seed, "running_worker_processes", lambda: [])
    monkeypatch.delenv("EVOLVING_PROFILE_OBSERVATION_RESULT_CACHE", raising=False)
    return root


def _snapshot(root):
    return {str(path): (path.stat().st_mtime_ns, path.read_bytes()) for path in root.rglob("*") if path.is_file()}


def test_seed_dry_run_writes_nothing(tmp_path, monkeypatch, capsys):
    root = _seed_world(tmp_path, monkeypatch)
    before = _snapshot(root)
    assert seed.main(["--root", str(root)]) == 0
    assert _snapshot(root) == before
    summary = json.loads(capsys.readouterr().out)
    assert summary["mode"] == "dry_run" and summary["baseline_entries_to_write"] == 2   # o0, o4
    assert summary["left_as_changed"] == {"not_in_cache": 1, "cache_key_stale": 1, "provider_unrecoverable": 1, "unreviewed_candidates": 1}


def test_seed_apply_backs_up_and_writes_a_baseline_the_worker_reads(tmp_path, monkeypatch, capsys):
    root = _seed_world(tmp_path, monkeypatch)
    assert seed.main(["--root", str(root), "--apply", "--include-unreviewed-candidates"]) == 0
    baseline = json.loads((root / "worker-baseline.json").read_text())
    assert set(baseline["seen_observation_fingerprints"]) == {"o0", "o1", "o4"}
    assert list(root.glob("worker-state.json.bak-seed-*"))
    monkeypatch.setattr(w, "BASELINE", root / "worker-baseline.json")
    current = {f"o{i}": rebuild.observation_fingerprint(_observation(f"o{i}") | {"source_memory_ids": [f"m{i}"]}) for i in range(6)}
    assert w.changed_observation_ids(current, w.load_baseline({})) == ["o2", "o3", "o5"]


def test_seed_refuses_to_apply_while_a_worker_runs(tmp_path, monkeypatch):
    root = _seed_world(tmp_path, monkeypatch)
    monkeypatch.setattr(seed, "running_worker_processes", lambda: ["123"])
    before = _snapshot(root)
    assert seed.main(["--root", str(root), "--apply"]) == 2
    assert _snapshot(root) == before


def test_process_listing_ignores_unrelated_commands():
    listing = "  10 python guidance_worker.py\n  11 vim notes.txt\n  12 python seed_worker_baseline.py --apply\n"
    assert seed.running_worker_processes(listing) == ["10"]


# ---------------------------------------------------------------- source memories between runs
def test_source_memories_are_reused_for_a_while_then_read_again(tmp_path, monkeypatch):
    reads = []
    monkeypatch.setattr(rebuild, "fetch_source_rows", lambda ids: (reads.append(list(ids)) if ids else None) or {i: {"id": i, "state": "valid"} for i in ids})
    monkeypatch.setattr(rebuild, "SOURCE_CACHE_SECONDS", 3600.0)
    observations = [{"id": "o", "source_memory_ids": ["m1", "m2"]}]
    shared = tmp_path / "source-memory-cache.json"
    rebuild.fetch_source_map(observations, tmp_path / "r1" / "source-map.json", stable_cache=shared, now=1000.0)
    rebuild.fetch_source_map(observations, tmp_path / "r2" / "source-map.json", stable_cache=shared, now=2000.0)
    assert reads == [["m1", "m2"]]                  # second run read nothing
    rebuild.fetch_source_map(observations, tmp_path / "r3" / "source-map.json", stable_cache=shared, now=1000.0 + 3601)
    assert reads[-1] == ["m1", "m2"]                # expired: read again
    assert set(json.loads((tmp_path / "r2" / "source-map.json").read_text())) == {"m1", "m2"}


def test_without_a_shared_cache_nothing_outside_the_run_directory_is_written(tmp_path, monkeypatch):
    monkeypatch.delenv(rebuild.SOURCE_CACHE_ENV, raising=False)
    monkeypatch.setattr(rebuild, "fetch_source_rows", lambda ids: {i: {"id": i} for i in ids})
    rebuild.fetch_source_map([{"id": "o", "source_memory_ids": ["m1"]}], tmp_path / "run" / "source-map.json")
    assert [path.name for path in tmp_path.rglob("*") if path.is_file()] == ["source-map.json"]
