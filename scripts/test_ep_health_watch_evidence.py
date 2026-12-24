"""Steps that report "ok" and achieve nothing are found from their own history, in one alert."""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from v6 import job_evidence as je  # noqa: E402
from v6.daemon import ScheduledJob, SchedulerDaemon  # noqa: E402

spec = importlib.util.spec_from_file_location("ep_health_watch_evidence", Path(__file__).with_name("ep-health-watch.py"))
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)
DAY, T0 = 86400.0, 1_797_984_000.0  # midnight UTC


def _days(pattern, tries=10):
    """'+' a day with results, '-' a day with input and none, '.' a day without input."""
    days = {}
    for i, c in enumerate(pattern):
        for k in range(tries if c != "." else 0):
            hw.add_try(days, T0 + i * DAY + k * DAY / tries, 1, c == "+")
    return days


def test_a_step_is_measured_against_its_own_record():
    assert hw.dry_spell(_days("++++++++++--"))["last_result_day"]
    assert hw.dry_spell(_days("++++++++++-")) is None
    assert hw.dry_spell(_days("+----+----+----")) is None  # it usually takes days
    assert hw.dry_spell(_days("++++++++++..")) is None  # nothing came in


def test_a_step_that_never_worked():
    assert hw.dry_spell(_days("--")) is None  # new
    assert hw.dry_spell(_days("---"))["tries"] == 30
    assert hw.dry_spell(_days("---", tries=1)) is None
    assert hw.dry_spell(_days("-----", tries=1), interval=DAY)
    assert hw.dry_spell(_days("---"), trial_days=7) is None


def _scheduler(tmp_path, jobs, days):
    now = [T0]
    d = SchedulerDaemon(tmp_path / "jobs.sqlite3", clock=lambda: now[0])
    for job in jobs:
        d.register(job)
    for _ in range(days):
        for job in jobs:
            if job.handler:
                d.run_job(job.name, force=True)
        now[0] += DAY
    return now[0]


def _check(tmp_path, monkeypatch, now, registry=()):
    monkeypatch.setattr(hw, "EP", tmp_path)
    monkeypatch.setattr(hw, "AUDIT", tmp_path / "audit")
    (tmp_path / "reg.json").write_text(json.dumps({"mechanisms": list(registry)}))
    return hw.check_effect_evidence(None, state=tmp_path / "state.json", jobs_db=tmp_path / "jobs.sqlite3",
                                    registry_path=tmp_path / "reg.json", now=now)


def test_jobs_are_sorted_into_no_result_never_ran_and_cannot_tell(tmp_path, monkeypatch):
    reads = je.Reads(("in",), ("out",))
    now = _scheduler(tmp_path, [
        ScheduledJob("dry", DAY, lambda: {"in": 5, "out": 0}, reads=reads),
        ScheduledJob("fine", DAY, lambda: {"in": 5, "out": 1}, reads=reads),
        ScheduledJob("no_input", DAY, lambda: {"in": 0, "out": 0}, reads=reads),
        ScheduledJob("clean", DAY, lambda: {"in": 5, "out": 0}, reads=je.Reads(("in",), ("out",), zero_ok="clean")),
        ScheduledJob("mute", DAY, lambda: {}, reads=reads),
        ScheduledJob("declines", DAY, lambda: {"status": "skipped"}, reads=reads),
        ScheduledJob("sleeper", DAY, lambda: {"status": "idle"}, reads=je.Reads(due_days=2, unclear="verdict")),
        ScheduledJob("unstarted", DAY, None, reads=reads),
    ], days=7)
    res = _check(tmp_path, monkeypatch, now)
    assert set(res["details"]["no_result"]) == {"dry"}
    assert set(res["details"]["never_ran"]) == {"declines", "sleeper", "unstarted"}
    assert "mute" in res["details"]["cannot_tell"] and "fine" not in res["details"]["cannot_tell"]
    assert [a["id"] for a in res["alerts"]] == ["effect_evidence"]  # one, however many steps


def test_a_state_file_from_an_older_scheduler_is_no_error(tmp_path, monkeypatch):
    import sqlite3
    with sqlite3.connect(tmp_path / "jobs.sqlite3") as db:
        db.execute("CREATE TABLE job_state (name TEXT, last_run_at REAL, interval_seconds REAL)")
        db.execute("INSERT INTO job_state VALUES ('j', 1, 60)")
    assert _check(tmp_path, monkeypatch, T0)["alerts"] == []


def _iso(t):
    return hw.dt.datetime.fromtimestamp(t, hw.dt.timezone.utc).isoformat()


def test_step_logs_and_history_that_outlives_the_log(tmp_path, monkeypatch):
    log = tmp_path / "proactive" / "decisions.jsonl"
    log.parent.mkdir()

    def write(first, last):
        log.write_text("".join(json.dumps({"at": _iso(T0 + d * DAY + k * 3600), "n_candidates": 0}) + "\n"
                               for d in range(first, last) for k in range(20)))
    write(0, 2)
    assert not _check(tmp_path, monkeypatch, T0 + 2 * DAY)["alerts"]
    write(2, 3)  # rotated: the first two days are only in the state file
    res = _check(tmp_path, monkeypatch, T0 + 3 * DAY)
    assert res["details"]["no_result"]["proactive_four_tier"]["tries"] == 60


def test_mechanisms_only_those_meant_to_change_something(tmp_path, monkeypatch):
    fires = tmp_path / "audit" / "mechanism-fires"
    fires.mkdir(parents=True)
    ids = {"idea": {"kind": "product_feature"}, "limit": {"kind": "resource_limit"},
           "guard": {"kind": "model_workaround", "evidence": {"zero_ok": "a guard"}},
           "asleep": {"kind": "product_feature", "fire_point": {"wired": True}, "switch": {"key": "EP_X"}}}
    for d in range(16):
        at = T0 + d * DAY + 43200
        (fires / f"{_iso(at)[:10]}.jsonl").write_text(json.dumps({"at": _iso(at), "fires": {i: [0, 9, 0] for i in ("idea", "limit", "guard")}}) + "\n")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "switches.env").write_text("# note\nEP_X=1\n")
    res = _check(tmp_path, monkeypatch, T0 + 16 * DAY, [{"id": i, **m} for i, m in ids.items()])
    assert set(res["details"]["no_result"]) == {"mechanism idea"} and set(res["details"]["never_ran"]) == {"mechanism asleep"}


def test_each_step_is_mentioned_once_and_never_sets_the_overall_status():
    a = [hw.alert("effect_evidence", "warn", "x")]
    assert hw.notification_view(a)[:2] == ([], "ok")
    check = {"details": {"no_result": {"a": {}}, "never_ran": {"b": ""}}}
    message, told = hw.evidence_news(check, {}, T0)
    assert "a, b" in message
    assert hw.evidence_news(check, told, T0 + 5 * DAY)[0] is None
    check["details"]["no_result"]["c"] = {}
    assert hw.evidence_news(check, told, T0 + 3600)[0] is None  # at most one message a day
    assert "c" in hw.evidence_news(check, told, T0 + 2 * DAY)[0]


def test_steps_already_reported_as_failing_are_not_repeated(tmp_path, monkeypatch):
    (tmp_path / "audit").mkdir()
    (tmp_path / "audit" / "feature-outcomes.jsonl").write_text("".join(
        json.dumps({"at": _iso(T0 + i * 7200), "feature": "f", "ok": False}) + "\n" for i in range(48)))
    monkeypatch.setattr(hw, "EP", tmp_path)
    monkeypatch.setattr(hw, "AUDIT", tmp_path / "audit")
    kw = dict(state=tmp_path / "s.json", jobs_db=tmp_path / "none", registry_path=tmp_path / "none.json", now=T0 + 4 * DAY)
    assert hw.check_effect_evidence(None, **kw)["alerts"] and not hw.check_effect_evidence(None, already={"f"}, **kw)["alerts"]


def test_a_notification_is_in_chinese_and_names_every_check_once():
    source = Path(hw.__file__).read_text(encoding="utf-8")
    import re
    named = set(re.findall(r'^    checks\["(\w+)"\]', source, re.M))
    assert named and named <= set(hw.IN_WORDS)
    alerts = [{"id": "disk:audit_size", "level": "warn"}, {"id": "disk:file", "level": "warn"}, {"id": "service:api", "level": "critical"}]
    checks = {"audit_disk": {"alerts": alerts[:2]}, "services": {"alerts": alerts[2:]}}
    assert hw.in_words(checks, alerts) == "有服务没有响应；运行记录占空间太多"
