import json
import sqlite3

from lib import process_skill_effect as se


def _signals(tmp_path, rows):
    path = tmp_path / "s.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE signals (id TEXT, type TEXT, session_id TEXT, at TEXT)")
    conn.executemany("INSERT INTO signals VALUES (?,?,?,?)", [(f"i{n}", *r) for n, r in enumerate(rows)])
    conn.commit(); conn.close()
    return path


def _activity(tmp_path, loads):
    path = tmp_path / "a.jsonl"
    path.write_text("\n".join(json.dumps({"tool": "agent_recall", "session_id": s, "at": at, "memory_ids": ids}) for s, at, ids in loads) + "\n")
    return path


def test_streak_of_ineffective_gives_revocation_suggestion_only(tmp_path):
    loads = [(f"s{i}", f"2026-01-0{i+1}T10:00:00+00:00", ["pm_skill_a"]) for i in range(4)]
    sig = _signals(tmp_path, [("correction", f"s{i}", f"2026-01-0{i+1}T10:30:00+00:00") for i in range(1, 4)] +
                   [("explicit_positive", "s0", "2026-01-01T10:20:00+00:00")])
    events = se.load_events(_activity(tmp_path, loads), model_of=lambda s, at: "famA")
    out = se.summarize(events, se.load_signals(sig))
    row = out["rows"][0]
    assert (row["effective"], row["ineffective"], row["trailing_ineffective_streak"]) == (1, 3, 3)
    assert out["revocation_suggestions"][0]["applied"] is False


def test_effective_after_failures_resets_and_mixed_and_suspected_not_counted(tmp_path):
    loads = [("s0", "2026-01-01T10:00:00+00:00", ["pm_skill_b"]), ("s1", "2026-01-02T10:00:00+00:00", ["pm_skill_b"]),
             ("s2", "2026-01-03T10:00:00+00:00", ["pm_skill_b"]), ("s3", "2026-01-04T10:00:00+00:00", ["pm_skill_b"])]
    sig = _signals(tmp_path, [("correction", "s0", "2026-01-01T11:00:00+00:00"), ("test_failed", "s1", "2026-01-02T11:00:00+00:00"),
                              ("suspected_correction", "s2", "2026-01-03T11:00:00+00:00"), ("test_recovered", "s3", "2026-01-04T11:00:00+00:00")])
    out = se.summarize(se.load_events(_activity(tmp_path, loads)), se.load_signals(sig))
    row = out["rows"][0]
    assert row["model_family"] == "unknown" and row["unobserved"] == 1 and row["effective"] == 1 and not out["revocation_suggestions"]
    assert out["loads_with_known_model"] == 0 and out["observed_loads"] == 3


def test_signals_outside_window_or_other_session_ignored(tmp_path):
    loads = [("s0", "2026-01-01T10:00:00+00:00", ["pm_x"])]
    sig = _signals(tmp_path, [("correction", "s0", "2026-01-02T10:00:00+00:00"), ("correction", "other", "2026-01-01T10:10:00+00:00")])
    assert se.summarize(se.load_events(_activity(tmp_path, loads)), se.load_signals(sig))["rows"][0]["unobserved"] == 1


def test_model_identity_from_audit_row_or_matching_trace(tmp_path):
    from lib import process_skill_effect as se
    rows = [
        {"tool": "agent_recall", "session_id": "s1", "at": "2026-01-01T00:00:00+00:00", "memory_ids": ["pm_a"], "tool_call_id": "mcp:1", "model": "fam-x"},
        {"tool": "agent_recall", "session_id": "s1", "at": "2026-01-01T00:01:00+00:00", "memory_ids": ["pm_a"], "tool_call_id": "mcp:2"},
        {"tool": "agent_recall", "session_id": "s1", "at": "2026-01-01T00:02:00+00:00", "memory_ids": ["pm_a"], "tool_call_id": "mcp:3"},
    ]
    path = tmp_path / "activity.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    index = se.model_index_from_records([{"tool_call_id": "mcp:2", "model_profile": {"family": "fam-y"}},
                                         {"tool_call_id": "mcp:3", "model_profile": {"family": "unknown"}}])
    assert index == {"mcp:2": "fam-y"}
    assert [e["model_family"] for e in se.load_events(path, model_by_call=index)] == ["fam-x", "fam-y", "unknown"]
    assert [e["model_family"] for e in se.load_events(path)] == ["fam-x", "unknown", "unknown"]
