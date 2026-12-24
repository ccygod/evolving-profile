"""Every run says whether it achieved anything, and the scheduler keeps the count."""
import json
import sqlite3

import v6.daemon as daemon
from v6 import job_evidence as je
from v6.daemon import ScheduledJob, SchedulerDaemon

R = je.Reads(("output.in",), ("output.out",))


def _out(**kw):
    return {"output": kw}


def test_each_outcome():
    assert je.count(R, "ok", _out(**{"in": 5, "out": 2})) == ("result", 5, 2)
    assert je.count(R, "ok", _out(**{"in": 5, "out": 0})) == ("nothing", 5, 0)
    assert je.count(R, "ok", _out(**{"in": 0, "out": 0}))[0] == "empty"
    assert je.count(R, "idle", {})[0] == "empty"
    assert je.count(R, "paused_budget", {})[0] == "not_run"
    assert je.count(R, "worker_error", {})[0] == "failed"
    assert je.count(R, "partial", _out(**{"in": 0, "out": 0}))[0] == "failed"  # every step failed: that is not "no input"


def test_output_that_does_not_tell_is_never_normal():
    assert je.count(R, "ok", {"tail": "}"})[0] == "unclear"
    assert je.count(None, "ok", _out(**{"in": 5, "out": 5}))[0] == "unclear"
    assert je.count(je.Reads((), ("output.out",)), "ok", _out(out=0))[0] == "unclear"
    assert je.count(je.Reads(("a.b",), (lambda s: 1 / 0,)), "ok", {})[0] == "unclear"


def test_a_check_that_found_nothing_did_its_work_but_one_without_input_did_not():
    check = je.Reads(("output.in",), ("output.out",), zero_ok="clean")
    assert je.count(check, "ok", _out(**{"in": 5, "out": 0}))[0] == "result"
    assert je.count(check, "ok", _out(**{"in": 0, "out": 0}))[0] == "empty"


def test_worker_and_rollout_fields():
    worker = je.READS["context-worker"]
    assert je.count(worker, "ok", _out(jobs=[{"status": "idle"}, {"status": "failed"}])) == ("nothing", 1, 0)
    assert je.count(worker, "ok", _out(jobs=[{"status": "idle"}, {"status": "complete"}])) == ("result", 1, 1)
    rollout = je.READS["ledger-rollout"]
    assert je.count(rollout, "ok", _out(counts={"a:unchanged": 9, "a:skipped_no_answer": 2}))[0] == "empty"
    assert je.count(rollout, "ok", _out(counts={"a:unchanged": 9, "a:written": 2})) == ("result", 2, 2)
    assert je.count(rollout, "ok", _out(counts={"a:broken": 3})) == ("nothing", 3, 0)


def test_every_production_job_declares_what_it_reads(tmp_path):
    jobs = daemon.build_production_jobs(tmp_path, bank_id="b")
    assert {j.name for j in jobs} == set(je.READS)
    assert all(j.reads for j in jobs)


def test_scheduler_keeps_one_row_per_day_and_outcome_and_drops_old_ones(tmp_path):
    now, out = [1_800_000_000.0], [0]
    d = SchedulerDaemon(tmp_path / "s.sqlite3", clock=lambda: now[0])
    d.register(ScheduledJob("j", 60, lambda: {"status": "ok", "output": {"in": 3, "out": out[0]}}, reads=R))
    assert d.run_job("j")["evidence"] == {"outcome": "nothing", "seen": 3, "made": 0}
    now[0] += 61
    d.run_job("j")
    out[0] = 2
    now[0] += 61
    d.run_job("j")
    with sqlite3.connect(tmp_path / "s.sqlite3") as db:
        rows = db.execute("SELECT outcome, runs, seen, made FROM job_runs ORDER BY outcome").fetchall()
        assert rows == [("nothing", 2, 6, 0), ("result", 1, 3, 2)]
        assert db.execute("SELECT registered_at, evidence_json FROM job_state").fetchone() == (1_800_000_000.0, "{}")
    now[0] += 90 * 86400
    d.run_job("j")
    with sqlite3.connect(tmp_path / "s.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM job_runs").fetchone()[0] == 1


def test_a_crash_counts_as_failed(tmp_path):
    d = SchedulerDaemon(tmp_path / "s.sqlite3")
    d.register(ScheduledJob("j", 60, lambda: 1 / 0, reads=R))
    d.run_job("j")
    with sqlite3.connect(tmp_path / "s.sqlite3") as db:
        assert db.execute("SELECT outcome, runs FROM job_runs").fetchall() == [("failed", 1)]


def test_state_file_of_the_previous_version_is_upgraded(tmp_path):
    path = tmp_path / "s.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE job_state (name TEXT PRIMARY KEY, last_run_at REAL NOT NULL DEFAULT 0, next_due_at REAL NOT NULL DEFAULT 0,"
                   " last_status TEXT NOT NULL DEFAULT 'never', consecutive_failures INTEGER NOT NULL DEFAULT 0, last_summary_json TEXT NOT NULL"
                   " DEFAULT '{}', consecutive_partials INTEGER NOT NULL DEFAULT 0, interval_seconds REAL NOT NULL DEFAULT 0)")
        db.execute("INSERT INTO job_state (name, last_run_at, interval_seconds) VALUES ('j', 5, 60)")
    d = SchedulerDaemon(path, clock=lambda: 1000.0)
    d.register(ScheduledJob("j", 60, lambda: {}, reads=R))
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT registered_at, last_run_at FROM job_state").fetchone() == (1000.0, 5.0)


def test_a_script_that_prints_a_python_dict_is_read(tmp_path):
    res = daemon._run_cmd(["python3", "-c", "print({'status': 'ready', 'rebuilt': True})"])
    assert res == {"status": "ok", "output": {"status": "ready", "rebuilt": True}}
    assert je.count(je.READS["topic-catalog"], "ok", res)[0] == "result"


def test_backfill_reads_dated_log_lines_and_leaves_known_days_alone(tmp_path):
    log = tmp_path / "d.log"
    row = {"job": "random-audit", "status": "ok", "summary": _out(eligible=9, appended=0)}
    log.write_text("\n".join([json.dumps({**row, "at": "2026-12-22T01:00:00+00:00"}), json.dumps({**row, "at": "2026-12-23T01:00:00+00:00"}),
                              json.dumps(row), "not json"]))
    db = tmp_path / "s.sqlite3"
    assert je.backfill(str(db), [str(log)]) == 2
    assert je.backfill(str(db), [str(log)]) == 0


def test_events_sync_adds_up_what_its_adapters_stored(tmp_path, monkeypatch):
    ev = tmp_path / "events"
    ev.mkdir()
    (ev / "replay.py").write_text("")
    monkeypatch.setattr(daemon, "_code_dir", lambda root, name, legacy: ev)
    monkeypatch.setattr(daemon, "_run_cmd", lambda cmd, **kw: {"status": "ok", "output": {"files": 2, "inserted": 1 if "codex" in cmd else 0}})
    res = daemon._run_events_sync_py("python", tmp_path)
    assert je.count(je.READS["events-sync"], res["status"], res) == ("result", 12, 1)
