"""代打标记与旧测试会话标记：预览不写、执行只改标记、撤销完全复原。数据全为虚构；在测试实例上建临时库，用完即删。"""
import importlib.util
import json
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_typed  # noqa: E402
from test_backfill_is_automated import _dsn  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "mark-test-probe-sessions.py"
_spec = importlib.util.spec_from_file_location("mark_test_probe_sessions", SCRIPT)
probes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probes)

ASK = "请回顾一次虚构的仓库搬迁过程，只做文字说明，不要执行任何工具"
FOLLOW = "重点放在步骤和回退条件上"
UNIT = "00000000-0000-4000-8000-00000000000%d"


# ------------------------------------------------------------------ which sessions
def test_grounds_for_a_test_session():
    sessions = {i: [(ASK, "/w"), (FOLLOW, "/w")] for i in range(3)}
    sessions["other"] = [("帮我把周报第三节改短一点，语气再正式一些，谢谢", "/w")]
    sessions["person_continues"] = [(ASK, "/w"), ("等一下，这个其实是我自己想问的", "/w")]
    sessions["short"] = [("继续", "/w")]
    sessions.update({"short%d" % i: [("继续", "/w")] for i in range(9)})
    found = probes.classify(sessions)
    assert set(found) == {0, 1, 2} and found[0][0] == "repeated_prompts"
    assert probes.classify(sessions, ["/tmp/e2e-*"]) == found
    sessions["folder"] = [("你好", "/tmp/e2e-1")]
    sessions["moved"] = [("你好", "/tmp/e2e-1"), ("换到正事上", "/w")]
    assert set(probes.classify(sessions, ["/tmp/e2e-*"])) == {0, 1, 2, "folder"}


def test_an_opening_shared_by_many_sessions_covers_a_varying_last_question():
    sessions = {i: [(ASK, "/w"), ("第 %s 个各不相同的问题" % "一二三四五"[i], "/w")] for i in range(5)}
    assert {v[0] for v in probes.classify(sessions).values()} == {"repeated_opening"}
    assert not probes.classify({k: sessions[k] for k in range(4)})


# ------------------------------------------------------------------ on a database
@pytest.fixture
def db(tmp_path, monkeypatch):
    dsn = _dsn()
    if not dsn:
        pytest.skip("no test PostgreSQL")
    import psycopg2
    try:
        admin = psycopg2.connect(dsn, connect_timeout=3)
    except Exception:  # noqa: BLE001
        pytest.skip("test PostgreSQL not reachable")
    admin.autocommit = True
    name = "ep_origin_" + uuid.uuid4().hex[:8]
    admin.cursor().execute("CREATE DATABASE %s TEMPLATE template0" % name)
    target = dsn.rsplit("/", 1)[0] + "/" + name
    conn = psycopg2.connect(target)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("""CREATE SCHEMA ep_events;
        CREATE TABLE ep_events.events (event_id text PRIMARY KEY, host text, session_id text, source_kind text, seq int, event_type text,
            role text, body text, project_path text, tool jsonb, occurred_at timestamptz, ingested_at timestamptz DEFAULT now(),
            source_uri text, source_locator text, is_automated bool DEFAULT false, is_sidechain bool DEFAULT false);
        CREATE TABLE ep_events.work_ledger (host text, session_id text, turn_seq int, is_automated bool);
        CREATE TABLE public.documents (id text, bank_id text, retain_params jsonb);
        CREATE TABLE public.memory_units (id uuid, bank_id text, document_id text, fact_type text, metadata jsonb, source_memory_ids uuid[]);""")
    monkeypatch.setattr(probes, "STATE", tmp_path)
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path))
    monkeypatch.delenv("PGOPTIONS", raising=False)

    def event(eid, host, sid, kind, at, body=None, tool=None, **more):
        cur.execute("INSERT INTO ep_events.events (event_id, host, session_id, source_kind, seq, event_type, role, body, tool, occurred_at, "
                    "project_path, source_uri, source_locator) VALUES (%s,%s,%s,'native_file',1,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (eid, host, sid, kind, "user" if kind == "user_message" else "assistant", body, json.dumps(tool) if tool else None, at,
                     more.get("folder"), more.get("uri"), more.get("line")))

    def everything():
        out = []
        for table, order in (("ep_events.events", "event_id"), ("ep_events.work_ledger", "session_id, turn_seq"), ("public.memory_units", "id")):
            cur.execute("SELECT to_jsonb(t)::text FROM %s t ORDER BY %s" % (table, order))
            out.append([r[0] for r in cur.fetchall()])
        return out

    yield target, name, cur, event, everything, tmp_path
    conn.close()
    admin.cursor().execute("DROP DATABASE %s" % name)
    admin.close()


def run(main, capsys, *args):
    assert main(list(args)) == 0
    return json.loads(capsys.readouterr().out)


def test_typed_messages_are_marked_and_restored(db, capsys):
    dsn, name, cur, event, everything, tmp = db
    text = "把这份讲义做成一份教学演示文稿，每页配一张图"
    later = "按人员信息表给每个人填一份登记表，保存成单独的文件"
    line = json.dumps({"message": {"content": [{"type": "tool_use", "input": {"text": "x" * 600 + later}}]}}, ensure_ascii=False)
    (tmp / "agent.jsonl").write_text("{}\n" + line + "\n", encoding="utf-8")
    event("t1", "claude-code", "agent", "tool_call", "2026-12-21 10:00+00", tool={"name": "mcp__computer-use__app_batch", "target": '{"text": "%s"}' % text})
    event("t2", "claude-code", "agent", "tool_call", "2026-12-21 10:01+00", tool={"name": "mcp__computer-use__app_batch", "target": "x" * 500},
          uri=str(tmp / "agent.jsonl"), line="2")
    event("typed", "doubao", "d1", "user_message", "2026-12-21 10:02+00", text)
    event("typed_past_the_stored_head", "workbuddy", "w1", "user_message", "2026-12-21 10:03+00", later)
    event("own", "doubao", "d2", "user_message", "2026-12-21 10:04+00", "怎么删除本机的输入法，我没有找到入口在哪里")
    event("own_next_day", "doubao", "d3", "user_message", "2026-12-22 10:04+00", text)
    before = everything()
    assert run(agent_typed.main, capsys, "--dsn", dsn, "--all")["sessions"] == ["doubao:d1", "workbuddy:w1"]
    assert everything() == before
    done = run(agent_typed.main, capsys, "--dsn", dsn, "--since", "2026-12-01", "--apply", "--expect-db", name)
    assert done["updated"] == 2
    cur.execute("SELECT event_id, tool FROM ep_events.events WHERE is_automated ORDER BY 1")
    assert cur.fetchall() == [("typed", agent_typed.MARK), ("typed_past_the_stored_head", agent_typed.MARK)]
    again = run(agent_typed.main, capsys, "--dsn", dsn, "--all", "--apply")
    assert again["messages"] == 0 and "manifest" not in again
    assert run(agent_typed.main, capsys, "--dsn", dsn, "--rollback", done["manifest"])["restored"] == 2
    assert everything() != before
    run(agent_typed.main, capsys, "--dsn", dsn, "--rollback", done["manifest"], "--apply")
    assert everything() == before


def test_probe_sessions_are_marked_and_restored(db, capsys):
    dsn, name, cur, event, everything, _tmp = db
    for i in range(4):
        event("p%d" % i, "codex", "probe%d" % i, "user_message", "2026-09-03 10:0%d+00" % i, ASK, folder="/w")
        cur.execute("INSERT INTO ep_events.work_ledger VALUES ('codex', %s, 1, false)", ("probe%d" % i,))
    event("late", "codex", "probe3", "user_message", "2026-10-03 10:00+00", "这次是我自己在问", folder="/w")      # lives on: left alone
    event("own", "codex", "own", "user_message", "2026-09-03 11:00+00", "帮我把周报第三节改短一点，语气再正式一些，谢谢", folder="/w")
    cur.execute("INSERT INTO ep_events.work_ledger VALUES ('codex', 'own', 1, false)")
    for doc, sessions in (("d1", "probe0,probe1"), ("d2", "probe2,own"), ("d3", "own")):
        cur.execute("INSERT INTO public.documents VALUES (%s, 'b', %s)", (doc, json.dumps({"metadata": {"session_ids": sessions}})))
    for n, doc, kind, meta, sources in ((1, "d1", "world", {"trust_level": "user", "independent_user_evidence": "true"}, []),
                                        (2, "d2", "world", {}, []), (3, "d3", "world", {}, []),
                                        (4, None, "observation", {}, [1]), (5, None, "observation", {}, [1, 3])):
        cur.execute("INSERT INTO public.memory_units VALUES (%s, 'b', %s, %s, %s, %s::uuid[])",
                    (UNIT % n, doc, kind, json.dumps(meta), [UNIT % s for s in sources]))
    before = everything()
    seen = run(probes.main, capsys, "--dsn", dsn)
    assert (seen["sessions"], seen["memories"], seen["derived_observations"], seen["left_alone_memories_shared_with_other_sessions"]) == (3, 1, 1, 1)
    assert everything() == before
    with pytest.raises(SystemExit):
        probes.main(["--dsn", dsn, "--apply", "--expect-db", "somewhere_else"])
    done = run(probes.main, capsys, "--dsn", dsn, "--apply", "--expect-db", name)["done"]
    assert (done["events"], done["turns"], done["memories"]) == (3, 3, 2)
    cur.execute("SELECT id::text FROM public.memory_units WHERE metadata->>'recall_demoted' = 'true' ORDER BY 1")
    assert [r[0] for r in cur.fetchall()] == [UNIT % 1, UNIT % 4]
    cur.execute("SELECT metadata->>'independent_user_evidence', metadata->>'trust_level' FROM public.memory_units WHERE id = %s", (UNIT % 1,))
    assert cur.fetchone() == ("false", "assistant_unconfirmed")
    cur.execute("SELECT count(*) FROM ep_events.events WHERE is_automated")
    assert cur.fetchone() == (3,)
    assert run(probes.main, capsys, "--dsn", dsn, "--rollback", done["manifest"])["memories"] == 2
    run(probes.main, capsys, "--dsn", dsn, "--rollback", done["manifest"], "--apply", "--expect-db", name)
    assert everything() == before
