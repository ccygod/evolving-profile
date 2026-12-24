#!/usr/bin/env python3
"""Mark old automated test sessions that the ledger still files as the person's own (preview by default).

Before EP_SYNTHETIC_TYPE existed, test scripts drove Codex with fixed questions and nothing recorded that. A
session is listed only on one of these grounds, and any other session is left alone:

  repeated_prompts   every message in it was sent word for word in at least 3 sessions within the window, and the
                     first is a full sentence (20 letters or more, so "continue" or "hello" proves nothing)
  repeated_opening   its first message, a full sentence, opened at least 5 sessions within the window
  test_folder        it ran in a folder declared for tests: codex.json (retainExcludedCwds, diagnosticCwds) or --folder

--apply changes only labels, and writes the prior values to a manifest first:
  ep_events.events / work_ledger   is_automated = true
  memory_units.metadata            recall_demoted, trust_level and ep_source_authority as for an unconfirmed assistant
                                   statement, not independent user evidence, ep_test_probe_batch = batch id.
                                   Only memories whose document holds nothing but listed sessions, and
                                   observations drawn from such memories alone. Nothing is deleted or rewritten.

    python mark-test-probe-sessions.py [--from 2026-08-30] [--to 2026-09-05] [--folder '/private/tmp/some-test-*'] [--show]
    python mark-test-probe-sessions.py ... --apply --expect-db NAME        (after reading the preview)
    python mark-test-probe-sessions.py ... --except SESSION_ID             (leave one out; repeatable)
    python mark-test-probe-sessions.py --rollback MANIFEST [--apply --expect-db NAME]
"""
import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

STATE = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
MIN_LETTERS, SAME_PROMPT, SAME_OPENING = 20, 3, 5
DEMOTED = {"recall_demoted": True, "trust_level": "assistant_unconfirmed", "ep_source_authority": "assistant_unconfirmed",
           "ep_source_authority_basis": "test_probe_session"}
EVIDENCE = "independent_user_evidence"


def letters(text):
    return re.sub(r"[\W_]+", "", str(text or ""))


def declared_folders(path=None):
    try:
        config = json.loads((path or STATE / "codex.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [str(p) for key in ("retainExcludedCwds", "diagnosticCwds") for p in config.get(key) or []]


def classify(sessions, folders=()):
    """{session: (ground, detail)}. ``sessions``: {key: [(text, folder), ...]} in the order they were said."""
    seen_in, opened = defaultdict(set), Counter()
    for key, said in sessions.items():
        for text, _folder in said:
            seen_in[letters(text)].add(key)
        opened[letters(said[0][0])] += 1
    found = {}
    for key, said in sessions.items():
        first = letters(said[0][0])
        counts = [len(seen_in[letters(text)]) for text, _folder in said]
        if len(first) >= MIN_LETTERS and min(counts) >= SAME_PROMPT:
            found[key] = ("repeated_prompts", "each sent in %d sessions or more" % min(counts))
        elif len(first) >= MIN_LETTERS and opened[first] >= SAME_OPENING:
            found[key] = ("repeated_opening", "opens %d sessions" % opened[first])
        elif all(any(fnmatch.fnmatch(folder or "", f) for f in folders) for _text, folder in said):
            found[key] = ("test_folder", said[0][1])
    return found


def load(cur, start, end):
    cur.execute("SELECT host, session_id, body, project_path FROM ep_events.events WHERE event_type = 'user_message' "
                "AND source_kind = 'native_file' AND host = 'codex' AND NOT is_automated AND NOT is_sidechain "
                "AND coalesce(body, '') <> '' AND occurred_at >= %s AND occurred_at < %s ORDER BY occurred_at, seq", (start, end))
    sessions = {}
    for host, sid, body, folder in cur.fetchall():
        sessions.setdefault((host, sid), []).append((body, folder))
    # A session that also has messages outside the window is somebody's real conversation, not a test run.
    cur.execute("SELECT DISTINCT host, session_id FROM ep_events.events WHERE event_type = 'user_message' AND host = 'codex' "
                "AND NOT is_automated AND session_id = ANY(%s) AND (occurred_at < %s OR occurred_at >= %s)",
                ([sid for _host, sid in sessions], start, end))
    for key in cur.fetchall():
        sessions.pop(tuple(key), None)
    return sessions


def memories(cur, session_ids):
    """(unit ids to demote, units in documents shared with other sessions: counted, left alone)."""
    cur.execute("SELECT m.id::text, d.retain_params->'metadata'->>'session_ids' FROM public.memory_units m JOIN public.documents d "
                "ON d.id = m.document_id AND d.bank_id = m.bank_id WHERE string_to_array(replace(d.retain_params->'metadata'->>'session_ids', ' ', ''), ',') && %s",
                (session_ids,))
    wanted, units, mixed = set(session_ids), set(), 0
    for unit, ids in cur.fetchall():
        if set(ids.replace(" ", "").split(",")) <= wanted:
            units.add(unit)
        else:
            mixed += 1
    cur.execute("SELECT id::text FROM public.memory_units WHERE fact_type = 'observation' AND cardinality(source_memory_ids) > 0 "
                "AND source_memory_ids <@ %s::uuid[]", (sorted(units),))
    derived = {r[0] for r in cur.fetchall()} - units
    return sorted(units), sorted(derived), mixed


def apply(conn, keys, units, path, db, batch):
    path.parent.mkdir(parents=True, exist_ok=True)
    sids = [sid for _host, sid in keys]
    marks = {**DEMOTED, "ep_test_probe_batch": batch}
    with conn.cursor() as cur, path.open("x", encoding="utf-8") as out:
        write = lambda row: out.write(json.dumps(row, ensure_ascii=False) + "\n")  # noqa: E731
        write({"type": "header", "tool": "mark-test-probe-sessions", "database": db, "batch": batch, "sessions": sids})
        cur.execute("SELECT event_id FROM ep_events.events WHERE host = 'codex' AND session_id = ANY(%s) AND event_type = 'user_message' "
                    "AND NOT is_automated FOR UPDATE", (sids,))
        events = [r[0] for r in cur.fetchall()]
        write({"type": "events", "ids": events})
        cur.execute("SELECT session_id, turn_seq FROM ep_events.work_ledger WHERE host = 'codex' AND session_id = ANY(%s) "
                    "AND NOT is_automated FOR UPDATE", (sids,))
        turns = [list(r) for r in cur.fetchall()]
        write({"type": "turns", "ids": turns})
        cur.execute("SELECT id::text, metadata FROM public.memory_units WHERE id = ANY(%s::uuid[]) FOR UPDATE", (units,))
        rows = [(unit, meta if isinstance(meta, dict) else json.loads(meta)) for unit, meta in cur.fetchall()]
        for unit, meta in rows:
            write({"type": "unit", "id": unit, "prior": {k: meta[k] for k in (*marks, EVIDENCE) if k in meta}})
        out.flush()
        os.fsync(out.fileno())                      # prior values are on disk before the commit
        cur.execute("UPDATE ep_events.events SET is_automated = true WHERE event_id = ANY(%s)", (events,))
        for sid, turn in turns:
            cur.execute("UPDATE ep_events.work_ledger SET is_automated = true WHERE host = 'codex' AND session_id = %s AND turn_seq = %s", (sid, turn))
        for unit, meta in rows:
            change = {**marks, **({EVIDENCE: "false"} if EVIDENCE in meta else {})}
            cur.execute("UPDATE public.memory_units SET metadata = metadata || %s::jsonb WHERE id = %s::uuid", (json.dumps(change), unit))
    conn.commit()
    return {"events": len(events), "turns": len(turns), "memories": len(rows), "manifest": str(path)}


def rollback(conn, path, db, write):
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    header = rows[0] if rows else {}
    if header.get("tool") != "mark-test-probe-sessions" or header.get("database") != db:
        raise SystemExit("not a manifest of this tool for database %r" % db)
    keys, done = [*DEMOTED, "ep_test_probe_batch", EVIDENCE], Counter()
    with conn.cursor() as cur:
        for row in rows[1:]:
            if row["type"] == "events":
                done["events"] += len(row["ids"])
                if write:
                    cur.execute("UPDATE ep_events.events SET is_automated = false WHERE event_id = ANY(%s)", (row["ids"],))
            elif row["type"] == "turns":
                done["turns"] += len(row["ids"])
                for sid, turn in row["ids"] if write else ():
                    cur.execute("UPDATE ep_events.work_ledger SET is_automated = false WHERE host = 'codex' AND session_id = %s AND turn_seq = %s", (sid, turn))
            else:                                   # only units this batch marked and nothing re-marked since
                where = "WHERE id = %s::uuid AND metadata->>'ep_test_probe_batch' = %s"
                if write:
                    cur.execute("UPDATE public.memory_units SET metadata = (metadata - %s::text[]) || %s::jsonb " + where,
                                (keys, json.dumps(row["prior"], ensure_ascii=False), row["id"], header["batch"]))
                    done["memories"] += cur.rowcount
                else:
                    cur.execute("SELECT count(*) FROM public.memory_units " + where, (row["id"], header["batch"]))
                    done["memories"] += cur.fetchone()[0]
    conn.commit()
    return {"mode": "rollback" if write else "rollback-preview", "batch": header["batch"], **done}


def connect(dsn=None):
    import psycopg2
    if not dsn:
        for line in (STATE / "profiles" / "evolving-profile-api.env").read_text(encoding="utf-8").splitlines():
            if line.startswith("EVOLVING_PROFILE_API_DATABASE_URL="):
                dsn = line.split("=", 1)[1]
    return psycopg2.connect(dsn)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dsn")
    p.add_argument("--from", dest="start", default="2026-08-30")
    p.add_argument("--to", dest="end", default="2026-09-05", help="exclusive")
    p.add_argument("--folder", action="append", default=[], help="A test folder (shell pattern); repeatable.")
    p.add_argument("--except", dest="keep", action="append", default=[], metavar="SESSION_ID")
    p.add_argument("--show", action="store_true", help="List every session with its ground and the head of its messages.")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--expect-db")
    p.add_argument("--rollback", type=Path, metavar="MANIFEST")
    a = p.parse_args(argv)
    conn = connect(a.dsn)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            db = cur.fetchone()[0]
            if a.apply and a.expect_db != db:
                raise SystemExit("connected to %r; --apply needs --expect-db equal to it" % db)
            if not a.apply:
                cur.execute("SET default_transaction_read_only = on")
        conn.commit()
        if a.rollback:
            out = rollback(conn, a.rollback, db, a.apply)
        else:
            with conn.cursor() as cur:
                sessions = load(cur, a.start, a.end)
                found = {k: v for k, v in classify(sessions, [*declared_folders(), *a.folder]).items() if k[1] not in a.keep}
                units, derived, mixed = memories(cur, [sid for _host, sid in found])
            conn.rollback()
            out = {"mode": "apply" if a.apply else "preview", "database": db, "window": [a.start, a.end], "sessions_in_window": len(sessions),
                   "sessions": len(found), "by_ground": dict(Counter(g for g, _d in found.values())),
                   "messages": sum(len(sessions[k]) for k in found), "memories": len(units), "derived_observations": len(derived),
                   "left_alone_memories_shared_with_other_sessions": mixed}
            if a.show:
                out["list"] = [{"session": k[1], "ground": g, "detail": d, "messages": [" ".join(t.split())[:60] for t, _f in sessions[k]]}
                               for k, (g, d) in found.items()]
            if a.apply and found:
                batch = "test-probe-" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                out["done"] = apply(conn, sorted(found), units + derived, STATE / "corrections" / (batch + ".jsonl"), db, batch)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
