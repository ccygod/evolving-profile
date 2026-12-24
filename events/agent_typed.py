#!/usr/bin/env python3
"""Mark stored user messages that another agent typed into an app (computer use), so they stop counting as the person's.

An app operated by an agent records the typed text as an ordinary user message; its own transcript cannot tell.
The ledger can: it also holds the agent's typing action, moments before or just after
(``message_origin.typed_by_agent``, the same rule the ledger bridge uses). A match gets ``is_automated = true``
and ``tool.entered_by = "another_agent"``. The work ledger then files the turn as an agent's request; the Bank
bridge and the summary rollouts still read it, labelled as not the person's words. Text is never changed.

    python agent_typed.py --since 2026-12-20            # preview (read-only)
    python agent_typed.py --all --show                  # preview over everything, with the head of each text
    python agent_typed.py --since ... --apply [--expect-db NAME]
    python agent_typed.py --rollback MANIFEST [--apply]

The scheduled events sync runs it with --since ... --apply after the adapters and before ledger.py, which then
rebuilds those sessions. After an --all run rebuild the listed sessions with ``ledger.py --session HOST:ID``.
Every --apply that changes something writes a manifest with the prior values to <state root>/corrections/.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from collections import Counter
from itertools import islice

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from adapters._common import origin  # noqa: E402

#: Apps an agent can operate through the screen and whose messages the ledger holds.
HOSTS = ("antigravity", "doubao", "workbuddy", "trae", "codex")
SOURCES = ("native_file", "hook_live")
STORED_CHARS = 500
MARK = {"entered_by": origin.ENTERED_BY_AGENT}


def full_input(target, source_uri, locator):
    """The whole typed text of one action. The ledger keeps 500 characters of a tool input; a batch that fills in
    several fields, or several apps, says the rest only in the transcript line it came from."""
    if len(target) < STORED_CHARS or not str(locator or "").isdigit() or not str(source_uri or "").endswith(".jsonl"):
        return target
    try:
        with open(source_uri, encoding="utf-8", errors="replace") as fh:
            line = next(islice(fh, int(locator) - 1, None), "")
        blocks = (json.loads(line).get("message") or {}).get("content")
        return target + "\n" + "\n".join(json.dumps(b.get("input"), ensure_ascii=False) for b in blocks
                                         if isinstance(b, dict) and b.get("type") == "tool_use")
    except (OSError, ValueError, TypeError, AttributeError):
        return target           # transcript gone or changed: what the ledger kept still counts


def find(conn, since=None, hosts=HOSTS):
    """[(event_id, host, session_id, occurred_at, body, prior is_automated, prior tool)] of messages to mark."""
    with conn.cursor() as cur:
        cur.execute("SELECT session_id, occurred_at, tool->>'target', source_uri, source_locator FROM ep_events.events WHERE event_type = 'tool_call' "
                    "AND occurred_at IS NOT NULL AND tool->>'name' ~* %s AND (%s::timestamptz IS NULL OR occurred_at > %s::timestamptz) "
                    "ORDER BY occurred_at", (origin.TYPING_TOOL_SQL, since, since and since - dt.timedelta(days=1)))
        actions = [(sid, at, full_input(target, uri, line)) for sid, at, target, uri, line in cur.fetchall() if target]
        if not actions:
            return []
        cur.execute("SELECT event_id, host, session_id, occurred_at, body, is_automated, tool FROM ep_events.events "
                    "WHERE event_type = 'user_message' AND role = 'user' AND host = ANY(%s) AND source_kind = ANY(%s) "
                    "AND NOT is_automated AND NOT is_sidechain AND body IS NOT NULL "
                    "AND occurred_at BETWEEN %s AND %s AND (%s::timestamptz IS NULL OR ingested_at > %s::timestamptz) ORDER BY occurred_at",
                    (list(hosts), list(SOURCES), actions[0][1] - origin.TYPED_AFTER, actions[-1][1] + origin.TYPED_BEFORE, since, since))
        rows = cur.fetchall()
    found = []
    for row in rows:
        near = [(at, target) for sid, at, target in actions
                if sid != row[2] and row[3] - origin.TYPED_BEFORE <= at <= row[3] + origin.TYPED_AFTER]
        if near and origin.typed_by_agent([(row[0], row[3], row[4])], near):
            found.append(row)
    return found


def manifest_path():
    root = os.path.expanduser(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or "~/.evolving-profile")
    return os.path.join(root, "corrections", "events-agent-typed-%s.jsonl" % dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))


def apply(conn, rows, db, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "x", encoding="utf-8") as fh:       # the prior values are on disk before anything changes
        fh.write(json.dumps({"type": "header", "tool": "agent_typed", "database": db}) + "\n")
        for r in rows:
            fh.write(json.dumps({"type": "event", "event_id": r[0], "host": r[1], "session_id": r[2],
                                 "prior": {"is_automated": r[5], "tool": r[6]}}, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    with conn.cursor() as cur:
        cur.execute("UPDATE ep_events.events SET is_automated = true, tool = coalesce(tool, '{}'::jsonb) || %s::jsonb "
                    "WHERE event_id = ANY(%s) AND NOT is_automated", (json.dumps(MARK), [r[0] for r in rows]))
        done = cur.rowcount
    conn.commit()
    return done


def rollback(conn, path, db, write):
    records = [json.loads(line) for line in open(path, encoding="utf-8") if line.strip()]
    header = records.pop(0) if records else {}
    if header.get("tool") != "agent_typed" or header.get("database") != db:
        raise SystemExit("not an agent_typed manifest of database %r" % db)
    done = 0
    with conn.cursor() as cur:
        for rec in records:
            prior = rec["prior"]
            args = (rec["event_id"], origin.ENTERED_BY_AGENT)
            if write:
                cur.execute("UPDATE ep_events.events SET is_automated = %s, tool = %s::jsonb WHERE event_id = %s AND tool->>'entered_by' = %s",
                            (prior["is_automated"], None if prior["tool"] is None else json.dumps(prior["tool"], ensure_ascii=False)) + args)
                done += cur.rowcount
            else:
                cur.execute("SELECT count(*) FROM ep_events.events WHERE event_id = %s AND tool->>'entered_by' = %s", args)
                done += cur.fetchone()[0]
    conn.commit()
    return {"mode": "rollback" if write else "rollback-preview", "in_manifest": len(records), "restored": done,
            "sessions": sorted({"%s:%s" % (r["host"], r["session_id"]) for r in records})}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dsn", default=os.environ.get("EP_EVENTS_DSN"), help="Default: the API env file (envelope.connect).")
    p.add_argument("--since", help="Only messages ingested after this date.")
    p.add_argument("--all", action="store_true")
    p.add_argument("--host", action="append", choices=HOSTS)
    p.add_argument("--show", action="store_true", help="Print the first 40 characters of each text.")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--expect-db")
    p.add_argument("--rollback", metavar="MANIFEST")
    a = p.parse_args(argv)
    if not (a.since or a.all or a.rollback):
        p.error("choose --since, --all or --rollback")
    import envelope
    if a.dsn:
        import psycopg2
        conn = psycopg2.connect(a.dsn)
    else:
        conn = envelope.connect()
    try:
        with conn.cursor() as cur:
            cur.execute("select current_database()")
            db = cur.fetchone()[0]
            if not a.apply:
                cur.execute("SET default_transaction_read_only = on")
        conn.commit()
        if a.apply and a.expect_db and a.expect_db != db:
            raise SystemExit("connected to %r, expected %r" % (db, a.expect_db))
        if a.rollback:
            out = rollback(conn, a.rollback, db, a.apply)
        else:
            since = dt.datetime.fromisoformat(a.since).astimezone(dt.timezone.utc) if a.since else None
            rows = find(conn, since, tuple(a.host or HOSTS))
            out = {"mode": "apply" if a.apply else "preview", "database": db, "messages": len(rows),
                   "by_host": dict(Counter(r[1] for r in rows)), "sessions": sorted({"%s:%s" % (r[1], r[2]) for r in rows})}
            if a.show:
                out["rows"] = [[r[1], r[2], r[3].isoformat(), " ".join(r[4].split())[:40]] for r in rows]
            if a.apply and rows:
                out["manifest"] = manifest_path()
                out["updated"] = apply(conn, rows, db, out["manifest"])
        print(json.dumps(out, ensure_ascii=False))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
