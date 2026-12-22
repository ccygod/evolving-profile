"""The scheduler and the events sync after an outage: a full disk, a clock set back, days without a successful sync."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import v6.daemon as daemon
from v6.daemon import ScheduledJob, SchedulerDaemon


def _job(runs):
    return ScheduledJob(name="paid", interval_seconds=600, handler=lambda: runs.append(1) or {"status": "ok"})


def test_unwritable_state_does_not_repeat_the_job_every_tick(tmp_path, monkeypatch):
    now, runs = [1000.0], []
    d = SchedulerDaemon(tmp_path / "s.sqlite3", clock=lambda: now[0])
    d.register(_job(runs))
    real = d._connect

    class Full:
        def __init__(self, conn): self.conn = conn
        def execute(self, sql, *a):
            if sql.lstrip().startswith("UPDATE"):
                raise sqlite3.OperationalError("database or disk is full")
            return self.conn.execute(sql, *a)
        def commit(self): self.conn.commit()

    from contextlib import contextmanager

    @contextmanager
    def full():
        with real() as conn:
            yield Full(conn)

    monkeypatch.setattr(d, "_connect", full)
    for _ in range(5):
        d.tick()
        now[0] += 5
    assert len(runs) == 1
    monkeypatch.setattr(d, "_connect", real)
    now[0] += 600
    d.tick(); d.tick()
    assert len(runs) == 2


def test_clock_set_back_does_not_stop_a_job(tmp_path):
    now, runs = [10_000_000.0], []
    d = SchedulerDaemon(tmp_path / "s.sqlite3", clock=lambda: now[0])
    d.register(_job(runs))
    d.tick()
    now[0] -= 30 * 86400
    d.tick(); d.tick()
    assert len(runs) == 2


def _sync(tmp_path, monkeypatch, fail=()):
    ev = tmp_path / "events"
    ev.mkdir(exist_ok=True)
    for name in ("replay.py", "ledger.py", "entity_state.py", "summarize.py"):
        (ev / name).write_text("")
    seen = {}

    def run(cmd, **kw):
        name = cmd[cmd.index("--adapter") + 1] if "--adapter" in cmd else Path(cmd[1]).name
        seen[name] = (cmd[cmd.index("--since") + 1] if "--since" in cmd else None, kw["timeout"])
        if name in fail:
            raise RuntimeError(fail[name])
        return {"status": "ok"}

    monkeypatch.setattr(daemon, "_run_cmd", run)
    monkeypatch.setattr(daemon, "_code_dir", lambda root, name, legacy: ev)
    return daemon._run_events_sync_py("python", tmp_path), seen


def _day(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


def test_events_window_reaches_back_over_an_outage(tmp_path, monkeypatch):
    marks = tmp_path / "state" / "events-sync-marks.json"
    out, seen = _sync(tmp_path, monkeypatch)
    assert out["status"] == "ok" and {s for s, _ in seen.values()} == {_day(3), None}
    old = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    marks.write_text(json.dumps({**json.loads(marks.read_text()), "codex": old}))
    out, seen = _sync(tmp_path, monkeypatch, fail={"codex": "exit_1:database down"})
    assert out["status"] == "partial"
    assert seen["codex"][0] == _day(11) and seen["codex"][1] > 300
    assert seen["trae"] == (_day(3), 300)
    assert seen["ledger.py"][0] == seen["summarize.py"][0] == _day(11)
    out, seen = _sync(tmp_path, monkeypatch)              # still owed after the failure
    assert seen["codex"][0] == _day(11)
    out, seen = _sync(tmp_path, monkeypatch)              # paid: back to the short window
    assert seen["codex"][0] == _day(3)


def test_one_bad_file_does_not_keep_the_window_open(tmp_path, monkeypatch):
    marks = tmp_path / "state" / "events-sync-marks.json"
    marks.parent.mkdir()
    marks.write_text(json.dumps({"codex": (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()}))
    _, seen = _sync(tmp_path, monkeypatch, fail={"codex": "exit_3:{} | "})
    assert seen["codex"][0] == _day(daemon.EVENTS_MAX_WINDOW_DAYS)
    _, seen = _sync(tmp_path, monkeypatch)
    assert seen["codex"][0] == _day(3)
