"""Health watch: background jobs, memory, rerank skips, capture gaps, event loop, and what may notify."""
import datetime as dt
import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("ep_health_watch", Path(__file__).with_name("ep-health-watch.py"))
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)

NOW = 1_800_000_000.0
HOUR = 3600


def ids(out):
    return [a["id"] for a in out["alerts"]]


def earlier(check, details, minutes=20):
    """The report of the previous run, `minutes` ago."""
    at = hw.now_utc() - dt.timedelta(minutes=minutes)
    return {"generated_at": at.isoformat(), "checks": {check: {"details": details}}}


# ------------------------------------------------------------------ v6 jobs
def job_db(tmp_path, rows, new_columns=True, wal=False):
    path = tmp_path / "jobs.sqlite3"
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    extra = ", consecutive_partials INTEGER NOT NULL DEFAULT 0, interval_seconds REAL NOT NULL DEFAULT 0" if new_columns else ""
    conn.execute("CREATE TABLE job_state (name TEXT, last_run_at REAL, next_due_at REAL, last_status TEXT, "
                 f"consecutive_failures INTEGER, last_summary_json TEXT{extra})")
    for row in rows:
        keys = ", ".join(row)
        conn.execute(f"INSERT INTO job_state ({keys}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    conn.commit()
    conn.close()
    return path


def job(name, age_h=0.1, interval=600.0, failures=0, partials=0, summary=None):
    last = NOW - age_h * HOUR
    return {"name": name, "last_run_at": last, "next_due_at": last + interval, "last_status": "ok", "consecutive_failures": failures,
            "last_summary_json": json.dumps(summary or {}), "consecutive_partials": partials, "interval_seconds": interval}


def test_failing_and_partial_jobs_alert_from_the_third_time(tmp_path):
    out = hw.check_v6_jobs(job_db(tmp_path, [
        job("a", failures=2), job("b", failures=3, summary={"error": "RuntimeError", "detail": "exit_1"}),
        job("c", partials=2), job("d", partials=3, summary={"status": "partial", "errors": ["codex:timeout"]})]), NOW)
    assert ids(out) == ["v6_jobs:failing:b", "v6_jobs:partial:d"]
    assert "exit_1" in out["alerts"][0]["message"] and "codex:timeout" in out["alerts"][1]["message"]


def test_overdue_needs_three_periods_and_at_least_two_hours(tmp_path):
    out = hw.check_v6_jobs(job_db(tmp_path, [
        job("short", age_h=1.9), job("short_late", age_h=2.1), job("daily", age_h=71, interval=86400),
        job("daily_late", age_h=73, interval=86400), job("fresh"), job("retired", age_h=900, interval=0)]), NOW)
    assert ids(out) == ["v6_jobs:overdue:daily_late", "v6_jobs:overdue:short_late"]


def test_most_jobs_overdue_is_one_critical_alert(tmp_path):
    out = hw.check_v6_jobs(job_db(tmp_path, [job(n, age_h=5) for n in "abc"] + [job("d")]), NOW)
    assert ids(out) == ["v6_jobs:scheduler_stopped"] and out["status"] == "critical"


def test_state_file_without_the_new_columns_still_works(tmp_path):
    rows = [{k: v for k, v in job(n, age_h=h).items() if k not in ("consecutive_partials", "interval_seconds")}
            for n, h in (("a", 0.1), ("b", 0.1), ("late", 3))]
    assert ids(hw.check_v6_jobs(job_db(tmp_path, rows, new_columns=False), NOW)) == ["v6_jobs:overdue:late"]


def test_closed_wal_database_is_read_without_creating_files(tmp_path):
    path = job_db(tmp_path, [job("a", failures=3)], wal=True)
    assert ids(hw.check_v6_jobs(path, NOW)) == ["v6_jobs:failing:a"]
    assert [p.name for p in tmp_path.iterdir()] == [path.name]


# ------------------------------------------------------------------ memory
def sysctl(level="1", total="14336.00M", used="13400.00M"):
    values = {"kern.memorystatus_vm_pressure_level": level, "vm.swapusage": f"total = {total}  used = {used}  free = 1.00M  (encrypted)"}
    return values.__getitem__


def test_full_swap_alerts_on_the_third_run_in_a_row():
    previous = {}
    for expected in ([], [], ["memory:pressure"]):
        out = hw.check_memory_pressure(previous, read=sysctl())
        assert ids(out) == expected
        previous = earlier("memory_pressure", out["details"])
    assert out["status"] == "warn"
    out = hw.check_memory_pressure(previous, read=sysctl(used="12500.00M"))  # 87%: still raised
    assert ids(out) == ["memory:pressure"]
    out = hw.check_memory_pressure(previous, read=sysctl(used="9000.00M"))
    assert out["details"]["runs_in_a_row"] == 0


def test_critical_pressure_is_critical_and_a_small_full_swap_is_normal():
    before = earlier("memory_pressure", {"runs_in_a_row": 2})
    assert hw.check_memory_pressure(before, read=sysctl("4", "1024.00M", "10.00M"))["status"] == "critical"
    assert hw.check_memory_pressure(before, read=sysctl("2", "1024.00M", "1000.00M"))["alerts"] == []


def test_a_manual_run_right_after_a_scheduled_one_does_not_count():
    just_now = earlier("memory_pressure", {"runs_in_a_row": 2}, minutes=1)
    out = hw.check_memory_pressure(just_now, read=sysctl())
    assert out["details"]["runs_in_a_row"] == 2 and out["alerts"] == []


# ------------------------------------------------------------------ logs
def log_file(tmp_path, lines, name="api.log"):
    path = tmp_path / name
    path.write_text("".join(f"{dt.datetime.fromtimestamp(NOW - age):%Y-%m-%d %H:%M:%S},123 - INFO - x - {text}\n" for age, text in lines))
    return path


def test_rerank_skip_rate_alerts_on_the_second_run(tmp_path):
    skipped, applied = "head rerank outcome=skipped reason=timeout seconds=1.5", "head rerank outcome=applied seconds=0.8"
    old = [(2 * HOUR, skipped)] * 50
    log = log_file(tmp_path, old + [(100, applied)] * 9 + [(90, skipped)] * 11)
    first = hw.check_rerank({}, log, NOW)
    assert first["alerts"] == [] and first["details"]["attempts_1h"] == 20 and first["details"]["skipped_1h"] == {"timeout": 11}
    assert ids(hw.check_rerank(earlier("rerank", first["details"]), log, NOW)) == ["rerank:skip_rate"]
    few = log_file(tmp_path, [(90, skipped)] * 19, "few.log")
    assert hw.check_rerank(earlier("rerank", first["details"]), few, NOW)["alerts"] == []


def test_event_loop_counts_only_the_last_hour(tmp_path):
    text = "EVENT LOOP BLOCKED for >= 1.00s"
    api = log_file(tmp_path, [(2 * HOUR, text)] * 30 + [(60, text)] * 19, "a.log")
    worker = log_file(tmp_path, [(60, text)] * 20, "w.log")
    out = hw.check_event_loop({"api": api, "worker": worker, "gone": tmp_path / "none.log"}, NOW)
    assert ids(out) == ["event_loop:blocked:worker"] and out["details"]["blocked_1h"] == {"api": 19, "worker": 20, "gone": 0}


def test_log_scan_reads_back_far_enough(tmp_path):
    filler = "y" * 1000
    log = log_file(tmp_path, [(HOUR - 60, "needle")] + [(1800, filler)] * 5000)
    assert log.stat().st_size > 4 * 1024 * 1024
    assert len(hw.recent_log_lines(log, b"needle", now=NOW)) == 1


# ------------------------------------------------------------------ capture
def transcript(home, age_h):
    path = home / ".codex" / "sessions" / "2027" / "r.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    os.utime(path, (NOW - age_h * HOUR,) * 2)


def capture(home, tmp_path, ledger_age_h, previous=None, now=NOW, report=None):
    return hw.check_host_capture(None, previous or {}, home=home, report=report or tmp_path / "none.json",
                                 latest={"codex": NOW - ledger_age_h * HOUR}, now=now)


def test_capture_gap_alerts_only_after_it_lasted_two_hours(tmp_path):
    transcript(tmp_path, 0)
    first = capture(tmp_path, tmp_path, 10)  # back at work after a pause: the hourly sync has not run yet
    assert first["alerts"] == [] and first["details"]["hosts"]["codex"]["behind_since"] == int(NOW)
    later = capture(tmp_path, tmp_path, 10, earlier("host_capture", first["details"]), NOW + 2 * HOUR)
    assert ids(later) == ["host_capture:behind:codex"]
    synced = capture(tmp_path, tmp_path, 0.5, earlier("host_capture", first["details"]), NOW + 2 * HOUR)
    assert synced["alerts"] == [] and "behind_since" not in synced["details"]["hosts"]["codex"]


def test_unused_host_is_not_a_gap(tmp_path):
    transcript(tmp_path, 24 * 8)
    assert capture(tmp_path, tmp_path, 24 * 30)["details"]["hosts"] == {}


def test_attention_of_the_capture_check_is_raised(tmp_path):
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"status": "attention", "hosts": [
        {"host": "codex", "status": "attention", "findings": {"untrusted_hooks": ["stop"], "mcp_missing": "x"}},
        {"host": "other", "status": "ok", "findings": {}}]}))
    out = capture(tmp_path, tmp_path, 0, report=report)
    assert ids(out) == ["host_capture:attention:codex"] and "mcp_missing, untrusted_hooks" in out["alerts"][0]["message"]


# ------------------------------------------------------------------ notification and atomic writes
def test_growth_trends_never_change_what_notifies():
    growth = hw.alert("storage:audit:fast_growth", "warn", "grows")
    real = hw.alert("storage:audit:over_budget", "warn", "over")
    assert hw.notification_view([growth]) == hw.notification_view([])
    assert hw.notification_view([growth, real]) == hw.notification_view([real])
    assert hw.notification_view([real])[1] == "warn"


def test_atomic_write_ignores_another_runs_temporary_file(tmp_path):
    target = tmp_path / "health.json"
    (tmp_path / "health.json.tmp").write_text("half written by another run")
    hw.write_atomic(target, "new")
    assert target.read_text() == "new" and target.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["health.json", "health.json.tmp"]


def test_failed_atomic_write_leaves_no_file_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(hw.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("no")))
    with pytest.raises(OSError):
        hw.write_atomic(tmp_path / "x.json", "new")
    assert list(tmp_path.iterdir()) == []


def test_full_run_notifies_once_and_growth_stays_in_the_console(tmp_path, monkeypatch):
    sent = []
    growth = hw.result("warn", [hw.alert("storage:audit:fast_growth", "warn", "grows")])
    checks = [n for n in dir(hw) if n.startswith("check_")]
    for name in checks:
        monkeypatch.setattr(hw, name, lambda *a, **k: hw.result())
    monkeypatch.setattr(hw, "db_env", lambda: {})
    monkeypatch.setattr(hw, "OUT", tmp_path / "out.json")
    monkeypatch.setattr(hw, "LOG", tmp_path / "log" / "h.log")
    monkeypatch.setattr(hw, "notify", lambda title, message: sent.append(message))
    monkeypatch.setattr(sys, "argv", ["ep-health-watch.py"])
    monkeypatch.setattr(hw, "check_storage_budget", lambda env: growth)
    hw.main()
    assert sent == [] and json.loads((tmp_path / "out.json").read_text())["alerts"][0]["id"] == "storage:audit:fast_growth"
    monkeypatch.setattr(hw, "check_v6_jobs", lambda: hw.result("warn", [hw.alert("v6_jobs:failing:a", "warn", "a failed")]))
    hw.main()
    monkeypatch.setattr(hw, "check_storage_budget", lambda env: hw.result())  # growth leaves the set: no new message
    hw.main()
    assert sent == ["定时任务连续失败或停了"]


def test_many_quarantined_items_use_a_known_level(tmp_path, monkeypatch):
    """The level used to be "error", which worst() cannot compare: the whole health run crashed."""
    (tmp_path / "retention").mkdir()
    (tmp_path / "retention" / "worker-state.json").write_text(json.dumps({"quarantined_items": 60}))
    monkeypatch.setattr(hw, "EP", tmp_path)
    out = hw.check_retention_queue()
    assert hw.worst(out["alerts"] + [hw.alert("x", "warn", "")]) == "critical"


def test_a_queue_that_stopped_moving_is_reported(tmp_path, monkeypatch):
    """A batch that never finishes holds every host's memories, while the worker keeps saying "processing"."""
    (tmp_path / "retention").mkdir()
    (tmp_path / "retention" / "worker-state.json").write_text(json.dumps({"status": "processing"}))
    queue = tmp_path / "codex" / "state" / "retention-queue.json"
    queue.parent.mkdir(parents=True)
    monkeypatch.setattr(hw, "EP", tmp_path)
    at = lambda minutes: (hw.dt.datetime.now(hw.dt.timezone.utc) - hw.dt.timedelta(minutes=minutes)).isoformat()
    held = {"captured_at": at(90000), "retention_origin_hold": "legacy_raw_audit_parent"}
    queue.write_text(json.dumps({"items": [held, {"captured_at": at(20)}]}))
    assert hw.check_retention_queue()["alerts"] == []
    queue.write_text(json.dumps({"items": [held, {"captured_at": at(200), "operation_id": "gone"}]}))
    assert [a["id"] if "id" in a else a for a in hw.check_retention_queue()["alerts"]]
    assert hw.check_retention_queue()["status"] == "warn"


# ------------------------------------------------------------------ backup coverage and preference delivery
def test_backup_warns_about_uncovered_state_and_an_unproven_offsite_copy(tmp_path, monkeypatch):
    import ep7_state_paths
    monkeypatch.setattr(hw, "EP", tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "backup-run-receipts.jsonl").write_text(
        json.dumps({"status": "completed", "at": hw.now_utc().isoformat()}) + "\n")
    monkeypatch.setattr(ep7_state_paths, "uncovered", lambda root: [])
    assert ids(hw.check_backup()) == []
    (tmp_path / "runtime").mkdir()
    (tmp_path / "runtime" / "wps-cloud-upload-receipt.json").write_text(json.dumps({"automaticUploadProven": False}))
    monkeypatch.setattr(ep7_state_paths, "uncovered", lambda root: ["process-memory/new.jsonl"])
    assert ids(hw.check_backup()) == ["backup:uncovered", "backup:offsite_unproven"]


def test_an_active_preference_without_audit_is_reported(tmp_path):
    path = tmp_path / "g.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE unit_revisions (unit_id TEXT, revision TEXT, active INTEGER)")
        db.execute("CREATE TABLE unit_audits (unit_id TEXT, revision TEXT)")
        db.execute("INSERT INTO unit_revisions VALUES ('a','1',1),('b','1',0)")
    assert ids(hw.check_preference_delivery(path)) == ["preferences:unaudited"]
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO unit_audits VALUES ('a','1')")
    assert ids(hw.check_preference_delivery(path)) == []


def test_cut_injections_are_reported(tmp_path):
    summary = {"output": {"expected": 9, "states": {"完整": 7, "被截": 1, "未到": 1}}}
    assert ids(hw.check_v6_jobs(job_db(tmp_path, [job("injection-delivery", summary=summary)]), NOW)) == ["v6_jobs:injection_lost"]
    summary["output"]["states"] = {"完整": 9, "被截": 0, "未到": 0}
    tmp_path = tmp_path / "next"
    tmp_path.mkdir()
    assert ids(hw.check_v6_jobs(job_db(tmp_path, [job("injection-delivery", summary=summary)]), NOW)) == []


def test_api_log_that_stopped_is_reported_only_while_the_probe_runs(tmp_path):
    import os
    log, probe = tmp_path / "api.log", tmp_path / "probe.json"
    log.write_text("x"), probe.write_text("{}")
    os.utime(log, (NOW - 7200, NOW - 7200)), os.utime(probe, (NOW - 60, NOW - 60))
    assert ids(hw.check_api_log(log, probe, NOW)) == ["api_log:silent"]
    os.utime(log, (NOW - 600, NOW - 600))
    assert ids(hw.check_api_log(log, probe, NOW)) == []
    os.utime(log, (NOW - 7200, NOW - 7200)), os.utime(probe, (NOW - 7200, NOW - 7200))
    assert ids(hw.check_api_log(log, probe, NOW)) == []


# ------------------------------------------------------------------ services and notifications
class _Answer:
    def __enter__(self): return self
    def __exit__(self, *_): return False
    def read(self, _n): return b"{"


def test_silent_service_alerts_from_the_second_run():
    def opener(url):
        if "worker" in url:
            raise ConnectionRefusedError()
        return _Answer()
    urls = {"api": "http://x/api", "worker": "http://x/worker"}
    first = hw.check_services({}, urls, opener)
    assert ids(first) == [] and first["details"]["down"] == {"worker": 1}
    second = hw.check_services(earlier("services", first["details"]), urls, opener)
    assert ids(second) == ["services:down:worker"] and second["status"] == "critical"
    assert ids(hw.check_services(earlier("services", first["details"], minutes=1), urls, opener)) == []
    assert hw.check_services(earlier("services", second["details"]), urls, lambda _u: _Answer())["details"]["down"] == {}


def test_notification_timeout_is_reported_not_raised(monkeypatch):
    def slow(*_a, **_k):
        raise hw.subprocess.TimeoutExpired("osascript", 15)
    monkeypatch.setattr(hw.subprocess, "run", slow)
    assert hw.notify("t", "m") is False


def test_run_with_a_failed_notification_is_saved_and_notifies_again(tmp_path, monkeypatch):
    for name in [n for n in dir(hw) if n.startswith("check_")]:
        monkeypatch.setattr(hw, name, lambda *_a, **_k: hw.result())
    monkeypatch.setattr(hw, "check_backup", lambda: hw.result("critical", [hw.alert("backup:stale", "critical", "x")]))
    monkeypatch.setattr(hw, "db_env", lambda: {})
    monkeypatch.setattr(hw, "OUT", tmp_path / "out.json")
    monkeypatch.setattr(hw, "LOG", tmp_path / "log.txt")
    monkeypatch.setattr(sys, "argv", ["ep-health-watch.py"])
    sent = []
    monkeypatch.setattr(hw, "notify", lambda *a: bool(sent.append(a)) or len(sent) > 1)
    states = []
    for _ in range(3):
        assert hw.main() == 0
        states.append(json.loads((tmp_path / "out.json").read_text())["notification"]["notified_this_run"])
    assert states == [False, True, False] and len(sent) == 2
