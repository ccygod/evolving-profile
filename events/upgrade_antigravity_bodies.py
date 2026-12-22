#!/usr/bin/env python3
"""One-off: replace cut Antigravity message bodies in ep_events.events with the uncut text (EP 7.0).

Events ingested from ``transcript.jsonl`` carry "<truncated N bytes>" inside long messages. The file beside it,
``transcript_full.jsonl``, has the same lines uncut and yields the same event ids. Replay inserts with
``ON CONFLICT DO NOTHING``, so rows stored earlier keep the cut text; this updates those rows in place.

A row is changed only when all hold: host antigravity, a message event, the stored body contains the cut marker, the
full transcript yields the same event id with a longer body, and that body begins with the stored text in front of the
marker. Only body, body_sha256, body_chars and source_uri are written; event ids, order and times stay.

    python upgrade_antigravity_bodies.py --expect-db NAME                        # dry run (read-only connection)
    python upgrade_antigravity_bodies.py --expect-db NAME --apply [--backup f.jsonl]
    python upgrade_antigravity_bodies.py --expect-db NAME --rollback f.jsonl [--apply]

``--apply`` first writes the old values to ``--backup`` (default <state root>/corrections/antigravity-bodies-<UTC>.jsonl,
mode 0600, fsynced), then updates everything in one transaction. Rollback restores only rows still holding what this
tool wrote. The output has counts only, never message text.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import envelope  # noqa: E402
import replay  # noqa: E402
from adapters import antigravity  # noqa: E402

MARKER = re.compile(r"<truncated \d+ bytes>")
SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def full_bodies(files):
    """{event_id: (body, source_uri)} of every message in the uncut transcripts."""
    out = {}
    for path in files:
        if os.path.basename(path) != "transcript_full.jsonl":
            continue
        for row in antigravity.parse(path, stats={}):
            if row["event_type"] in envelope.BODY_EVENT_TYPES and row.get("body"):
                row = replay.finish_row(row, None)
                out[row["event_id"]] = (row["body"], path)
    return out


def plan(stored, full):
    """stored: (event_id, body, body_sha256, body_chars, source_uri). Returns (changes, counts)."""
    changes, counts = [], Counter()
    for event_id, body, body_sha, chars, uri in stored:
        body = body or ""
        marker = MARKER.search(body)
        if not marker:
            continue
        counts["cut_rows"] += 1
        new, new_uri = full.get(event_id, (None, None))
        if new is None:
            counts["skipped_no_full_text"] += 1
        elif len(new) <= len(body):
            counts["skipped_not_longer"] += 1
        elif not new.startswith(body[:marker.start()].rstrip()):
            counts["skipped_text_differs"] += 1
        else:
            counts["change"] += 1
            counts["chars_gained"] += len(new) - len(body)
            changes.append(({"event_id": event_id, "body": body, "body_sha256": body_sha, "body_chars": chars,
                             "source_uri": uri, "new_sha256": sha(new)}, new, new_uri))
    return changes, counts


def write_backup(path, database, schema, changes):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)      # never overwrite an earlier backup
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "header", "tool": "upgrade_antigravity_bodies", "database": database, "schema": schema,
                             "rows": len(changes)}) + "\n")
        for old, _new, _uri in changes:
            fh.write(json.dumps(old, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def rollback(cur, schema, database, path, apply):
    with open(path, encoding="utf-8") as fh:
        head, *rows = [json.loads(line) for line in fh if line.strip()]
    if (head.get("database"), head.get("schema")) != (database, schema) or head.get("rows") != len(rows):
        raise SystemExit("backup belongs to another database/schema or is incomplete")
    counts = Counter(rows=len(rows))
    for old in rows:
        cur.execute("SELECT 1 FROM %s.events WHERE event_id=%%s AND body_sha256=%%s" % schema, (old["event_id"], old["new_sha256"]))
        if not cur.fetchone():
            counts["skipped_not_ours"] += 1
            continue
        counts["restore"] += 1
        if apply:
            cur.execute("UPDATE %s.events SET body=%%s, body_sha256=%%s, body_chars=%%s, source_uri=%%s "
                        "WHERE event_id=%%s AND body_sha256=%%s" % schema,
                        (old["body"], old["body_sha256"], old["body_chars"], old["source_uri"], old["event_id"], old["new_sha256"]))
    return dict(counts)


def run(args, files=None):
    if not SCHEMA_RE.match(args.schema):
        raise SystemExit("bad schema name")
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
            report["rollback"] = rollback(cur, args.schema, database, args.rollback, args.apply)
            conn.commit() if args.apply else conn.rollback()
            return report
        full = full_bodies(files if files is not None else sorted(replay.pick_files("antigravity", None, None, None)))
        cur.execute("SELECT event_id, body, body_sha256, body_chars, source_uri FROM %s.events WHERE host='antigravity' "
                    "AND event_type = ANY(%%s) AND body LIKE '%%%%<truncated %%%%' ORDER BY event_id%s"
                    % (args.schema, " FOR UPDATE" if args.apply else ""), (list(envelope.BODY_EVENT_TYPES),))
        changes, counts = plan(cur.fetchall(), full)
        report["counts"] = dict(counts)
        if args.apply and changes:
            backup = args.backup or os.path.join(
                os.path.expanduser(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or "~/.evolving-profile"), "corrections",
                "antigravity-bodies-%s.jsonl" % dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
            write_backup(backup, database, args.schema, changes)
            for old, new, uri in changes:
                cur.execute("UPDATE %s.events SET body=%%s, body_sha256=%%s, body_chars=%%s, source_uri=%%s WHERE event_id=%%s"
                            % args.schema, (new, old["new_sha256"], len(new), uri, old["event_id"]))
                if cur.rowcount != 1:
                    raise RuntimeError("row vanished; nothing written")
            report["backup"] = backup
        conn.commit() if args.apply else conn.rollback()
        return report
    finally:
        conn.close()


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--expect-db", required=True)
    ap.add_argument("--dsn")
    ap.add_argument("--schema", default="ep_events")
    ap.add_argument("--backup")
    ap.add_argument("--rollback")
    ap.add_argument("--apply", action="store_true")
    return ap.parse_args(argv)


if __name__ == "__main__":
    print(json.dumps(run(parse_args()), ensure_ascii=False))
