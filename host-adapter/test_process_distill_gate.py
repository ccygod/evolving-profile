import sqlite3

from lib import process_distill_gate as gate


def rec(session, outcome="ambiguous", verified=False, at="2026-01-01T00:00:00", **extra):
    return {"primary_context": {"session_id": session}, "outcome": outcome, "task_verified": verified, "at": at, **extra}


def judge_yes(candidate, instances):
    return {"surprising": True, "confidence": 0.8, "reason": "非常识"}


def test_single_session_repeated_is_not_independent():
    items = [rec("s1"), rec("s1"), rec("s1")]
    verdict = gate.evaluate_distillation({}, items, judge=judge_yes)
    assert (verdict.layer, verdict.decision, verdict.instance_count) == ("curated", "not_independent", 1)


def test_two_sessions_without_contrast_stay_curated():
    items = [rec("s1", "correct", True), rec("s2", "correct", True)]
    verdict = gate.evaluate_distillation({}, items, judge=judge_yes)
    assert verdict.decision == "no_contrast" and verdict.layer == "curated"


def test_failure_then_verified_success_in_same_session_counts():
    items = [rec("s1", "failed", at="1"), rec("s1", "recovered", True, at="2"), rec("s2", "failed", at="1"), rec("s2", "correct", True, at="3")]
    verdict = gate.evaluate_distillation({}, items, judge=judge_yes)
    assert verdict.decision == "admit" and verdict.layer == "skill" and verdict.instance_count == 2


def test_success_before_failure_is_not_a_contrast():
    assert not gate.has_failure_to_success([rec("s1", "correct", True, at="1"), rec("s1", "failed", at="2")])


def test_unverified_success_is_not_a_contrast():
    assert not gate.has_failure_to_success([rec("s1", "failed", at="1"), rec("s1", "recovered", False, at="2")])


def test_signal_prefix_must_match():
    ok = [{"session_id": "a", "type": "test_failed", "at": "1"}, {"session_id": "a", "type": "test_recovered", "at": "2"}]
    bad = [{"session_id": "a", "type": "test_failed", "at": "1"}, {"session_id": "a", "type": "lint_recovered", "at": "2"}]
    assert gate.has_failure_to_success(ok) and not gate.has_failure_to_success(bad)


def test_surprise_not_judged_holds_but_never_rejects():
    items = [rec("s1", "failed", at="1"), rec("s1", "recovered", True, at="2"), rec("s2", "failed", at="1"), rec("s2", "recovered", True, at="2")]
    assert gate.evaluate_distillation({}, items).decision == "hold_for_surprise"
    assert gate.evaluate_distillation({}, items, judge=lambda c, i: None).decision == "hold_for_surprise"
    def boom(c, i):
        raise RuntimeError("x")
    assert gate.evaluate_distillation({}, items, judge=boom).layer == "curated"
    common = gate.evaluate_distillation({}, items, judge=lambda c, i: {"surprising": False, "reason": "常识"})
    assert common.layer == "curated" and common.surprise["surprising"] is False


def test_external_history_id_gives_session():
    assert gate.session_of({"source_trace_ids": ["codex_thread_history:019f2530-fb8b-7333-9c1b-42e4ca439234"]}) == "019f2530-fb8b-7333-9c1b-42e4ca439234"
    assert gate.session_of({}) is None


def test_switch_default_off():
    assert gate.gate_enabled({}) is False
    assert gate.gate_enabled({"EVOLVING_PROFILE_PROCESS_DISTILL_GATE": "1"}) is True


def test_load_recovery_signals_read_only(tmp_path):
    path = tmp_path / "s.sqlite"
    db = sqlite3.connect(path)
    db.execute("create table signals (id text, type text, session_id text, turn_index int, at text)")
    db.executemany("insert into signals values (?,?,?,?,?)", [("1", "test_failed", "a", 1, "t1"), ("2", "test_recovered", "a", 2, "t2"), ("3", "correction", "a", 3, "t3")])
    db.commit(); db.close()
    rows = gate.load_recovery_signals(path)
    assert [r["type"] for r in rows] == ["test_failed", "test_recovered"] and gate.has_failure_to_success(rows)
    assert gate.load_recovery_signals(tmp_path / "missing.sqlite") == []
