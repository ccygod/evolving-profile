"""Scheduler lanes and state-connection hygiene for the v6 daemon."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from v6.daemon import MAIN_LANE, ScheduledJob, SchedulerDaemon, build_production_jobs


def _open_fds_to(path: Path) -> int:
    count = 0
    for fd in os.listdir("/dev/fd"):
        try:
            if os.path.realpath(f"/dev/fd/{fd}").startswith(str(path)):
                count += 1
        except OSError:
            continue
    return count


def test_long_lane_job_does_not_block_short_main_jobs(tmp_path):
    release = threading.Event()
    started = threading.Event()
    short_runs: list[float] = []

    def long_job():
        started.set()
        assert release.wait(10)
        return {"status": "ok"}

    def short_job():
        short_runs.append(time.monotonic())
        return {"status": "idle"}

    daemon = SchedulerDaemon(tmp_path / "s.sqlite3")
    daemon.register(ScheduledJob("topic-semantics", 600.0, long_job, lane="semantics"))
    daemon.register(ScheduledJob("retention-worker", 0.0, short_job))
    try:
        first = daemon.tick()
        assert started.wait(5)
        assert [r["job"] for r in first] == ["retention-worker"]
        # While the long job holds its lane, the short job keeps its interval.
        for _ in range(5):
            out = daemon.tick()
            assert [r["job"] for r in out] == ["retention-worker"]
        assert len(short_runs) == 6
        # A second thread is never started for a lane that is still busy.
        assert daemon.lane_status() == {"semantics": True}
        assert sum(t.name == "lane-semantics" for t in threading.enumerate()) == 1
    finally:
        release.set()
        daemon.join_lanes(timeout=5)
    # The finished lane job reports on the next tick.
    done = [r for r in daemon.tick() if r["job"] == "topic-semantics"]
    assert done and done[0]["status"] == "ok" and done[0]["lane"] == "semantics"


def test_lane_runs_its_due_jobs_serially_and_never_overlaps_one_job(tmp_path):
    active = {"n": 0, "max": 0}
    lock = threading.Lock()

    def job():
        with lock:
            active["n"] += 1
            active["max"] = max(active["max"], active["n"])
        time.sleep(0.05)
        with lock:
            active["n"] -= 1
        return {"status": "ok"}

    daemon = SchedulerDaemon(tmp_path / "s.sqlite3")
    daemon.register(ScheduledJob("guidance-worker", 300.0, job, lane="catalog"))
    daemon.register(ScheduledJob("topic-catalog", 300.0, job, lane="catalog"))
    for _ in range(4):
        daemon.tick()
    daemon.join_lanes(timeout=5)
    results = daemon.tick()
    assert sorted(r["job"] for r in results) == ["guidance-worker", "topic-catalog"]
    assert active["max"] == 1


def test_state_connections_are_closed(tmp_path):
    db = tmp_path / "s.sqlite3"
    daemon = SchedulerDaemon(db)
    daemon.register(ScheduledJob("retention-worker", 0.0, lambda: {"status": "idle"}))
    daemon.register(ScheduledJob("bg", 0.0, lambda: {"status": "ok"}, lane="bg"))
    for _ in range(200):
        daemon.tick()
        daemon.join_lanes(timeout=5)
        daemon.status_snapshot()
    # The resident daemon reached its 256-descriptor limit in hours when sqlite
    # connections were only committed, not closed.
    assert _open_fds_to(db) == 0


def test_production_jobs_keep_only_the_retention_dispatcher_inline(tmp_path):
    jobs = {j.name: j for j in build_production_jobs(tmp_path, bank_id="bank")}
    assert [n for n, j in jobs.items() if j.lane == MAIN_LANE] == ["retention-worker"]
    assert jobs["topic-semantics"].lane != jobs["topic-catalog"].lane
    assert jobs["context-worker"].lane not in {jobs["topic-semantics"].lane, jobs["events-sync"].lane}
    assert jobs["ledger-bank-bridge"].lane != jobs["events-sync"].lane
    assert jobs["transcript-fidelity"].lane not in (MAIN_LANE, jobs["context-worker"].lane)


def test_code_trees_fall_back_to_the_code_root_when_the_data_root_has_no_copy(tmp_path, monkeypatch):
    from v6 import daemon as d
    code = tmp_path / "code"
    for name in ("host-adapter", "guidance", "events"):
        (code / name).mkdir(parents=True)
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("EP_CODE_ROOT", str(code))
    assert d._code_dir(data, "host-adapter", data / "runtime" / "host-adapter") == code / "host-adapter"
    assert d._code_dir(data, "events", data / "events") == code / "events"
    # an existing legacy copy under the data root keeps being used
    (data / "runtime" / "host-adapter").mkdir(parents=True)
    assert d._code_dir(data, "host-adapter", data / "runtime" / "host-adapter") == data / "runtime" / "host-adapter"
    jobs = {j.name for j in d.build_production_jobs(data)}
    assert "context-worker" in jobs
