"""WorkBuddy hand-over: byte offsets become ledger positions; nothing the old bridge stored is submitted again."""

import json
from unittest import mock

import pytest

from v6 import ledger_bank_bridge as bridge
from v6 import ledger_bridge_migrate_workbuddy as mig


def _transcript(folder, name, sid, count):
    """`count` message lines; returns (path, [byte offset behind each line])."""
    path, ends, data = folder / f"{name}.jsonl", [], b""
    for n in range(1, count + 1):
        data += (json.dumps({"sid": sid, "n": n}) + "\n").encode()
        ends.append(len(data))
    path.write_bytes(data)
    return str(path), ends


def _parse(path, stats=None):
    for line, raw in enumerate(open(path, encoding="utf-8"), 1):
        yield {"session_id": json.loads(raw)["sid"], "seq": line, "source_locator": str(line),
               "event_type": "user_message" if line % 2 else "assistant_message"}


def test_larger_old_offset_wins_and_unread_transcripts_start_from_zero(tmp_path):
    a, ends = _transcript(tmp_path, "s-a", "s-a", 6)
    b, _ = _transcript(tmp_path, "s-b", "s-b", 2)
    done, done_ends = _transcript(tmp_path, "s-c", "s-c", 3)
    one, two = tmp_path / "one.json", tmp_path / "two.json"
    one.write_text(json.dumps({"sessions": {"s-a": {"offset": ends[1]}, "s-c": {"offset": done_ends[-1]}}}))
    two.write_text(json.dumps({"sessions": {"s-a": {"offset": ends[3] + 5}}}))          # five bytes into line 5
    marks, counts = mig.watermarks([a, b, done], mig.legacy_offsets([one, two]), _parse)
    assert marks == {"s-a": 4, "s-b": -1, "s-c": 3}
    assert (counts["messages_covered"], counts["messages_remaining"], counts["messages_resubmitted"]) == (7, 4, 0)


def test_two_transcripts_of_one_session_stop_before_the_first_missing_message(tmp_path):
    a, a_ends = _transcript(tmp_path, "x1", "shared", 5)
    b, b_ends = _transcript(tmp_path, "x2", "shared", 5)
    marks, counts = mig.watermarks([a, b], {"x1": a_ends[-1], "x2": b_ends[1]}, _parse)
    assert marks == {"shared": 2} and counts["messages_resubmitted"] == 3               # nothing lost, overlap reported


def test_sub_agent_runs_are_closed_not_submitted(tmp_path):
    (tmp_path / "subagents").mkdir()
    path, _ = _transcript(tmp_path / "subagents", "agent-1", "sub", 4)
    marks, counts = mig.watermarks([path], {}, _parse)
    assert marks == {"sub": 4} and counts["subagent_transcripts_closed"] == 1 and counts["messages_remaining"] == 0


def test_dry_run_creates_nothing_and_apply_keeps_a_backup_and_never_lowers(tmp_path):
    state = tmp_path / "state" / "bridge.json"
    mig.migrate(state_path=state, marks={"s": 3}, apply=False)
    assert not state.parent.exists()
    state.parent.mkdir()
    before = {"version": 1, "sessions": {"antigravity:z": {"seq": 9}, "workbuddy:s": {"seq": 8, "batches": 1}, "workbuddy:t": {"seq": 1}}}
    state.write_text(json.dumps(before))
    out = mig.migrate(state_path=state, marks={"s": 3, "t": 5, "u": -1}, apply=True)
    saved = json.loads(state.read_text())
    assert (out["watermarks_new"], out["watermarks_raised"], out["watermarks_kept"]) == (1, 1, 1)
    assert {k: v["seq"] for k, v in saved["sessions"].items()} == {"antigravity:z": 9, "workbuddy:s": 8, "workbuddy:t": 5, "workbuddy:u": -1}
    assert "workbuddy" in saved["migrations"] and json.loads(open(out["backup"]).read()) == before


def test_apply_refuses_a_damaged_state_or_a_running_bridge(tmp_path):
    state = tmp_path / "bridge.json"
    state.write_text("{broken")
    with pytest.raises(ValueError):
        mig.migrate(state_path=state, marks={"s": 1}, apply=True)
    assert state.read_text() == "{broken"
    state.write_text('{"version": 1, "sessions": {}}')
    with bridge.state_lock(state) as held:
        assert held
        with pytest.raises(SystemExit):
            mig.migrate(state_path=state, marks={"s": 1}, apply=True)
        assert bridge.run(state_path=state, bank="b", hosts=(), api_base="", dsn=None)["skipped"]


def test_workbuddy_is_off_by_default_and_waits_for_the_migration(tmp_path, monkeypatch):
    monkeypatch.delenv(bridge.EXTRA_HOSTS_ENV, raising=False)
    assert bridge.configured_hosts() == bridge.DEFAULT_HOSTS and "workbuddy" not in bridge.DEFAULT_HOSTS
    monkeypatch.setenv(bridge.EXTRA_HOSTS_ENV, "workbuddy, unknown,doubao")
    assert bridge.configured_hosts() == bridge.DEFAULT_HOSTS + ("workbuddy",)

    asked = []

    class Cur:
        def execute(self, sql, params=None):
            asked.append(params)

        def fetchall(self):
            return []

    conn = mock.Mock(cursor=lambda: Cur())
    state = tmp_path / "s.json"
    with mock.patch.object(bridge, "_connect", return_value=conn):
        opts = dict(bank="b", hosts=("antigravity", "workbuddy"), state_path=state, api_base="", dsn=None)
        assert bridge.run(**opts)["hosts_waiting_for_migration"] == ["workbuddy"] and asked[-1] == (["antigravity"],)
        mig.migrate(state_path=state, marks={"s": 1}, apply=True)
        assert "hosts_waiting_for_migration" not in bridge.run(**opts) and asked[-1] == (["antigravity", "workbuddy"],)


def test_bootstrap_of_a_late_workbuddy_session_uses_the_old_bridges_documents():
    class Cur:
        results = [("2026-12-20",), (17,)]
        calls = []

        def execute(self, sql, params):
            self.calls.append(params)

        def fetchone(self):
            return self.results.pop(0)

    assert bridge._bootstrap_seq(Cur(), "bank", "workbuddy", "s-full-id") == 17
    assert Cur.calls[0] == ("bank", "workbuddy-session-bridge", "s-full-id")
