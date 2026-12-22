"""inventory.run against a throwaway database filled with fictional rows.

The database is created on the local test PostgreSQL (EP_EVENTS_TEST_DSN, or the pg0 test instance) and
dropped afterwards; without a test server the database tests are skipped. The real profile is never read.
"""
import json
import os
import sys
import uuid

import pytest

psycopg2 = pytest.importorskip("psycopg2")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import envelope  # noqa: E402
import inventory as inv  # noqa: E402

BANK = "demo-bank"


def _dsn():
    if os.environ.get("EP_EVENTS_TEST_DSN"):
        return os.environ["EP_EVENTS_TEST_DSN"]
    info = os.path.expanduser("~/.pg0/instances/hindsight-test/instance.json")
    if not os.path.isfile(info):
        return None
    with open(info) as fh:
        d = json.load(fh)
    return "postgresql://%s:%s@127.0.0.1:%s/%s" % (d["username"], d["password"], d["port"], d["database"])


def _fill(cur):
    cur.execute("CREATE TABLE public.memory_units (id uuid PRIMARY KEY, bank_id text, document_id text, text text, "
                "fact_type text, created_at timestamptz DEFAULT now(), occurred_start timestamptz, "
                "mentioned_at timestamptz, metadata jsonb)")
    cur.execute("CREATE TABLE public.entities (id uuid, bank_id text, canonical_name text, metadata jsonb)")
    cur.execute("CREATE TABLE public.unit_entities (unit_id uuid, entity_id uuid)")
    with open(os.path.join(ROOT, "ddl", "001_init.sql"), encoding="utf-8") as fh:
        cur.execute(fh.read())

    def turn(host, session, seq, at, project, automated=False):
        cur.execute("INSERT INTO ep_events.work_ledger (host, session_id, turn_seq, ledger_version, user_request, "
                    "started_at, time_quality, project_key, status, is_automated) "
                    "VALUES (%s,%s,%s,1,%s,%s,%s,%s,'completed',%s)",
                    (host, session, seq, "虚构请求 %s-%d" % (session, seq), at, "native" if at else "unknown",
                     project, automated))

    for host, session, source in (("codex", "s1", "native_file"), ("codex", "s2", "ep_transcript"),
                                  ("claude-code", "s3", "hook_live"), ("trae", "s4", "document_replay"),
                                  ("", "s5", "native_file")):
        cur.execute("INSERT INTO ep_events.sessions (host, session_id, authoritative_source, sources) "
                    "VALUES (%s,%s,%s,%s)", (host, session, source, [source]))
    for i in range(1, 41):
        turn("codex", "s1", i, "2026-11-%02dT10:%02d:00+08:00" % (10 + i % 5, i), "ep-memory")
    turn("codex", "s1", 41, "2026-11-12T11:00:00+08:00", "ep-memory", automated=True)
    for i in range(1, 4):
        turn("codex", "s2", i, "2026-11-12T12:%02d:00+08:00" % i, None)       # project unknown
    turn("claude-code", "s3", 1, "2026-11-13T09:00:00+08:00", "demo")
    turn("trae", "s4", 1, None, "ep-memory")                                    # time unknown
    turn("", "s5", 1, "2026-11-13T09:30:00+08:00", "demo")                      # host unknown
    for session, host, seq in (("s1", "codex", 1), ("s1", "codex", 41), ("s4", "trae", 1), ("s5", "", 1)):
        cur.execute("INSERT INTO ep_events.ledger_artifacts VALUES (%s,%s,%s,1,%s,'edit')",
                    (host, session, seq, "/work/demo/%s.py" % session))
        cur.execute("INSERT INTO ep_events.ledger_fix_episodes (host, session_id, cmd_signature, fix_turn_seq, "
                    "error_class) VALUES (%s,%s,'pytest',%s,'test_fail')", (host, session, seq))

    def fact(text, project, host, bank=BANK, document_id="doc-1", day=12):
        cur.execute("INSERT INTO public.memory_units (id, bank_id, document_id, text, fact_type, occurred_start, metadata) "
                    "VALUES (%s,%s,%s,%s,'world',%s,%s)",
                    (str(uuid.uuid4()), bank, document_id, text, "2026-11-%02dT08:00:00+08:00" % day,
                     json.dumps({"project": project, "origin_agent": host, "source_role": "user"})))

    for i in range(25):
        fact("虚构事实 %d" % i, "/work/ep-memory", "codex", day=10 + i % 5)
    fact("虚构事实 0", "/work/ep-memory", "codex", document_id="v2-replayed", day=14)   # same text again
    fact("虚构事实 甲", "/work/New-Chat", "codex,claude-code")
    fact("虚构事实 乙", "/work/new-chat/", "claude-code")
    fact("虚构事实 丙", "/work/New-Chat-2", "claude-code")                             # tail differs
    fact("虚构事实 丁", "/work/New-Chat", "codex", bank="another-bank")                # other bank


@pytest.fixture(scope="module")
def inventory_env(tmp_path_factory):
    dsn = _dsn()
    if not dsn:
        pytest.skip("no test PostgreSQL")
    try:
        admin = psycopg2.connect(dsn, connect_timeout=3)
    except psycopg2.OperationalError:
        pytest.skip("test PostgreSQL not reachable")
    admin.autocommit = True
    name = "ep_inventory_test_" + uuid.uuid4().hex[:8]
    with admin.cursor() as cur:
        cur.execute("CREATE DATABASE %s TEMPLATE template0" % name)
    try:
        test_dsn = dsn.rsplit("/", 1)[0] + "/" + name
        conn = psycopg2.connect(test_dsn)
        try:
            with conn.cursor() as cur:
                _fill(cur)
            conn.commit()
        finally:
            conn.close()
        env = tmp_path_factory.mktemp("inventory") / "profile.env"
        env.write_text("EVOLVING_PROFILE_API_DATABASE_URL=%s\n"
                       "EVOLVING_PROFILE_API_SOURCE_SEARCH_BANKS=%s\n" % (test_dsn, BANK))
        yield str(env)
    finally:
        with admin.cursor() as cur:
            cur.execute("DROP DATABASE IF EXISTS %s WITH (FORCE)" % name)
        admin.close()


@pytest.fixture
def db(inventory_env, monkeypatch):
    monkeypatch.setattr(envelope, "ENV_FILE", inventory_env)


def test_unknown_param_errors():
    r = inv.run({"bogus": 1})
    assert r == {"error": "unknown_param", "name": "bogus"}


def test_page_size_over_limit_errors():
    assert inv.run({"page_size": 51})["error"] == "page_size_too_large"


def test_paging_sums_to_total(db):
    p = {"scope": ["turns", "facts"], "detail": "titles", "page_size": 50,
         "time": {"from": "2026-11-10", "to": "2026-11-15"}}
    r = inv.run(p)
    total = sum(r["total_matched"].values())
    # 41 turns of s1 less the automated one, 3 of s2, s3, s5 (s4 has no time); 28 distinct facts of this bank
    assert r["total_matched"] == {"turns": 45, "facts": 28}
    seen = r["returned"]
    ids = [x["id"] for x in r["rows"]]
    while r["next_cursor"]:
        r = inv.run({"cursor": r["next_cursor"]})
        assert "error" not in r
        seen += r["returned"]
        ids += [x["id"] for x in r["rows"]]
    assert seen == total
    assert len(ids) == len(set(ids)) == total


def test_group_sum_equals_total(db):
    r = inv.run({"scope": ["turns", "artifacts"], "group_by": ["day"], "detail": "counts"})
    assert sum(g["count"] for g in r["groups"]) == sum(r["total_matched"].values())


def test_unknown_policy_partition(db):
    base = {"scope": ["turns"], "hosts": ["codex"], "projects": ["ep-memory", "zzz-none"]}
    sep = inv.run(dict(base, unknown_policy="separate"))
    exc = inv.run(dict(base, unknown_policy="exclude"))
    inc = inv.run(dict(base, unknown_policy="include"))
    unk = sum(sep["unknown_buckets"].values())
    assert sep["total_matched"] == exc["total_matched"]
    # rows null on host or project are counted per field; single field check keeps the sum exact
    one = {"scope": ["turns"], "projects": ["ep-memory"]}
    s1 = inv.run(dict(one, unknown_policy="separate"))
    i1 = inv.run(dict(one, unknown_policy="include"))
    assert s1["total_matched"]["turns"] + s1["unknown_buckets"]["project"] == i1["total_matched"]["turns"]
    assert unk > 0 and inc["total_matched"]["turns"] >= sep["total_matched"]["turns"]
    f1 = {"scope": ["turns", "artifacts", "fix_episodes"], "hosts": ["codex"]}
    s2 = inv.run(dict(f1, unknown_policy="separate"))
    i2 = inv.run(dict(f1, unknown_policy="include"))
    assert sum(s2["total_matched"].values()) + s2["unknown_buckets"]["host"] == sum(i2["total_matched"].values())


def test_facts_before_dedup_not_smaller(db):
    r = inv.run({"scope": ["facts"], "hosts": ["codex"]})
    assert r["receipt"]["before_dedup"] == r["total_matched"]["facts"] + 1  # one text stored twice
    assert "no_event_source" in r["receipt"]


def test_cursor_with_other_condition_errors(db):
    r = inv.run({"scope": ["turns"], "detail": "titles", "page_size": 5})
    assert r["next_cursor"]
    bad = inv.run({"cursor": r["next_cursor"], "scope": ["facts"]})
    assert bad["error"] == "cursor_conflict"


def test_connection_is_read_only(db):
    conn = inv.open_readonly()
    try:
        with conn.cursor() as cur:
            with pytest.raises(psycopg2.errors.ReadOnlySqlTransaction):
                cur.execute("INSERT INTO ep_events.summaries DEFAULT VALUES")
    finally:
        conn.rollback()
        conn.close()


def test_automated_filter_only_on_turns(db):
    a = inv.run({"scope": ["artifacts", "fix_episodes"]})
    b = inv.run({"scope": ["artifacts", "fix_episodes"], "include_automated": True})
    assert a["total_matched"] == b["total_matched"]
    assert "automated" not in a["receipt"]["excluded"] or a["receipt"]["excluded"]["automated"] == 0
    t = inv.run({"scope": ["turns"]})
    assert "automated" in t["receipt"]["excluded"]


def test_source_fidelity_marks_and_distribution(db):
    r = inv.run({"scope": ["turns", "artifacts"], "detail": "rows", "page_size": 50})
    dist = r["receipt"]["source_distribution"]
    assert set(dist) >= {"native_file", "hook_live", "ep_transcript", "document_replay"}
    assert sum(dist.values()) == sum(r["total_matched"].values())
    assert all("source_incomplete" in x and "authoritative_source" in x for x in r["rows"])
    low = inv.run({"scope": ["turns"], "detail": "counts"})["receipt"]["source_distribution"]
    assert inv.run({"scope": ["turns"]})["receipt"]["source_incomplete"] == low["ep_transcript"] + low["document_replay"]


def test_fix_episodes_flagged_unaccepted(db):
    r = inv.run({"scope": ["fix_episodes"], "detail": "rows"})
    assert "fix_episodes" in r["receipt"]["unaccepted_scopes"]
    assert any("未验收" in n for n in r["receipt"]["notes"])
    assert "unaccepted_scopes" not in inv.run({"scope": ["turns"]})["receipt"] or \
        "fix_episodes" not in inv.run({"scope": ["turns"]})["receipt"]["unaccepted_scopes"]


def test_time_window_null_started_at_goes_to_unknown_bucket(db):
    base = {"scope": ["turns"], "time": {"from": "2026-11-01", "to": "2026-11-20"}, "include_automated": True}
    sep = inv.run(dict(base, unknown_policy="separate"))
    inc = inv.run(dict(base, unknown_policy="include"))
    assert sep["unknown_buckets"]["time"] == 1
    assert sep["total_matched"]["turns"] + sep["unknown_buckets"]["time"] == inc["total_matched"]["turns"]


def test_facts_project_matches_path_tail_exactly(db):
    r = inv.run({"scope": ["facts"], "projects": ["New-Chat"], "detail": "rows", "page_size": 50})
    assert r["receipt"]["project_match"] == "path_tail"
    assert any("路径末段" in n for n in r["receipt"]["notes"])
    assert r["total_matched"]["facts"] == 2  # not New-Chat-2, not the other bank
    for x in r["rows"]:
        assert x["project"].rstrip("/").split("/")[-1].lower() == "new-chat"


def test_facts_host_list_element_match_receipt(db):
    r = inv.run({"scope": ["facts"], "hosts": ["codex"]})
    assert r["receipt"]["host_match"] == "list_element"
    both = inv.run({"scope": ["facts"], "hosts": ["claude-code"], "detail": "rows", "page_size": 50})
    assert both["total_matched"]["facts"] == 3  # one of them lists two hosts
