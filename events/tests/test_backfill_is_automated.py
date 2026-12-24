"""backfill_is_automated: the decision is the adapters' own; dry-run / apply / resume / rollback on a scratch schema.

All data is fictional. The database tests need the local test PostgreSQL (EP_EVENTS_TEST_DSN, or the pg0 test
instance on port 5556); without it they are skipped.
"""
import json
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import backfill_is_automated as bf  # noqa: E402
from adapters import antigravity, codex, doubao, ep_transcript, trae  # noqa: E402

EP_BLOCK = '<evolving_profile_memories check_id="chk-0001">\n虚构偏好。\n</evolving_profile_memories>'
AGENTS_MD = "# AGENTS.md instructions for /work/demo\n\n<INSTRUCTIONS>\n虚构规则\n</INSTRUCTIONS>"
ENV_CTX = "<environment_context>\n  <cwd>/work/demo</cwd>\n</environment_context>"
TASK_NOTE = "<task-notification>\n<task-id>t1</task-id>\n<status>done</status>\n</task-notification>"
SUMMARY = "This session is being continued from a previous conversation that ran out of context. 虚构摘要"


def write_jsonl(path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return str(path)


def user_rows(rows):
    return [r for r in rows if r["event_type"] == "user_message"]


def agree(rows):
    """decide() on the stored shape of every user row agrees with the flag the adapter set."""
    stats = bf.new_stats(None)
    out = []
    for r in user_rows(rows):
        automated, category = bf.decide(r["host"], r["source_kind"], r["body"], r.get("tool"), stats)
        assert category != "undecided", (r["host"], r["source_kind"])
        assert automated == bool(r.get("is_automated")), (r["body"][:30], category)
        out.append(automated)
    return out


# ------------------------------------------------------------------ same decision as the adapters
def test_requests_a_parent_agent_wrote_to_a_subagent(tmp_path):
    say = lambda text: {"timestamp": "2026-12-01T10:01:00Z", "type": "response_item", "payload": {  # noqa: E731
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}
    ids = {}
    for name, source in (("sub", {"subagent": {"thread_spawn": {}}}), ("own", "vscode")):
        path = write_jsonl(tmp_path / (name + ".jsonl"), [{"timestamp": "2026-12-01T10:00:00Z", "type": "session_meta",
                                                           "payload": {"id": name, "source": source}}, say("只读审查，不要改文件")])
        event = user_rows(codex.parse(path))[0]
        assert bool(event.get("is_automated")) == (name == "sub")
        ids[name] = (bf_event_id(event), "codex", "native_file", path)
    assert bf.subagent_prompts(ids.values()) == {ids["sub"][0]}
    assert bf.subagent_prompts([(1, "codex", "native_file", str(tmp_path / "gone.jsonl"))]) == set()


def bf_event_id(e):
    import envelope
    return envelope.event_id(e["host"], e["session_id"], e["source_kind"], e["native_key"])


def test_codex_rows_agree_with_the_adapter(tmp_path):
    texts = [AGENTS_MD, ENV_CTX, "<heartbeat>\n<automation_id>a</automation_id>\n</heartbeat>",
             "The following is the Codex agent history whose request action you are assessing", "按月分表，别动线上库",
             "<send_user_message_question_reply>选第二个</send_user_message_question_reply>"]
    rows = [{"timestamp": "2026-12-01T10:00:00Z", "type": "session_meta", "payload": {"id": "s1", "cwd": "/work"}}]
    rows += [{"timestamp": "2026-12-01T10:%02d:00Z" % (i + 1), "type": "response_item",
              "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": t}]}}
             for i, t in enumerate(texts)]
    assert agree(list(codex.parse(write_jsonl(tmp_path / "r.jsonl", rows), stats={}))) == [True, True, True, True, False, False]


def test_ep_transcript_trae_antigravity_doubao_agree(tmp_path):
    rows = [{"role": "user", "content": TASK_NOTE}, {"role": "user", "content": SUMMARY},
            {"role": "user", "content": "<system-reminder>\n只有一句\n</system-reminder>\n整理周报"},
            {"role": "user", "content": "<persisted-output>\nsaved\n</persisted-output>"}, {"role": "user", "content": "再补一个测试"}]
    assert agree(list(ep_transcript.parse(write_jsonl(tmp_path / "s1.jsonl", rows), "claude-desktop", stats={}))) == [True, True, False, True, False]
    raw = tmp_path / "trae" / "raw"
    raw.mkdir(parents=True)
    trae_rows = [{"ts": "2026-12-01T10:00:00Z", "event": "recall", "raw": {"session_id": "t1", "prompt": EP_BLOCK + "\n\n梳理登录流程"}},
                 {"ts": "2026-12-01T10:02:00Z", "event": "recall", "raw": {"session_id": "t1", "prompt": TASK_NOTE}}]
    assert agree(list(trae.parse(write_jsonl(raw / "d.jsonl", trae_rows), stats={}))) == [False, True]
    d = tmp_path / "brain" / "11111111-2222-3333-4444-555555555555" / ".system_generated" / "logs"
    d.mkdir(parents=True)
    ag = [{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-01T10:00:00Z",
           "content": "<USER_REQUEST>\n检查日志\n</USER_REQUEST>"}]
    assert agree(list(antigravity.parse(write_jsonl(d / "transcript.jsonl", ag), stats={}))) == [False]
    conv = tmp_path / ".sessions" / "c1" / "agents" / "a1" / "system"
    conv.mkdir(parents=True)
    (conv / "assignment.md").write_text("- Assigned by: user\n\n## [2026-12-01T10:00:00Z] 需求\n整理日报\n\n---\n", encoding="utf-8")
    write_jsonl(conv / "trajectory.jsonl", [{"role": "assistant", "content": "好"}, {"role": "user", "content": TASK_NOTE}])
    assert agree(list(doubao.parse(str(conv / "trajectory.jsonl"), stats={}))) == [False, True]


def test_decide_for_parsers_that_drop_and_for_documents():
    stats = bf.new_stats(None)
    assert bf.decide("claude-code", "native_file", TASK_NOTE, None, stats) == (True, "claude_native:task_notification")
    assert bf.decide("claude-code", "native_file", "帮我看一下这个报错", None, stats) == (False, None)
    assert bf.decide("workbuddy", "native_file", "<teammate-message id='x'>报告</teammate-message>", None, stats)[0] is True
    assert bf.decide("workbuddy", "native_file", "<cb_summary>回顾</cb_summary>", None, stats) == (True, "workbuddy:cb_summary")
    assert bf.decide("workbuddy", "native_file", "做个表格", None, stats) == (False, None)
    assert bf.decide("unknown", "document_replay", "整篇文档", {"unsplit": True}, stats) == (True, "document_unsplit")
    assert bf.decide("claude-code", "document_replay", ENV_CTX, None, stats) == (True, "tag:environment_context")  # document.py uses the Codex lists
    assert bf.decide("codex", "document_replay", "普通用户话", None, stats) == (False, None)
    assert bf.decide("somehost", "hook_live", ENV_CTX, None, stats) == (False, "undecided")


# ------------------------------------------------------------------ database
def _dsn():
    if os.environ.get("EP_EVENTS_TEST_DSN"):
        return os.environ["EP_EVENTS_TEST_DSN"]
    info = os.path.expanduser("~/.pg0/instances/hindsight-test/instance.json")
    if not os.path.isfile(info):
        return None
    d = json.load(open(info))
    return "postgresql://%s:%s@127.0.0.1:%s/%s" % (d["username"], d["password"], d["port"], d["database"])


@pytest.fixture
def scratch():
    dsn = _dsn()
    if not dsn:
        pytest.skip("no test PostgreSQL")
    import psycopg2
    try:
        conn = psycopg2.connect(dsn, connect_timeout=3)
    except Exception:  # noqa: BLE001
        pytest.skip("test PostgreSQL not reachable")
    schema = "ep_events_bf_" + uuid.uuid4().hex[:8]
    with conn.cursor() as cur:
        cur.execute("CREATE SCHEMA %s" % schema)
        cur.execute("CREATE TABLE %s.events (event_id text PRIMARY KEY, host text NOT NULL, session_id text NOT NULL, "
                    "source_kind text NOT NULL, seq integer NOT NULL, event_type text NOT NULL, role text NOT NULL, body text, source_uri text, "
                    "tool jsonb, is_automated boolean NOT NULL DEFAULT false, is_sidechain boolean NOT NULL DEFAULT false)" % schema)
        cur.execute("select current_database()")
        db = cur.fetchone()[0]
    conn.commit()
    n = [0]

    def add(host, source_kind, body, *, event_type="user_message", role="user", tool=None, automated=False, session="s1"):
        n[0] += 1
        eid = "%032x" % n[0]
        with conn.cursor() as cur:
            cur.execute("INSERT INTO %s.events (event_id, host, session_id, source_kind, seq, event_type, role, body, tool, is_automated) "
                        "VALUES (%%s,%%s,%%s,%%s,%%s,%%s,%%s,%%s,%%s,%%s)" % schema,
                        (eid, host, session, source_kind, n[0], event_type, role, body, json.dumps(tool) if tool else None, automated))
        conn.commit()
        return eid

    def state():
        with conn.cursor() as cur:
            cur.execute("SELECT event_id, body, is_automated, tool::text FROM %s.events ORDER BY event_id" % schema)
            return cur.fetchall()

    yield conn, schema, db, add, state, dsn
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA %s CASCADE" % schema)
    conn.commit()
    conn.close()


def cli(dsn, schema, *extra):
    return bf.parse_args(["--dsn", dsn, "--schema", schema, *extra])


def world(add):
    ids = {
        "env": add("codex", "native_file", ENV_CTX, session="c1"),
        "human": add("codex", "native_file", "按月分表", session="c1"),
        "agents": add("codex", "native_file", AGENTS_MD, session="c2"),
        "already": add("codex", "native_file", ENV_CTX, automated=True),
        "note": add("claude-code", "native_file", TASK_NOTE),
        "team": add("workbuddy", "native_file", "<teammate-message id='a'>报告</teammate-message>", session="w1"),
        "unsplit": add("unknown", "document_replay", "整篇原文", tool={"unsplit": True}),
        "assistant": add("codex", "native_file", ENV_CTX, event_type="assistant_message", role="assistant"),
        "other": add("somehost", "hook_live", ENV_CTX),
    }
    return ids


def test_dry_run_counts_and_writes_nothing(scratch):
    conn, schema, db, add, state, dsn = scratch
    ids = world(add)
    before = state()
    rep = bf.run(cli(dsn, schema))
    assert rep["mode"] == "dry-run" and rep["user_events_scanned"] == 8       # the assistant row is not a user event
    assert rep["would_flag_total"] == 5
    assert rep["would_flag_by_host"] == {"claude-code": 1, "codex": 2, "unknown": 1, "workbuddy": 1}
    assert rep["would_flag_by_category"]["tag:environment_context"] == 1
    assert rep["by_host_source"]["codex/native_file"] == {"already_automated": 1, "category:prefix:# AGENTS.md instructions": 1,
                                                          "category:tag:environment_context": 1, "human_looking_kept": 1, "would_flag": 2}
    assert rep["by_host_source"]["somehost/hook_live"] == {"undecided_no_rule": 1}
    assert rep["host_rollout_sessions_affected"] == {"workbuddy": 1}
    assert "按月分表" not in json.dumps(rep, ensure_ascii=False) and ids["env"] in rep["sample_event_ids"]
    assert state() == before
    only = bf.run(cli(dsn, schema, "--host", "workbuddy"))
    assert only["would_flag_total"] == 1
    # the dry-run connection itself is read-only: a write attempted through it fails
    real = bf.dry_report

    def writing(c, s, a):
        with c.cursor() as cur:
            cur.execute("UPDATE %s.events SET is_automated = true" % s)
        return real(c, s, a)

    bf.dry_report = writing
    try:
        with pytest.raises(Exception, match="read-only"):
            bf.run(cli(dsn, schema))
    finally:
        bf.dry_report = real
    assert state() == before


def test_apply_flags_only_decided_rows_resume_and_rollback(scratch, tmp_path):
    conn, schema, db, add, state, dsn = scratch
    ids = world(add)
    before = state()
    m = str(tmp_path / "m.jsonl")
    with pytest.raises(SystemExit):
        bf.run(cli(dsn, schema, "--apply", "--manifest", m))                       # no --expect-db
    with pytest.raises(SystemExit):
        bf.run(cli(dsn, schema, "--apply", "--expect-db", "not_this", "--manifest", m))
    assert state() == before and not os.path.exists(m)
    first = bf.run(cli(dsn, schema, "--apply", "--expect-db", db, "--manifest", m, "--batch-size", "2", "--max-batches", "1"))
    assert first["updated"] == 2 and not first["complete"]
    second = bf.run(cli(dsn, schema, "--apply", "--expect-db", db, "--manifest", m, "--batch-size", "2"))
    assert first["updated"] + second["updated"] == 5 and second["complete"]
    assert bf.run(cli(dsn, schema, "--apply", "--expect-db", db, "--manifest", m))["updated"] == 0   # idempotent
    after = {r[0]: r for r in state()}
    flagged = {k for k, r in after.items() if r[2]}
    assert flagged == {ids[k] for k in ("env", "agents", "already", "note", "team", "unsplit")}
    for eid, body, auto, tool in before:                                           # only the flag moved
        assert after[eid][1] == body and after[eid][3] == tool
    recs = [json.loads(ln) for ln in open(m)]
    assert recs[0]["type"] == "header" and {r["event_id"] for r in recs if r["type"] == "event"} == flagged - {ids["already"]}
    assert all(r["prior"] == {"is_automated": False} for r in recs if r["type"] == "event")
    assert "按月分表" not in open(m).read()
    # rollback: a dry check, then the real thing
    dry = bf.run(cli(dsn, schema, "--rollback", m))
    assert dry["mode"] == "rollback-dry-run" and dry["would_restore"] == 5
    assert {r[0] for r in state() if r[2]} == flagged
    done = bf.run(cli(dsn, schema, "--rollback", m, "--apply", "--expect-db", db))
    assert done["restored"] == 5
    assert state() == before


def test_apply_skips_a_row_that_stopped_matching_before_the_write(scratch, tmp_path):
    conn, schema, db, add, state, dsn = scratch
    ids = world(add)
    real = bf.dry_report

    def racing(c, s, a):
        out = real(c, s, a)
        with c.cursor() as cur:   # between the scan and the write someone rewrites the row into human text
            cur.execute("UPDATE %s.events SET body = '普通的一句话' WHERE event_id = %%s" % s, (ids["env"],))
        c.commit()
        return out

    bf.dry_report = racing
    try:
        rep = bf.run(cli(dsn, schema, "--apply", "--expect-db", db, "--manifest", str(tmp_path / "m.jsonl")))
    finally:
        bf.dry_report = real
    assert rep["updated"] == 4 and rep["skipped_by_reason"] == {"no_longer_decided_automated": 1}


# ------------------------------------------------------------------ closing review B6: manifest home and a safer rollback
def test_default_manifest_goes_to_the_state_corrections_directory(scratch, tmp_path, monkeypatch):
    conn, schema, db, add, state, dsn = scratch
    world(add)
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path / "state"))
    done = bf.run(cli(dsn, schema, "--apply", "--expect-db", db))                  # no --manifest
    assert done["manifest"].startswith(str(tmp_path / "state" / "corrections")) and os.path.isfile(done["manifest"])
    header = json.loads(open(done["manifest"]).readline())
    assert header["type"] == "header" and header["tool"] == "backfill_is_automated" and header["batch_id"].startswith("events-flag-")


def test_rollback_refuses_a_manifest_from_another_database(scratch, tmp_path):
    conn, schema, db, add, state, dsn = scratch
    world(add)
    m = str(tmp_path / "m.jsonl")
    bf.run(cli(dsn, schema, "--apply", "--expect-db", db, "--manifest", m))
    flagged = [r for r in state() if r[2]]
    lines = open(m).read().splitlines()
    header = json.loads(lines[0])
    header["database"] = "some_other_database"
    other = str(tmp_path / "other.jsonl")
    open(other, "w").write("\n".join([json.dumps(header), *lines[1:]]) + "\n")
    with pytest.raises(SystemExit, match="database"):
        bf.run(cli(dsn, schema, "--rollback", other))
    with pytest.raises(SystemExit, match="database"):
        bf.run(cli(dsn, schema, "--rollback", other, "--apply", "--expect-db", db))
    assert [r for r in state() if r[2]] == flagged


def test_rollback_only_restores_rows_this_batch_flipped_from_false_to_true(scratch, tmp_path):
    conn, schema, db, add, state, dsn = scratch
    ids = world(add)
    m = str(tmp_path / "m.jsonl")
    bf.run(cli(dsn, schema, "--apply", "--expect-db", db, "--manifest", m))
    # a hand-edited or foreign record that claims prior=true for a row (it was already flagged before the batch) must be left alone
    with open(m, "a") as fh:
        fh.write(json.dumps({"type": "event", "event_id": ids["already"], "host": "codex", "source_kind": "native_file", "category": "x", "prior": {"is_automated": True}}) + "\n")
    rep = bf.run(cli(dsn, schema, "--rollback", m, "--apply", "--expect-db", db))
    assert rep["restored"] == 5 and rep["ignored_not_false_to_true"] == 1
    after = {r[0]: r[2] for r in state()}
    assert after[ids["already"]] is True and after[ids["env"]] is False
