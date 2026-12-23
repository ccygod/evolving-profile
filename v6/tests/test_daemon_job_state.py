"""job_state: partial runs are counted on their own, old state files keep working, log lines carry a time."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from v6 import daemon as daemon_module
from v6.daemon import ScheduledJob, SchedulerDaemon, build_production_jobs


def _row(path, name):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return dict(conn.execute("select * from job_state where name=?", (name,)).fetchone())
    finally:
        conn.close()


def _job(outcomes):
    def handler():
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return {"status": outcome}

    return ScheduledJob("sync", 60.0, handler)


def test_partials_are_counted_apart_from_failures(tmp_path):
    db = tmp_path / "s.sqlite3"
    outcomes = ["partial", "partial", "paused_budget", RuntimeError("x"), "partial", "ok"]
    daemon = SchedulerDaemon(db)
    daemon.register(_job(outcomes))
    seen = []
    while outcomes:
        daemon.run_job("sync", force=True)
        row = _row(db, "sync")
        seen.append((row["consecutive_partials"], row["consecutive_failures"]))
    assert seen == [(1, 0), (2, 0), (2, 0), (2, 1), (3, 0), (0, 0)]


def test_partial_count_survives_a_restart_and_keeps_the_normal_interval(tmp_path):
    db = tmp_path / "s.sqlite3"
    for expected in (1, 2):
        daemon = SchedulerDaemon(db, clock=lambda: 1000.0)
        daemon.register(_job(["partial"]))
        daemon.run_job("sync", force=True)
        row = _row(db, "sync")
        assert row["consecutive_partials"] == expected and row["next_due_at"] == 1060.0
    assert daemon.status_snapshot()["jobs"][0]["consecutive_partials"] == 2


def test_state_file_of_an_older_version_is_upgraded_in_place(tmp_path):
    db = tmp_path / "s.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE job_state (name TEXT PRIMARY KEY, last_run_at REAL NOT NULL DEFAULT 0, next_due_at REAL NOT NULL "
                 "DEFAULT 0, last_status TEXT NOT NULL DEFAULT 'never', consecutive_failures INTEGER NOT NULL DEFAULT 0, "
                 "last_summary_json TEXT NOT NULL DEFAULT '{}')")
    conn.execute("INSERT INTO job_state VALUES ('sync', 5, 65, 'error', 2, '{}')")
    conn.execute("INSERT INTO job_state VALUES ('gone', 5, 65, 'ok', 0, '{}')")
    conn.commit()
    conn.close()
    for _ in range(2):  # opening twice must not add the columns twice
        daemon = SchedulerDaemon(db)
    daemon.register(_job(["ok"]))
    daemon.retire_unregistered()
    row = _row(db, "sync")
    assert (row["consecutive_failures"], row["last_run_at"], row["interval_seconds"]) == (2, 5, 60.0)
    assert _row(db, "gone")["interval_seconds"] == 0
    # The previous daemon version can go on writing to the upgraded file.
    conn = sqlite3.connect(db)
    conn.execute("INSERT OR IGNORE INTO job_state (name, next_due_at) VALUES ('new', 0)")
    conn.close()


def test_results_carry_the_time_they_finished(tmp_path):
    daemon = SchedulerDaemon(tmp_path / "s.sqlite3")
    daemon.register(_job(["ok", RuntimeError("x")]))
    for _ in range(2):
        result = daemon.run_job("sync", force=True)
        assert datetime.fromisoformat(result["at"]).tzinfo is not None
        assert next(iter(result)) == "at"


def test_low_frequency_jobs_are_registered_and_read_only_where_promised(tmp_path, monkeypatch):
    monkeypatch.delenv("EVOLVING_PROFILE_PROCESS_MEMORY_PATH", raising=False)
    calls = {}
    monkeypatch.setattr(daemon_module, "_run_cmd", lambda cmd, **kw: calls.update({"cmd": cmd, **kw}) or {"status": "ok"})
    jobs = {job.name: job for job in build_production_jobs(tmp_path, bank_id="b")}
    store = str(tmp_path / "process-memory" / "records.json")
    jobs["process-journal-compact"].handler()
    assert calls["cmd"][1].endswith("process-journal.py") and calls["cmd"][2:] == ["compact", "--store", store]
    for name in ("scenario-hub-audit", "process-memory-audit"):
        assert jobs[name].interval_seconds == 7 * 86400
        jobs[name].handler()
        assert calls["cmd"][1].endswith(name + ".py") and calls["whole_json"] is True
    assert {jobs[n].lane for n in ("process-journal-compact", "scenario-hub-audit", "process-memory-audit")} == {"maintenance"}


def test_restore_drill_has_its_own_lane_and_time_to_clean_up(tmp_path, monkeypatch):
    calls = {}
    monkeypatch.setattr(daemon_module, "_run_cmd", lambda cmd, **kw: calls.update({"cmd": cmd, **kw}) or {"status": "postponed"})
    jobs = build_production_jobs(tmp_path, bank_id="b")
    drill = next(j for j in jobs if j.name == "restore-drill")
    assert [j.name for j in jobs if j.lane == drill.lane] == ["restore-drill"]
    assert drill.handler()["status"] == "postponed"
    assert calls["cmd"][1:] == [str(tmp_path / "bin" / "ep-restore-drill.py"), "--state-root", str(tmp_path), "--if-due"]
    # The script stops itself first: killed from outside it could not clean up.
    limit = int(next(x for x in (Path(__file__).parents[2] / "scripts/ep-restore-drill.py").read_text().splitlines()
                     if x.startswith("TIME_LIMIT_SECONDS")).split("=")[1].split("#")[0])
    assert calls["timeout"] >= limit + 600


def test_report_printed_over_many_lines_is_kept_as_the_summary():
    import sys

    code = f"print({json.dumps(json.dumps({'queries': 3, 'flagged': []}, indent=2))})"
    assert daemon_module._run_cmd([sys.executable, "-c", code], whole_json=True) == {
        "status": "ok", "output": {"queries": 3, "flagged": []}}
    assert "output" not in daemon_module._run_cmd([sys.executable, "-c", code])
