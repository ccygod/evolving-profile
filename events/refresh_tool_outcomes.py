#!/usr/bin/env python3
"""One-off: give stored tool events the outcome, target and call id the adapters now read (EP 7.0).

Events are inserted with ``ON CONFLICT DO NOTHING``, so rows stored before host-adapter/lib/tool_outcome.py keep what the
old parsers made of them, and ledger.py cannot recover it: the result text is not stored. This translates the original
transcripts again and updates ``tool`` of the tool_call / tool_result rows with the same event id. No other column is
written, no row is added or removed. Sessions whose tool rows were archived have nothing to update and are left alone.

    python refresh_tool_outcomes.py --expect-db NAME [--hosts codex,workbuddy] [--since YYYY-MM-DD]   # preview, read-only
    python refresh_tool_outcomes.py --expect-db NAME --apply [--backup f.jsonl]
    python refresh_tool_outcomes.py --expect-db NAME --rollback f.jsonl [--apply]

``--apply`` writes the old values to ``--backup`` first (default <state root>/corrections/tool-outcomes-<UTC>.jsonl, mode
0600, fsynced), updates everything in one transaction, then rebuilds the ledger of the changed sessions through
ledger.run_sessions (what ``ledger.py --session`` calls). Rollback restores only rows still holding what this tool wrote
and rebuilds the same sessions. The output has counts only, never message or command text.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import envelope  # noqa: E402
import replay  # noqa: E402
from adapters import antigravity, claude_native, codex, doubao, workbuddy  # noqa: E402

PARSERS = {"codex": codex, "workbuddy": workbuddy, "antigravity": antigravity, "doubao": doubao, "claude-code": claude_native}
DEFAULT_HOSTS = "codex,workbuddy,antigravity,doubao"
#: what the ledger reads; rows that differ in nothing here are not rewritten
FIELDS = ("name", "call_id", "target", "files", "ok", "exit_code", "error_class", "error_head")
SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def original(uri):
    """The file a row came from, wherever it is now: Codex compresses old rollouts, Antigravity has an uncut twin."""
    if os.path.basename(uri) == "transcript.jsonl":
        full = os.path.join(os.path.dirname(uri), "transcript_full.jsonl")
        if os.path.isfile(full) and os.path.getsize(full) > 0:
            return full
    for path in (uri, uri + ".zst", uri[:-4] if uri.endswith(".zst") else uri):
        if os.path.isfile(path):
            return path
    return None


def parsed_tools(host, files, wanted):
    """{event_id: tool} for the wanted tool events of these transcripts, and how many files could not be read."""
    out, failed = {}, 0
    for path in files:
        try:
            for row in PARSERS[host].parse(path, stats={}):
                if row["event_type"] in ("tool_call", "tool_result") and row.get("session_id"):
                    row = replay.finish_row(row, None)
                    if row["event_id"] in wanted:
                        out[row["event_id"]] = row["tool"]
        except (OSError, ValueError, replay.subprocess.CalledProcessError):
            failed += 1
    return out, failed


def verdict(tool):
    return {True: "ok", False: "failed"}.get(tool.get("ok")) or tool.get("error_class") or "unknown"


def plan(stored, parsed):
    """stored: {event_id: (session_id, event_type, tool)}. Returns (changes, counts)."""
    changes, counts = [], Counter()
    for event_id, (sid, kind, old) in stored.items():
        old = old or {}
        new = parsed.get(event_id)
        counts["rows"] += 1
        if new is None:
            counts["original_missing"] += 1
        merged = {**old, **new} if new is not None else old
        if kind == "tool_result":
            counts["before_" + verdict(old)] += 1
            counts["after_" + verdict(merged)] += 1
        if any(old.get(k) != merged.get(k) for k in FIELDS):
            counts["change"] += 1
            changes.append({"event_id": event_id, "session_id": sid, "tool": old, "new_tool": merged})
    return changes, counts


def load(cur, schema, host, since):
    cur.execute("SELECT event_id, session_id, event_type, tool, source_uri FROM %s.events WHERE host=%%s AND source_kind='native_file' "
                "AND event_type IN ('tool_call','tool_result') AND (%%s::timestamptz IS NULL OR occurred_at >= %%s::timestamptz)"
                % schema, (host, since, since))
    stored, uris = {}, set()
    for event_id, sid, kind, tool, uri in cur.fetchall():
        stored[event_id] = (sid, kind, tool)
        uris.add(uri)
    return stored, sorted(u for u in uris if u)


def write_backup(path, database, schema, changes):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)      # never overwrite an earlier backup
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "header", "tool": "refresh_tool_outcomes", "database": database, "schema": schema,
                             "rows": len(changes)}) + "\n")
        for change in changes:
            fh.write(json.dumps(change, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def rebuild(conn, sessions):
    """Rebuild the ledger of these (host, session_id) pairs; it is derived from the events alone."""
    import ledger
    with conn.cursor() as cur:
        cur.execute("SELECT host, session_id, authoritative_source FROM ep_events.sessions WHERE (host, session_id) IN "
                    "(SELECT * FROM unnest(%s::text[], %s::text[])) ORDER BY 1,2",
                    ([h for h, _ in sessions], [s for _, s in sessions]))
        rows = cur.fetchall()
    return len(ledger.run_sessions(conn, rows, dt.datetime.now(dt.timezone.utc)))


def rollback(cur, schema, database, path, apply):
    with open(path, encoding="utf-8") as fh:
        head, *rows = [json.loads(line) for line in fh if line.strip()]
    if (head.get("database"), head.get("schema")) != (database, schema) or head.get("rows") != len(rows):
        raise SystemExit("backup belongs to another database/schema or is incomplete")
    counts, sessions = Counter(rows=len(rows)), set()
    for row in rows:
        cur.execute("SELECT 1 FROM %s.events WHERE event_id=%%s AND tool = %%s::jsonb" % schema,
                    (row["event_id"], json.dumps(row["new_tool"])))
        if not cur.fetchone():
            counts["skipped_not_ours"] += 1
            continue
        counts["restore"] += 1
        sessions.add((row["host"], row["session_id"]))
        if apply:
            cur.execute("UPDATE %s.events SET tool=%%s::jsonb WHERE event_id=%%s" % schema, (json.dumps(row["tool"]), row["event_id"]))
    return dict(counts), sessions


def run(args):
    if not SCHEMA_RE.match(args.schema):
        raise SystemExit("bad schema name")
    hosts = [h.strip() for h in args.hosts.split(",") if h.strip()]
    if set(hosts) - set(PARSERS):
        raise SystemExit("unknown host in --hosts")
    if args.dsn:
        import psycopg2
        conn = psycopg2.connect(args.dsn)
    else:
        conn = envelope.connect()
    try:
        conn.set_session(readonly=not args.apply)
        cur = conn.cursor()
        cur.execute("SELECT current_database()")
        database = cur.fetchone()[0]
        if database != args.expect_db:
            raise SystemExit("connected to %r, expected %r" % (database, args.expect_db))
        report = {"mode": "apply" if args.apply else "dry-run", "database": database, "schema": args.schema}
        if args.rollback:
            report["rollback"], sessions = rollback(cur, args.schema, database, args.rollback, args.apply)
        else:
            changes, sessions, report["hosts"] = [], set(), {}
            for host in hosts:
                stored, uris = load(cur, args.schema, host, args.since)
                files = {original(u) for u in uris}
                parsed, failed = parsed_tools(host, sorted(f for f in files if f), stored)
                found, counts = plan(stored, parsed)
                touched = {(host, c["session_id"]) for c in found}
                changes += [{**c, "host": host} for c in found]
                sessions |= touched
                report["hosts"][host] = {**counts, "sessions": len(touched), "files": len(uris), "files_gone": sum(original(u) is None for u in uris),
                                         "files_unreadable": failed}
            if args.apply and changes:
                report["backup"] = args.backup or os.path.join(
                    os.path.expanduser(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or "~/.evolving-profile"), "corrections",
                    "tool-outcomes-%s.jsonl" % dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
                write_backup(report["backup"], database, args.schema, changes)
                for c in changes:
                    cur.execute("UPDATE %s.events SET tool=%%s::jsonb WHERE event_id=%%s AND tool = %%s::jsonb" % args.schema,
                                (json.dumps(c["new_tool"]), c["event_id"], json.dumps(c["tool"])))
                    if cur.rowcount != 1:
                        raise RuntimeError("a row changed meanwhile; nothing written")
        report["sessions"] = len(sessions)
        conn.commit() if args.apply else conn.rollback()
        if args.apply and sessions and args.schema == "ep_events":
            report["ledger_unclassified"] = rebuild(conn, sorted(sessions))
        return report
    finally:
        conn.close()


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--expect-db", required=True)
    ap.add_argument("--dsn")
    ap.add_argument("--schema", default="ep_events")
    ap.add_argument("--hosts", default=DEFAULT_HOSTS)
    ap.add_argument("--since", help="only events that occurred on or after this date")
    ap.add_argument("--backup")
    ap.add_argument("--rollback")
    ap.add_argument("--apply", action="store_true")
    return ap.parse_args(argv)


if __name__ == "__main__":
    print(json.dumps(run(parse_args()), ensure_ascii=False))
