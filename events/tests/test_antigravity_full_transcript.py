"""Antigravity: the uncut transcript is preferred, ids do not change, stored cut bodies are upgraded in place."""
import json
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import replay  # noqa: E402
import upgrade_antigravity_bodies as up  # noqa: E402
from adapters import antigravity, workbuddy  # noqa: E402
from test_backfill_is_automated import _dsn  # noqa: E402

LONG = "开头" + "甲" * 60 + "结尾"
CUT = "开头" + "甲" * 5 + "\n<truncated 171 bytes>\n结尾"


def logs(tmp_path, *, full=True, name="s1"):
    d = tmp_path / "brain" / name / ".system_generated" / "logs"
    d.mkdir(parents=True)
    for fname, answer in (("transcript.jsonl", CUT), ("transcript_full.jsonl", LONG)):
        if fname == "transcript_full.jsonl" and not full:
            continue
        rows = [{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-01T10:00:00Z",
                 "content": "<USER_REQUEST>检查日志</USER_REQUEST>"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T10:01:00Z", "content": answer}]
        (d / fname).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return d


def test_pick_files_prefers_full_and_falls_back(tmp_path, monkeypatch):
    both, only, empty = logs(tmp_path), logs(tmp_path, full=False, name="s2"), logs(tmp_path, name="s3")
    (empty / "transcript_full.jsonl").write_text("")
    pat = str(tmp_path / "brain/*/.system_generated/logs/")
    monkeypatch.setitem(replay.ROOTS, "antigravity", [pat + "/transcript_full.jsonl", pat + "/transcript.jsonl"])
    assert replay.pick_files("antigravity", None, None, None) == sorted(
        [str(both / "transcript_full.jsonl"), str(only / "transcript.jsonl"), str(empty / "transcript.jsonl")])


def test_event_ids_are_the_same_in_both_files(tmp_path):
    d = logs(tmp_path)
    cut, full = ([replay.finish_row(r, "b") for r in antigravity.parse(str(d / f))] for f in ("transcript.jsonl", "transcript_full.jsonl"))
    assert [r["event_id"] for r in cut] == [r["event_id"] for r in full]
    assert (cut[1]["body"], full[1]["body"]) == (CUT, LONG)


def test_plan_skips_rows_that_are_not_a_longer_version_of_the_same_text():
    row = lambda i, body: (i, body, up.sha(body), len(body), "u")  # noqa: E731
    changes, counts = up.plan(
        [row("ok", CUT), row("whole", "没有截断"), row("gone", CUT), row("short", CUT), row("other", CUT)],
        {"ok": (LONG, "f"), "whole": ("没有截断但更长的正文", "f"), "short": ("开头", "f"), "other": ("别的" * 60, "f")})
    assert [c[0]["event_id"] for c in changes] == ["ok"]
    assert counts["cut_rows"] == 4
    assert (counts["skipped_no_full_text"], counts["skipped_not_longer"], counts["skipped_text_differs"]) == (1, 1, 1)


def test_dry_run_apply_and_rollback_on_a_scratch_schema(tmp_path):
    dsn = _dsn()
    if not dsn:
        pytest.skip("no test PostgreSQL")
    import psycopg2
    try:
        conn = psycopg2.connect(dsn, connect_timeout=3)
    except Exception:  # noqa: BLE001
        pytest.skip("test PostgreSQL not reachable")
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("select current_database()")
    db = cur.fetchone()[0]
    assert db != "evolving_profile"
    schema = "ep_events_ag_" + uuid.uuid4().hex[:8]
    cur.execute("CREATE SCHEMA %s" % schema)
    try:
        cur.execute("CREATE TABLE %s.events (event_id text PRIMARY KEY, host text, event_type text, body text, body_sha256 text, "
                    "body_chars int, source_uri text)" % schema)
        d = logs(tmp_path)
        for r in antigravity.parse(str(d / "transcript.jsonl")):
            r = replay.finish_row(r, "b")
            cur.execute("INSERT INTO %s.events VALUES (%%s,%%s,%%s,%%s,%%s,%%s,%%s)" % schema,
                        [r[k] for k in ("event_id", "host", "event_type", "body", "body_sha256", "body_chars", "source_uri")])

        def state():
            cur.execute("SELECT * FROM %s.events ORDER BY event_id" % schema)
            return cur.fetchall()

        before, files, backup = state(), [str(d / "transcript_full.jsonl")], str(tmp_path / "b.jsonl")
        base = ["--dsn", dsn, "--schema", schema, "--expect-db", db]
        assert up.run(up.parse_args(base), files)["counts"]["change"] == 1
        assert state() == before
        with pytest.raises(SystemExit):
            up.run(up.parse_args(["--dsn", dsn, "--schema", schema, "--expect-db", "someother"]), files)
        assert up.run(up.parse_args(base + ["--apply", "--backup", backup]), files)["counts"]["change"] == 1
        after = {r[3] for r in state()}
        assert after == {"检查日志", LONG} and os.stat(backup).st_mode & 0o777 == 0o600
        assert up.run(up.parse_args(base + ["--apply"]), files)["counts"] == {}          # nothing left to do
        assert up.run(up.parse_args(base + ["--rollback", backup]))["rollback"]["restore"] == 1
        assert state() != before
        up.run(up.parse_args(base + ["--rollback", backup, "--apply"]))
        assert state() == before
    finally:
        cur.execute("DROP SCHEMA %s CASCADE" % schema)
        conn.close()


def test_workbuddy_counter_rows_are_ignored_not_unmapped(tmp_path):
    f = tmp_path / "w1.jsonl"
    rows = [{"type": "message", "role": "user", "id": "m1", "timestamp": 1764583200000, "content": [{"type": "input_text", "text": "做个表"}]}]
    rows += [{"type": t, "id": t} for t in ("acp-terminal-state", "context-usage", "model-usage")]
    f.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    stats = {}
    assert [r["event_type"] for r in workbuddy.parse(str(f), stats=stats)] == ["user_message"]
    assert stats["unmapped"] == {} and stats["ignored"]["workbuddy/context-usage"] == 1


def test_workbuddy_sub_agent_runs_are_sidechains(tmp_path):
    (tmp_path / "subagents").mkdir()
    row = json.dumps({"type": "message", "role": "user", "id": "m1", "timestamp": 1764583200000, "content": "去查日志"}) + "\n"
    for f, expected in ((tmp_path / "w1.jsonl", False), (tmp_path / "subagents" / "agent-1.jsonl", True)):
        f.write_text(row, encoding="utf-8")
        assert [r["is_sidechain"] for r in workbuddy.parse(str(f))] == [expected]
