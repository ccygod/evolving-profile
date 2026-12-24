#!/usr/bin/env python3
"""One-off backfill: flag stored host-generated user-role events as ``is_automated`` (EP 7.0).

The adapters now mark user-role entries that no human typed (host context blocks, task envelopes, hook
prompts, compaction recaps, unsplit document text) with ``is_automated = true``. Replays insert with
``ON CONFLICT DO NOTHING``, so events stored earlier keep ``false``. This tool re-decides every stored
``user_message`` event with the SAME functions the adapters call (imported, no rules of its own) and
updates only the flag. It never changes ``body`` or any other column, and only ever turns ``false`` into
``true``.

Which function decides which row (same call as the adapter that wrote the row):

  codex native_file                           also: requests in a subagent's rollout (message_origin.codex_user)
  codex native_file, any document_replay      adapters._common.clean_user_text with codex.CODEX_GENERATED_TAGS/PREFIXES
                                              (document.py uses the Codex lists for every host); document text that was
                                              never split into roles (``tool.unsplit``) is flagged as a whole
  ep_transcript (claude-desktop, trae)        clean_user_text, no host lists
  trae hook_live, antigravity, doubao         clean_user_text, no host lists
  claude-code native_file                     clean_user_text (shared generic tags / prefixes) plus claude_native's own
                                              task-notification rule
  workbuddy native_file                       clean_user_text plus workbuddy.classify_user_text
  anything else                               undecided (counted, never changed)

claude-code and workbuddy parsers DROP such rows from new ingests instead of flagging them; for rows already
stored, flagging is the non-destructive equivalent. A summary-sentence text is flagged by the shared generic rule
without the compact_boundary adjacency check: the stored events do not carry that fact.
Not recomputable from stored data: Antigravity's "source is not USER_EXPLICIT" rule (the source is not stored).

Usage (read-only unless --apply)::

    python backfill_is_automated.py                       # counts by host / source / category
    python backfill_is_automated.py --apply --expect-db NAME [--manifest m.jsonl]   # default: <state root>/corrections/events-flag-<UTC time>.jsonl
    python backfill_is_automated.py --rollback m.jsonl --expect-db NAME [--apply]

``--apply`` writes in batches, one transaction each (resumable: re-running skips what is already flagged); the
manifest gets each event key and its prior value before the batch commits. ``--rollback`` puts the prior value
back (only rows the manifest records as flipped from false to true; the manifest's database and schema must match the connection; without ``--apply`` it only counts). The database URL comes from ``--dsn`` or
the API env file used by ``envelope.connect``.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from adapters import _common, codex, workbuddy  # noqa: E402
from adapters._common import clean_user_text, new_stats  # noqa: E402

#: hosts whose host rollouts (files under the host-rollouts directory) are built from these events
ROLLOUT_HOSTS = ("workbuddy", "trae", "doubao", "antigravity")
SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
SELECT_USERS = ("SELECT event_id, host, source_kind, session_id, body, tool, is_automated, source_uri FROM {schema}.events "
                "WHERE event_type = 'user_message' AND role = 'user' ORDER BY event_id")
SELECT_BY_ID = ("SELECT event_id, host, source_kind, session_id, body, tool, is_automated, source_uri FROM {schema}.events "
                "WHERE event_id = ANY(%s) ORDER BY event_id")
SELECT_LOCKED = SELECT_BY_ID + " FOR UPDATE"


# ------------------------------------------------------------------ the decision (adapters' own functions)

def subagent_prompts(rows):
    """Event ids of requests a parent agent wrote into a Codex subagent's rollout.

    Only the rollout's first record says it is a subagent's, so those files are translated again. The parent's
    own messages, copied into such a rollout, stay as they are. ``rows``: (event_id, host, source_kind, ..., source_uri)."""
    import envelope
    found = set()
    for path in sorted({r[-1] for r in rows if r[1] == "codex" and r[2] == "native_file" and r[-1]}):
        try:
            first = json.loads(next(codex._lines(path))[1])
            if not _common.origin.CodexSession(first.get("payload")).subagent:
                continue
            found.update(envelope.event_id(e["host"], e["session_id"], e["source_kind"], e["native_key"])
                         for e in codex.parse(path) if e["event_type"] == "user_message" and e.get("is_automated"))
        except (OSError, ValueError, StopIteration, AttributeError, subprocess.CalledProcessError):
            continue            # rollout gone: nothing proves it, the events stay as they are
    return found


def decide(host, source_kind, body, tool, stats, assigned=False):
    """``(automated, category)`` for one stored user event; category is None when nothing applies.
    ``assigned``: the event is one of ``subagent_prompts``.

    ``category == "undecided"`` marks rows no adapter rule covers.
    """
    tool = tool if isinstance(tool, dict) else {}
    if source_kind == "document_replay":
        if tool.get("unsplit") is True:
            return True, "document_unsplit"
        _text, kind = clean_user_text(body, "document", stats, codex.CODEX_GENERATED_TAGS, codex.CODEX_GENERATED_PREFIXES)
        return (True, kind) if kind else (False, None)
    if host == "codex" and source_kind == "native_file":
        _text, kind = clean_user_text(body, "codex", stats, codex.CODEX_GENERATED_TAGS, codex.CODEX_GENERATED_PREFIXES)
        kind = kind or ("codex:subagent_prompt" if assigned else None)
        return (True, kind) if kind else (False, None)
    if source_kind == "ep_transcript" or (host, source_kind) in (("trae", "hook_live"), ("antigravity", "native_file"),
                                                                ("doubao", "native_file")):
        _text, kind = clean_user_text(body, host, stats)
        return (True, kind) if kind else (False, None)
    if host == "claude-code" and source_kind == "native_file":
        text = str(body or "").strip()
        said = _common.origin.claude_user({}, text)
        if not said.by_person:
            return True, "claude_native:" + said.reason
        _text, kind = clean_user_text(text, "claude-code", stats)
        return (True, kind) if kind else (False, None)
    if host == "workbuddy" and source_kind == "native_file":
        kind, _text = workbuddy.classify_user_text(str(body or ""))
        if kind != "user":
            return True, "workbuddy:" + kind
        if workbuddy.is_runner_prompt(_text):
            return True, "workbuddy:runner_prompt"
        _text, generic = clean_user_text(str(body or ""), "workbuddy", stats)
        return (True, generic) if generic else (False, None)
    return False, "undecided"


def short_kind(category):
    """Counting label. The adapters' kinds are fixed names ("tag:heartbeat", "prefix:..."), never text from the event."""
    return str(category or "")[:60]


# ------------------------------------------------------------------ database

def get_connection(dsn):
    import psycopg2
    if dsn:
        return psycopg2.connect(dsn)
    import envelope
    return envelope.connect()


def scan(conn, schema, hosts=None):
    """Re-decide every stored user event. Returns the report parts and the list of rows to flag."""
    stats = new_stats(None)
    counts = defaultdict(Counter)
    flagged, sessions = [], defaultdict(set)
    seen = Counter()
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT '', host, source_kind, source_uri FROM {schema}.events WHERE host = 'codex' "
                    "AND source_kind = 'native_file' AND event_type = 'user_message'".format(schema=schema))
        assigned = subagent_prompts(cur.fetchall()) if not hosts or "codex" in hosts else set()
    with conn.cursor(name="bf_scan") as cur:
        cur.itersize = 2000
        cur.execute(SELECT_USERS.format(schema=schema))
        for event_id, host, source_kind, session_id, body, tool, is_auto, _uri in cur:
            if hosts and host not in hosts:
                continue
            key = "%s/%s" % (host, source_kind)
            seen[key] += 1
            if is_auto:
                counts[key]["already_automated"] += 1
                continue
            automated, category = decide(host, source_kind, body, tool, stats, event_id in assigned)
            if category == "undecided":
                counts[key]["undecided_no_rule"] += 1
            elif automated:
                label = short_kind(category)
                counts[key]["would_flag"] += 1
                counts[key]["category:" + label] += 1
                flagged.append((event_id, host, source_kind, label))
                sessions[host].add(session_id)
            else:
                counts[key]["human_looking_kept"] += 1
    return stats, seen, counts, flagged, sessions


def dry_report(conn, schema, args):
    stats, seen, counts, flagged, sessions = scan(conn, schema, set(args.host or ()))
    by_host = Counter(h for _e, h, _s, _c in flagged)
    by_cat = Counter(c for _e, _h, _s, c in flagged)
    cur = conn.cursor()
    cur.execute("select current_database()")
    db = cur.fetchone()[0]
    sample = sorted(flagged, key=lambda r: r[0])[: max(args.sample, 0)]
    return {
        "mode": "dry-run", "database": db, "schema": schema,
        "user_events_scanned": sum(seen.values()),
        "would_flag_total": len(flagged),
        "would_flag_by_host": dict(sorted(by_host.items())),
        "would_flag_by_category": dict(sorted(by_cat.items())),
        "by_host_source": {k: dict(sorted(v.items())) for k, v in sorted(counts.items())},
        "host_rollout_sessions_affected": {h: len(sessions[h]) for h in ROLLOUT_HOSTS if sessions.get(h)},
        "sample_event_ids": [r[0] for r in sample],
        "sessions": {h: sorted(ids) for h, ids in sessions.items()},      # rebuild after --apply: ledger.py --session HOST:ID
        "strip_warnings": {k: v for k, v in stats["ignored"].items() if "WARN" in k},
    }, flagged


def default_manifest(batch_id):
    """Where the manifest goes when --manifest is not given: ``<state root>/corrections/`` (the place the status service reads)."""
    root = os.path.expanduser(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or "~/.evolving-profile")
    return os.path.join(root, "corrections", batch_id + ".jsonl")


def _append(path, lines):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for line in lines:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def apply_flags(conn, schema, args, flagged, db):
    batch_id = "events-flag-" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if args.manifest is None:
        args.manifest = default_manifest(batch_id)
    if os.path.exists(args.manifest):
        _append(args.manifest, [{"type": "resume", "database": db, "schema": schema}])
    else:
        _append(args.manifest, [{"type": "header", "batch_id": batch_id, "database": db, "schema": schema, "tool": "backfill_is_automated"}])
    updated = batches = 0
    skip_reasons = Counter()
    ids = [f[0] for f in flagged]
    stats = new_stats(None)
    for start in range(0, len(ids), args.batch_size):
        if args.max_batches is not None and batches >= args.max_batches:
            break
        chunk = ids[start: start + args.batch_size]
        with conn.cursor() as cur:
            cur.execute(SELECT_LOCKED.format(schema=schema), (chunk,))
            lines, to_update = [], []
            locked = cur.fetchall()
            assigned = subagent_prompts(locked)
            for event_id, host, source_kind, _sid, body, tool, is_auto, _uri in locked:
                if is_auto:
                    skip_reasons["already_flagged"] += 1
                    continue
                automated, category = decide(host, source_kind, body, tool, stats, event_id in assigned)  # re-decided on the locked row
                if not automated:
                    skip_reasons["no_longer_decided_automated"] += 1
                    continue
                to_update.append(event_id)
                lines.append({"type": "event", "event_id": event_id, "host": host, "source_kind": source_kind,
                              "category": short_kind(category), "prior": {"is_automated": False}, "set": {"is_automated": True}})
            _append(args.manifest, lines)  # prior values reach disk before the commit
            if to_update:
                cur.execute("UPDATE {schema}.events SET is_automated = true WHERE event_id = ANY(%s) AND NOT is_automated".format(schema=schema),
                            (to_update,))
                updated += cur.rowcount
        conn.commit()
        batches += 1
    skipped = sum(skip_reasons.values())
    return {"mode": "apply", "database": db, "schema": schema, "candidates": len(ids), "updated": updated,
            "skipped": skipped, "skipped_by_reason": dict(skip_reasons), "batches_run": batches,
            "complete": batches * args.batch_size >= len(ids), "manifest": args.manifest}


def rollback(conn, schema, args, db):
    records, header, ignored = {}, None, 0
    with open(args.rollback, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("type") == "header" and header is None:
                header = rec
            elif rec.get("type") == "event":
                # only rows this batch flipped from false to true may be put back; anything else is not ours to touch
                if (rec.get("prior") or {}).get("is_automated") is not False or (rec.get("set") or {}).get("is_automated", True) is not True:
                    ignored += 1
                    continue
                records[rec["event_id"]] = rec
    if header is None:
        raise SystemExit("manifest has no header; not a backfill_is_automated manifest")
    if header.get("tool") not in (None, "backfill_is_automated"):
        raise SystemExit("manifest was written by %r, not by backfill_is_automated" % header.get("tool"))
    if header.get("database") != db:
        raise SystemExit("manifest database %r does not match current_database() %r; refusing to roll back" % (header.get("database"), db))
    if header.get("schema") not in (None, schema):
        raise SystemExit("manifest schema %r does not match --schema %r; refusing to roll back" % (header.get("schema"), schema))
    ids = sorted(records)
    restored = missing = already = 0
    for start in range(0, len(ids), args.batch_size):
        chunk = ids[start: start + args.batch_size]
        with conn.cursor() as cur:
            cur.execute((SELECT_LOCKED if args.apply else SELECT_BY_ID).format(schema=schema), (chunk,))
            found = {r[0]: r[6] for r in cur.fetchall()}
            missing += len(chunk) - len(found)
            for event_id in chunk:
                if event_id not in found:
                    continue
                prior = bool(records[event_id]["prior"]["is_automated"])
                if found[event_id] == prior:
                    already += 1
                    continue
                restored += 1
                if args.apply:
                    cur.execute("UPDATE {schema}.events SET is_automated = %s WHERE event_id = %s".format(schema=schema), (prior, event_id))
        if args.apply:
            conn.commit()
        else:
            conn.rollback()
    return {"mode": "rollback" if args.apply else "rollback-dry-run", "database": db, "events_in_manifest": len(ids),
            "restored" if args.apply else "would_restore": restored, "already_at_prior_value": already, "missing": missing,
            "ignored_not_false_to_true": ignored}


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dsn", default=os.environ.get("EP_EVENTS_DSN"), help="Default: the API env file (envelope.connect).")
    p.add_argument("--schema", default="ep_events")
    p.add_argument("--host", action="append", help="Only this host (repeatable).")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--expect-db", default=None, help="--apply / --rollback --apply: refuse unless current_database() equals this.")
    p.add_argument("--manifest", default=None)
    p.add_argument("--rollback", default=None, metavar="MANIFEST")
    p.add_argument("--batch-size", type=int, default=500)
    p.add_argument("--max-batches", type=int, default=None)
    p.add_argument("--sample", type=int, default=5, help="Sample event ids in the report (ids only, no text).")
    p.add_argument("--out", default=None)
    return p.parse_args(argv)


def run(args):
    if not SCHEMA_RE.match(args.schema):
        raise SystemExit("bad --schema")
    conn = get_connection(args.dsn)
    try:
        with conn.cursor() as cur:
            cur.execute("select current_database()")
            db = cur.fetchone()[0]
            writing = bool(args.apply)
            if writing and args.expect_db != db:
                raise SystemExit("current_database() is %r; --apply needs --expect-db equal to it" % db)
            if not writing:
                cur.execute("SET default_transaction_read_only = on")
        conn.commit()
        if args.rollback:
            return rollback(conn, args.schema, args, db)
        report, flagged = dry_report(conn, args.schema, args)
        conn.rollback()
        if not writing:
            return report
        done = apply_flags(conn, args.schema, args, flagged, db)
        done["would_flag_by_host"] = report["would_flag_by_host"]
        done["would_flag_by_category"] = report["would_flag_by_category"]
        return done
    finally:
        conn.close()


def main(argv=None):
    args = parse_args(argv)
    result = run(args)
    text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
