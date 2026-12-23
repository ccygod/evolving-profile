"""The restore drill: it can only touch its own server, cleans up after itself, and a bad backup fails it."""
import datetime as dt
import gzip
import hashlib
import importlib.util
import io
import json
import os
import plistlib
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


m = load("ep_restore_drill", "ep-restore-drill.py")
STAMP = "20260102-030000"


def make_set(root, body=b"dump", stamp=STAMP, extra=()):
    daily = root / "daily"
    daily.mkdir(parents=True, exist_ok=True)
    parts = {f"evolving-profile-db-{stamp}.dump": body, **dict(extra)}
    for name, data in parts.items():
        (daily / name).write_bytes(data)
    (daily / f"SHA256SUMS-{stamp}").write_text("".join(f"{hashlib.sha256(d).hexdigest()}  {n}\n" for n, d in parts.items()))
    (daily / f"evolving-profile-complete-{stamp}.ok").write_text("ok")


# ---------------------------------------------------------------- never the live server
@pytest.fixture
def scratch_facts(tmp_path):
    work = m.make_work(tmp_path)
    (work / "pgdata").mkdir()
    seen = {"port": 50001, "data_directory": str(work / "pgdata"), "database": m.SCRATCH_DB}
    return seen, {"port": 50001, "work": work, "live_port": 15432, "server_pid": 7, "child_pid": 7}


def test_only_our_own_server_is_accepted(scratch_facts):
    seen, args = scratch_facts
    m.assert_scratch(seen, **args)


@pytest.mark.parametrize("seen_change, args_change, named", [
    ({"port": 15432}, {"port": 15432}, "port"),
    ({"port": 15999}, {"port": 15999, "live_port": 15999}, "port"),
    ({"port": 5432}, {}, "port"),
    ({"data_directory": "/somewhere/runtime/postgres/data"}, {}, "data directory"),
    ({"database": m.LIVE_DB}, {}, "database name"),
    ({}, {"server_pid": 8}, "server process"),
    ({}, {"child_pid": None}, "server process"),
])
def test_any_other_server_is_refused(scratch_facts, seen_change, args_change, named):
    seen, args = scratch_facts
    with pytest.raises(RuntimeError, match=named):
        m.assert_scratch({**seen, **seen_change}, **{**args, **args_change})


def test_a_data_directory_without_our_marker_is_refused(scratch_facts):
    seen, args = scratch_facts
    (args["work"] / m.MARKER).unlink()
    with pytest.raises(RuntimeError, match="data directory"):
        m.assert_scratch(seen, **args)


def test_the_free_port_avoids_the_live_one(monkeypatch):
    offered = iter([15432, 15999, 50002])

    class Sock:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def bind(self, address): assert address == ("127.0.0.1", 0)
        def getsockname(self): return ("127.0.0.1", next(offered))

    monkeypatch.setattr(m.socket, "socket", Sock)
    assert m.free_port({15432, 15999}) == 50002


def test_inherited_connection_settings_are_dropped(monkeypatch, tmp_path):
    for name, value in {"PGHOST": "elsewhere", "PGPORT": "15432", "PGSERVICE": "live", "PGDATABASE": "evolving_profile"}.items():
        monkeypatch.setenv(name, value)
    env = m.Scratch(tmp_path, tmp_path, 15432).env
    assert env["PGHOST"] == "127.0.0.1" and env["PGPORT"] != "15432" and env["PGDATABASE"] == m.SCRATCH_DB
    assert "PGSERVICE" not in env


def test_live_session_is_read_only_and_checked(monkeypatch, tmp_path):
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles/evolving-profile-api.env").write_text(
        "EVOLVING_PROFILE_API_DATABASE_URL='postgresql://u:p%40w@127.0.0.1:15432/evolving_profile'\n")
    env = m.live_env(tmp_path)
    assert "default_transaction_read_only=on" in env["PGOPTIONS"] and env["PGPASSWORD"] == "p@w"
    row = {"name": m.LIVE_DB, "read_only": "off", "bytes": 1, "started": "x"}
    monkeypatch.setattr(m.Db, "rows", lambda self, q, **v: [row])
    with pytest.raises(m.NotRun, match="read-only"):
        m.open_live(tmp_path / "psql", tmp_path)
    row["read_only"] = "on"
    assert m.open_live(tmp_path / "psql", tmp_path)[1]["bytes"] == 1


# ---------------------------------------------------------------- cleaning up
def test_only_directories_this_script_made_are_deleted(tmp_path):
    work = m.make_work(tmp_path)
    (work / "a/b").mkdir(parents=True)
    (work / "a/b/f").write_text("x")
    outside = tmp_path / "keep"
    outside.mkdir()
    (outside / "f").write_text("x")
    (work / "link").symlink_to(outside)
    assert m.remove_work(work) and not work.exists() and (outside / "f").exists()

    unmarked = tmp_path / (m.PREFIX + "unmarked")
    unmarked.mkdir()
    (outside / m.MARKER).write_text("1")
    for path in (unmarked, outside):
        with pytest.raises(RuntimeError, match="refusing"):
            m.remove_work(path)
        assert path.exists()


def test_leftovers_of_a_killed_run_are_removed_and_strangers_are_not_signalled(tmp_path, monkeypatch):
    old = m.make_work(tmp_path)
    (old / "pgdata").mkdir()
    (old / "pgdata/postmaster.pid").write_text(f"{os.getpid()}\n")  # the pid now belongs to somebody else
    monkeypatch.setattr(m.os, "kill", lambda *a: pytest.fail("signalled a process that is not the leftover server"))
    foreign = tmp_path / (m.PREFIX + "foreign")
    foreign.mkdir()
    assert m.sweep(tmp_path) == 1 and not old.exists() and foreign.exists()


def test_the_key_file_is_private_and_gone_afterwards(tmp_path, monkeypatch):
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, b"secret\n", b""))
    with pytest.raises(ZeroDivisionError), m.backup_key(tmp_path) as key:
        assert key.stat().st_mode & 0o777 == 0o600 and key.read_bytes() == b"secret\n"
        1 / 0
    assert list(tmp_path.iterdir()) == []
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 36, b"", b""))
    with pytest.raises(m.NotRun), m.backup_key(tmp_path):
        pass


# ---------------------------------------------------------------- the whole drill, with the databases faked
class FakeLive:
    env = {"PGPORT": "15432"}

    def rows(self, query, **variables):
        return [{"started": "t0"}]


class FakeScratch:
    def __init__(self, bin_dir, work, live_port):
        self.data, self.db, self.stopped = work / "pgdata", None, 0

    def start(self): self.data.mkdir()
    def check(self): pass

    def stop(self):
        self.stopped += 1
        return True


@pytest.fixture
def world(tmp_path, monkeypatch):
    state, temp = tmp_path / "state", tmp_path / "tmp"
    temp.mkdir()
    manifest = json.dumps({"component_snapshots": {"postgresql": {"started_at": "2026-01-02T03:00:00+00:00"}}}).encode()
    make_set(state / "backups/managed", extra={f"evolving-profile-config-{STAMP}.data-manifest.json": manifest}.items())
    monkeypatch.setattr(m, "pg_bin_dir", lambda: tmp_path)
    monkeypatch.setattr(m, "open_live", lambda psql, root: (FakeLive(), {"bytes": 1, "started": "t0"}))
    monkeypatch.setattr(m, "Scratch", FakeScratch)
    monkeypatch.setattr(m, "backup_key", lambda work: __import__("contextlib").nullcontext(work / "key"))
    for name in ("restore_database", "restore_sequences", "check_counts", "check_objects", "check_sample", "check_search", "check_capture", "check_sidecars", "check_kit"):
        monkeypatch.setattr(m, name, lambda *a: {"n": 1})
    return state, temp, state / "control-plane/restore-drill.json"


def leftovers(temp):
    return [p.name for p in temp.iterdir() if p.name != m.PREFIX + "lock"]


def test_a_good_backup_passes_and_the_report_says_which(world):
    state, temp, receipt = world
    report, code = m.attempt(state, "auto", temp, receipt, scheduled=False)
    assert code == 0 and report["status"] == "passed" and leftovers(temp) == []
    saved = json.loads(receipt.read_text())
    assert saved["backup"] == {"stamp": STAMP, "source": "local", "database_at": "2026-01-02T03:00:00+00:00"}
    assert saved["last_success_stamp"] == STAMP and time.time() - saved["last_success_at"] < 60
    assert all(s["status"] == "passed" and "seconds" in s for s in saved["steps"].values())
    assert list(saved["steps"])[-2:] == ["cleanup", "live_untouched"]


def test_a_damaged_backup_fails_and_is_not_restored(world, monkeypatch):
    state, temp, receipt = world
    m.write_receipt(receipt, {"last_success_at": 5.0, "last_success_stamp": "older"})
    (state / f"backups/managed/daily/evolving-profile-db-{STAMP}.dump").write_bytes(b"dumq")
    monkeypatch.setattr(m, "restore_database", lambda *a: pytest.fail("restored a file with a wrong checksum"))
    report, code = m.attempt(state, "auto", temp, receipt, scheduled=False)
    assert code == 1 and report["failed_steps"] == ["checksums"] and "checksum mismatch" in report["detail"]
    saved = json.loads(receipt.read_text())
    assert saved["status"] == "failed" and saved["last_success_at"] == 5.0 and leftovers(temp) == []


def test_one_failed_check_fails_the_drill_and_the_others_still_run(world, monkeypatch):
    state, temp, receipt = world

    def bad(*a):
        raise m.CheckFailed("3 of 200 sampled memories are missing")

    monkeypatch.setattr(m, "check_sample", bad)
    report, code = m.attempt(state, "auto", temp, receipt, scheduled=False)
    assert code == 1 and report["failed_steps"] == ["sampled_memories"] and report["steps"]["data_files"]["status"] == "passed"
    assert leftovers(temp) == []


def test_a_stop_in_the_middle_cleans_up_and_is_not_blamed_on_the_backup(world, monkeypatch):
    state, temp, receipt = world

    def stopped(*a):
        raise m.Stopped("stopped by signal 15")

    monkeypatch.setattr(m, "check_counts", stopped)
    report, code = m.attempt(state, "auto", temp, receipt, scheduled=True)
    assert code == 1 and report["status"] == "interrupted" and leftovers(temp) == []
    assert not m.is_due(json.loads(receipt.read_text()), time.time() + 3600)


def test_a_restarted_live_server_is_reported(world, monkeypatch):
    state, temp, receipt = world
    monkeypatch.setattr(FakeLive, "rows", lambda self, q, **v: [{"started": "t1"}])
    assert m.attempt(state, "auto", temp, receipt, scheduled=False)[0]["failed_steps"] == ["live_untouched"]


def test_too_little_space_does_not_start(world, monkeypatch):
    state, temp, receipt = world
    monkeypatch.setattr(m, "open_live", lambda psql, root: (FakeLive(), {"bytes": 10 ** 18, "started": "t0"}))
    report, code = m.attempt(state, "auto", temp, receipt, scheduled=False)
    assert code == 3 and report["status"] == "not_run" and "GB free" in report["detail"] and not receipt.exists()
    report, code = m.attempt(state, "auto", temp, receipt, scheduled=True)
    assert code == 0 and report["status"] == "postponed" and "GB free" in json.loads(receipt.read_text())["postponed"]["reason"]
    assert leftovers(temp) == []


def test_two_drills_never_run_together(world):
    state, temp, receipt = world
    with m.only_run(temp):
        assert m.attempt(state, "auto", temp, receipt, scheduled=False)[1] == 3


# ---------------------------------------------------------------- the single checks
def test_checksum_list_must_cover_the_set(tmp_path):
    make_set(tmp_path)
    backup = {"stamp": STAMP, "files": {f.name: f for f in (tmp_path / "daily").iterdir()}}
    assert m.verify_checksums(backup)["files"] == 1
    extra = tmp_path / f"daily/evolving-profile-config-{STAMP}.rebuild-kit.enc"
    extra.write_bytes(b"x")
    with pytest.raises(m.CheckFailed, match="not in the checksum list"):
        m.verify_checksums({**backup, "files": {**backup["files"], extra.name: extra}})
    with pytest.raises(m.CheckFailed, match="missing"):
        m.verify_checksums({**backup, "files": {n: f for n, f in backup["files"].items() if not n.endswith(".dump")}})


def test_second_disk_is_preferred_and_named(tmp_path, monkeypatch):
    state = tmp_path / "state"
    make_set(state / "backups/managed", stamp="20260103-030000")
    make_set(tmp_path / "disk/EP")
    assert m.choose_backup(state)["source"] == "local"
    (state / "config").mkdir()
    (state / "config/backup-second-disk.json").write_text(json.dumps({"enabled": True, "volume_uuid": "U", "directory": "EP"}))
    monkeypatch.setattr(m.second_disk, "volume_mount", lambda uuid: tmp_path / "disk")
    assert (m.choose_backup(state)["source"], m.choose_backup(state)["stamp"]) == ("second_disk", STAMP)
    assert m.choose_backup(state, "local")["stamp"] == "20260103-030000"

    def away(uuid):
        raise m.second_disk.Missing(uuid)

    monkeypatch.setattr(m.second_disk, "volume_mount", away)
    assert m.choose_backup(state)["source"] == "local"
    with pytest.raises(m.NotRun):
        m.choose_backup(state, "second_disk")


def test_row_counts():
    dated = {"public.memory_units": True, "public.entities": False, "public.banks": False}
    good = {"public.memory_units": 90000, "public.entities": 20000, "public.banks": 18}
    # Live deleted some old rows and added undated ones since: fine.
    m.judge_counts(good, {**good, "public.memory_units": 89000, "public.entities": 21000, "ep_events.new": 3}, dated)
    with pytest.raises(m.CheckFailed, match="earlier rows are not in the backup"):
        m.judge_counts({**good, "public.memory_units": 89000}, good, dated)
    with pytest.raises(m.CheckFailed, match="live"):
        m.judge_counts({**good, "public.entities": 5000}, good, dated)
    with pytest.raises(m.CheckFailed, match="public.banks is empty"):
        m.judge_counts({**good, "public.banks": 0}, good, dated)
    with pytest.raises(m.CheckFailed, match="public.memory_units is missing"):
        m.judge_counts({k: v for k, v in good.items() if "units" not in k}, good, dated)


def test_sampled_rows_are_compared_field_by_field():
    rows = [{"id": "a", "text": "1", "proof_count": "1"}, {"id": "b", "text": "2", "proof_count": "1"}]
    assert m.compare_rows(rows, rows)["sampled"] == 2
    changed = [rows[0], {**rows[1], "proof_count": "2", "metadata": {"source_quote": "h", "memory_tier": "t"}}]
    rows[1]["metadata"] = {"source_quote": "h"}
    assert m.compare_rows(rows, changed)["bookkeeping_changed_since"] == {"metadata.memory_tier": 1, "proof_count": 1}
    changed[1]["metadata"] = {"source_quote": "other"}
    with pytest.raises(m.CheckFailed, match="metadata.source_quote"):
        m.compare_rows(rows, changed)
    for copy in ([rows[0]], [rows[0], {**rows[1], "text": "x"}], []):
        with pytest.raises(m.CheckFailed):
            m.compare_rows(rows, copy)
    with pytest.raises(m.CheckFailed):
        m.compare_rows([], [])


def test_only_the_known_sequence_error_is_tolerated():
    known = 'pg_restore: error: could not execute query: ERROR:  setval: value 0 is out of bounds for sequence "a_seq" (1..9)\nCommand was: x\n'
    assert m.judge_sequence_errors(0, "") == 0
    assert m.judge_sequence_errors(1, known * 2 + "pg_restore: warning: errors ignored on restore: 2\n") == 2
    for code, stderr in ((1, known + "pg_restore: error: could not execute query: ERROR:  permission denied\n"), (1, ""), (-9, "")):
        with pytest.raises(m.CheckFailed):
            m.judge_sequence_errors(code, stderr)


def test_search_needs_hits_and_the_index():
    text, near = {"hits": 2, "found": True}, [{"distance": 0.0}]
    used = {"text": ["idx_memory_units_cjk_v1"], "vector": ["idx_mu_emb_expr_1"]}
    m.judge_search(text, near, used)
    for args in (({"hits": 0, "found": False}, near, used), (text, [], used), (text, [{"distance": 0.4}], used),
                 (text, near, {**used, "vector": ["memory_units_pkey"]})):
        with pytest.raises(m.CheckFailed):
            m.judge_search(*args)


def encrypt(plain, path, key):
    subprocess.run([*[x for x in m.OPENSSL_DECRYPT if x != "-d"], "-salt", "-pass", f"file:{key}", "-out", str(path)],
                   input=plain, check=True)


def kit(files, listed=None, members=("RESTORE.txt", "post-restore.sql")):
    out = io.BytesIO()
    listing = {n: hashlib.sha256(d).hexdigest() for n, d in (listed or files).items()}
    with tarfile.open(fileobj=out, mode="w|gz") as tar:
        for name, data in {**{"home/" + n: d for n, d in files.items()}, **dict.fromkeys(members, b"x"),
                           "KIT.json": json.dumps({"files": listing}).encode()}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def test_encrypted_parts_open_with_the_key_and_leave_no_plaintext(tmp_path):
    import sqlite3
    key, work = tmp_path / "key", tmp_path / "work"
    key.write_text("k\n")
    work.mkdir()
    with sqlite3.connect(tmp_path / "c.sqlite") as db:
        db.execute("CREATE TABLE t (a)")
        db.execute("INSERT INTO t VALUES (1)")
    db.close()
    plain = (tmp_path / "c.sqlite").read_bytes()
    files = {f"evolving-profile-capture-{STAMP}.sqlite.gz.enc": gzip.compress(plain),
             f"evolving-profile-config-{STAMP}.rebuild-kit.enc": kit({".x/settings.json": b"{}"})}
    for name, data in files.items():
        encrypt(data, tmp_path / name, key)
    backup = {"stamp": STAMP, "files": {n: tmp_path / n for n in files}}
    manifest = {"capture_snapshot_sha256": hashlib.sha256(plain).hexdigest()}
    out = m.check_capture(backup, manifest, work, key)
    assert out["integrity"] == "ok" and out["rows"] == 1
    kept = {}
    assert m.check_kit(backup, key, kept) == {"home_files": 1, "other_parts": 3, "matches_its_list": True}
    assert kept == {"sql": "x"} and list(work.iterdir()) == []

    with pytest.raises(m.CheckFailed, match="differs from the snapshot"):
        m.check_capture(backup, {"capture_snapshot_sha256": "0"}, work, key)
    (tmp_path / "wrong").write_text("other\n")
    for check in (lambda k: m.check_capture(backup, manifest, work, k), lambda k: m.check_kit(backup, k)):
        with pytest.raises(m.CheckFailed):
            check(tmp_path / "wrong")
    encrypt(kit({"a": b"1"}, listed={"a": b"2"}), backup["files"][f"evolving-profile-config-{STAMP}.rebuild-kit.enc"], key)
    with pytest.raises(m.CheckFailed, match="own list"):
        m.check_kit(backup, key)


def test_data_files_are_restored_and_a_lost_chunk_fails(tmp_path):
    ep_cas = load("ep_cas_for_drill", "ep_cas.py")
    key, name = tmp_path / "key", f"evolving-profile-config-{STAMP}.cas-set.enc"
    key.write_text("k\n")
    store = ep_cas.Store(tmp_path / "cas", key)
    stored = store.put_stream(io.BytesIO(b"hello"))
    row = {"archive_path": "ep/a.json", "bytes": stored["bytes"], "sha256": stored["sha256"], "cas": {"chunks": stored["chunks"]}}
    store.write_set(tmp_path / name, {"files": [row]})
    backup = {"stamp": STAMP, "root": tmp_path, "files": {name: tmp_path / name}}
    for n, count, fine in ((1, 1, True), (2, 2, False)):
        work = tmp_path / f"w{n}"
        work.mkdir()
        if fine:
            assert m.check_sidecars(backup, {"verified_file_count": count}, work, key)["files"] == 1
        else:
            with pytest.raises(m.CheckFailed, match="recorded 2"):
                m.check_sidecars(backup, {"verified_file_count": count}, work, key)
    store.path(stored["chunks"][0]).unlink()
    (tmp_path / "w3").mkdir()
    with pytest.raises(m.CheckFailed, match="do not restore"):
        m.check_sidecars(backup, {"verified_file_count": 1}, tmp_path / "w3", key)


def test_errors_do_not_carry_row_contents():
    text = ('pg_restore: error: COPY failed for table "documents": ERROR:  invalid input "' + "private words " * 9 + '"\n'
            "CONTEXT:  COPY documents, line 3: more private words\n")
    line = m.first_error("pg_restore: connecting\n" + text)
    assert line.startswith("pg_restore: error: COPY failed for table \"documents\"") and "private" not in line


# ---------------------------------------------------------------- when it runs
DAY = 86400


def test_due_once_a_month_and_a_failure_waits_a_day():
    now = 100 * DAY
    assert m.is_due({}, now)
    assert not m.is_due({"last_success_at": now - 29 * DAY}, now)
    assert m.is_due({"last_success_at": now - 31 * DAY}, now)
    assert not m.is_due({"last_success_at": now - 31 * DAY, "last_attempt_at": now - 3600}, now)
    assert m.is_due({"last_attempt_at": now - 2 * DAY}, now)


@pytest.fixture
def quiet(tmp_path, monkeypatch):
    calm = {"load": 1.0, "pressure": "1", "power": "Now drawing from 'AC Power'", "backup": 300, "disk": tmp_path}
    monkeypatch.setattr(m.os, "getloadavg", lambda: (0, calm["load"], 0))
    monkeypatch.setattr(m.os, "cpu_count", lambda: 10)
    monkeypatch.setattr(m, "sysctl", lambda name: calm["pressure"])
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, calm["power"], ""))
    monkeypatch.setattr(m, "next_backup_minutes", lambda now: calm["backup"])
    monkeypatch.setattr(m, "second_disk_config", lambda root: {"enabled": True})
    monkeypatch.setattr(m, "second_disk_mount", lambda root: calm["disk"])
    return tmp_path, calm


def test_a_quiet_moment_is_taken_and_a_bad_one_is_not(quiet):
    root, calm = quiet
    assert m.not_now(root, 0) is None
    for change, reason in (({"load": 8.0}, "busy"), ({"pressure": "2"}, "memory"), ({"power": "Now drawing from 'Battery Power'"}, "battery"),
                           ({"backup": 30}, "starts soon"), ({"disk": None}, "second disk")):
        before = dict(calm)
        calm.update(change)
        assert reason in m.not_now(root, 0)
        calm.update(before)
    (root / "codex/state/backup-daily.lock").mkdir(parents=True)
    assert "running" in m.not_now(root, 0)


def test_a_missing_disk_and_mild_memory_pressure_are_waited_out_for_one_week_only(quiet):
    root, calm = quiet
    calm["disk"] = None
    assert m.not_now(root, 6.9) and m.not_now(root, 7.1) is None
    calm["pressure"] = "2"
    assert "memory" in m.not_now(root, 6.9) and m.not_now(root, 7.1) is None
    calm["pressure"] = "4"
    assert "memory" in m.not_now(root, 7.1)


def test_postponing_remembers_since_when_and_keeps_the_last_result(tmp_path):
    path = tmp_path / "r.json"
    m.postpone(path, {}, "busy", 1000.0)
    m.postpone(path, m.read_receipt(path), "battery", 5000.0)
    assert m.read_receipt(path)["postponed"]["since"] == 1000.0 and m.read_receipt(path)["postponed"]["reason"] == "battery"
    last = {"status": "passed", "last_success_at": 0.5 * DAY}
    m.postpone(path, last, "busy", 40 * DAY)
    assert m.read_receipt(path)["status"] == "passed" and m.read_receipt(path)["postponed"]["since"] == 30.5 * DAY


def test_minutes_to_the_next_backup(tmp_path):
    plist = tmp_path / "b.plist"
    plist.write_bytes(plistlib.dumps({"StartCalendarInterval": [{"Hour": 3, "Minute": 25}, {"Hour": 19, "Minute": 25}]}))
    assert m.next_backup_minutes(dt.datetime(2026, 1, 1, 18, 0), plist) == 85
    assert m.next_backup_minutes(dt.datetime(2026, 1, 1, 23, 25), plist) == 240
    assert m.next_backup_minutes(dt.datetime(2026, 1, 1), tmp_path / "none") is None


def test_a_scheduled_call_that_is_not_due_does_nothing(tmp_path):
    (tmp_path / "control-plane").mkdir()
    receipt = tmp_path / "control-plane/restore-drill.json"
    receipt.write_text(json.dumps({"last_success_at": time.time()}))
    before = receipt.read_bytes()
    out = subprocess.run([sys.executable, str(HERE / "ep-restore-drill.py"), "--state-root", str(tmp_path), "--if-due"],
                         capture_output=True, text=True)
    assert out.returncode == 0 and json.loads(out.stdout) == {"status": "idle"} and receipt.read_bytes() == before


def test_a_signal_turns_into_an_orderly_stop():
    code = (f"import importlib.util as u, os, signal\ns = u.spec_from_file_location('d', {str(HERE / 'ep-restore-drill.py')!r})\n"
            "d = u.module_from_spec(s); s.loader.exec_module(d)\nd.stop_on_signals()\n"
            "try:\n    os.kill(os.getpid(), signal.SIGTERM)\nexcept d.Stopped as e:\n    os.kill(os.getpid(), signal.SIGTERM); print(e)\n")
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout == f"stopped by signal {int(signal.SIGTERM)}\n"


# ---------------------------------------------------------------- health check
def test_health_check_judges_the_last_drill(tmp_path, monkeypatch):
    hw = load("hw_restore_drill", "ep-health-watch.py")
    monkeypatch.setattr(hw, "EP", tmp_path)
    assert hw.restore_drill_problem() is None                      # not installed
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/ep-restore-drill.py").write_text("")
    kind, level, text = hw.restore_drill_problem()
    assert (kind, level) == ("backup:restore_drill_never", "warn") and "by itself" in text
    receipt = tmp_path / "control-plane/restore-drill.json"
    receipt.parent.mkdir()

    def judge(row, now=100 * DAY):
        receipt.write_text(json.dumps(row))
        return hw.restore_drill_problem(now=now)

    assert "machine is busy" in judge({"postponed": {"reason": "the machine is busy"}})[2]
    assert judge({"status": "passed", "last_success_at": 61 * DAY}) is None
    assert judge({"status": "interrupted", "last_success_at": 61 * DAY}) is None
    assert judge({"status": "passed", "last_success_at": 59 * DAY})[0] == "backup:restore_drill_stale"
    failed = judge({"status": "failed", "last_success_at": 99 * DAY, "at": "T", "backup": {"stamp": STAMP}, "detail": "checksums: bad"})
    assert failed[:2] == ("backup:restore_drill_failed", "critical") and STAMP in failed[2] and "checksums: bad" in failed[2]
    receipt.write_text("{")
    assert hw.restore_drill_problem()[0] == "backup:restore_drill_unknown"
