"""Offline replay: translate native files into ep_events.events."""
import argparse
import glob
import hashlib
import importlib
import json
import os
import subprocess
import sys
import time
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if __name__ == "__main__":  # EP 自有开关文件（<状态根>/config/switches.env）：环境里没有的开关从这里补
    try:
        import ep_switch_loader
        ep_switch_loader.apply()
    except Exception:
        pass
import envelope  # noqa: E402
from adapters._common import origin  # noqa: E402

ROOTS = {
    "codex": [os.path.expanduser("~/.codex/sessions/**/*.jsonl"),
              os.path.expanduser("~/.codex/sessions/**/*.jsonl.zst")],
    "claude_native": [os.path.expanduser("~/.claude/projects/*/*.jsonl")],
    "ep_transcript": [os.path.expanduser("~/.evolving-profile/claude-code/transcripts/*.jsonl"),
                      os.path.expanduser("~/.evolving-profile/trae/transcripts/*.jsonl")],
    "trae": [os.path.expanduser("~/.evolving-profile/trae/raw/*.jsonl"),
             os.path.expanduser("~/.evolving-profile/trae/tool-events/*.jsonl")],
    # transcript.jsonl cuts long replies ("<truncated N bytes>"); transcript_full.jsonl beside it has the same lines uncut.
    "antigravity": [os.path.expanduser("~/.gemini/antigravity/brain/*/.system_generated/logs/transcript_full.jsonl"),
                    os.path.expanduser("~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl")],
    "workbuddy": [os.path.expanduser("~/.workbuddy/projects/**/*.jsonl")],
    # Doubao and DoubaoWork agent mode (adapters/doubao.py); assignment.md beside each trajectory is read too.
    "doubao": [os.path.expanduser("~/Library/Application Support/Doubao/Default/.doubao/agent_mode/workspace/.sessions/*/agents/*/system/trajectory.jsonl"),
               os.path.expanduser("~/Library/Application Support/DoubaoWork/Default/.doubaowork/agent_mode/workspace/.sessions/*/agents/*/system/trajectory.jsonl")],
}
EP_TRANSCRIPT_HOSTS = {"claude-code/transcripts": "claude-desktop", "trae/transcripts": "trae"}


def prefer_full_transcripts(files):
    """One file per Antigravity conversation: transcript_full.jsonl when it has content, else transcript.jsonl."""
    full = {os.path.dirname(f) for f in files if os.path.basename(f) == "transcript_full.jsonl" and os.path.getsize(f) > 0}
    return {f for f in files if os.path.basename(f) == ("transcript_full.jsonl" if os.path.dirname(f) in full else "transcript.jsonl")}


def pick_files(adapter, path, since, limit):
    if path:
        return [path]
    files = set()
    for pat in ROOTS[adapter]:
        files.update(glob.glob(pat, recursive=True))
    if adapter == "antigravity":
        files = prefer_full_transcripts(files)
    if since:
        cutoff = time.mktime(time.strptime(since, "%Y-%m-%d"))
        files = {f for f in files if os.path.getmtime(f) >= cutoff}
    files = sorted(files)
    return files[:limit] if limit else files


SAN = {"rows": 0, "nul_chars": 0, "surrogates": 0, "by_field": {}}
RED = {"rows": 0, "by_rule": {}}


_TEST_SESSIONS = None


def in_test_session(session_id):
    global _TEST_SESSIONS
    if _TEST_SESSIONS is None:
        _TEST_SESSIONS = origin.test_sessions()
    return str(session_id) in _TEST_SESSIONS


def finish_row(r, batch_id):
    if r["event_type"] == "user_message" and in_test_session(r["session_id"]):
        r["is_automated"] = True        # a probe's prompt is not something the person said
    r, cs = envelope.clean_row(r)
    if cs:
        SAN["rows"] += 1
        SAN["nul_chars"] += cs.nul
        SAN["surrogates"] += cs.surrogates
        for k in cs:
            SAN["by_field"][k] = SAN["by_field"].get(k, 0) + 1
    if cs.redacted:
        RED["rows"] += 1
        for k, n in cs.redacted.items():
            RED["by_rule"][k] = RED["by_rule"].get(k, 0) + n
    native_key = r.pop("native_key")
    r["event_id"] = envelope.event_id(r["host"], r["session_id"], r["source_kind"], native_key)
    body = r.get("body")
    r["body_sha256"] = hashlib.sha256(body.encode("utf-8")).hexdigest() if body else None
    r["body_chars"] = len(body) if body else None
    r["project_key"] = envelope.project_key(r.get("project_path"))
    r["adapter_version"] = "1"
    r["replay_batch_id"] = batch_id
    return r


def run_document(a, mod):
    rconn = envelope.connect()
    conn = None if a.dry_run else envelope.connect()
    by_type = Counter()
    inserted = skipped = 0
    docs = set()
    buf = []
    stats = {}

    def flush():
        nonlocal inserted, skipped, buf
        if not buf or a.dry_run:
            buf = []
            return
        i, s = envelope.insert_events(conn, buf)
        inserted += i
        skipped += s
        for key in {(r["host"], r["session_id"], r["source_kind"]) for r in buf}:
            envelope.upsert_session(conn, *key)
        buf = []

    for r in mod.parse(rconn, stats=stats):
        if a.limit and r["source_uri"] not in docs and len(docs) >= a.limit:
            break
        docs.add(r["source_uri"])
        r = finish_row(r, a.batch_id)
        by_type[r["event_type"]] += 1
        buf.append(r)
        if len(buf) >= 1000:
            flush()
    flush()
    rconn.rollback()
    rconn.close()
    if conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ep_events.replay_batches (batch_id, adapter, finished_at, files, events_inserted, events_skipped) "
                "VALUES (%s,%s, now(), %s,%s,%s) ON CONFLICT (batch_id) DO UPDATE SET "
                "adapter = CASE WHEN replay_batches.adapter = EXCLUDED.adapter THEN replay_batches.adapter "
                "ELSE replay_batches.adapter || '+' || EXCLUDED.adapter END, finished_at = now(), "
                "files = replay_batches.files + EXCLUDED.files, "
                "events_inserted = replay_batches.events_inserted + EXCLUDED.events_inserted, "
                "events_skipped = replay_batches.events_skipped + EXCLUDED.events_skipped",
                (a.batch_id, a.adapter, len(docs), inserted, skipped),
            )
        conn.commit()
        conn.close()
    out = {"files": len(docs), "inserted": inserted if not a.dry_run else 0, "skipped": skipped,
           "by_type": dict(by_type), **({"dry_run_events": sum(by_type.values())} if a.dry_run else {}),
           "ignored": stats.get("ignored", {}), "unmapped": stats.get("unmapped", {}),
           "bad_lines": {"total": 0, "files": 0}, "failed_files": 0, "lines_read": stats.get("lines_read", 0),
           "sanitized": SAN, "redacted": RED}
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(3 if out["unmapped"] else 0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--adapter", required=True, choices=["codex", "claude_native", "ep_transcript", "trae", "antigravity", "workbuddy", "doubao", "document"])
    ap.add_argument("--path")
    ap.add_argument("--since")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--batch-id", required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--strict", action="store_true")
    a = ap.parse_args()

    mod = importlib.import_module("adapters." + a.adapter)
    if a.adapter == "document":
        return run_document(a, mod)
    files = pick_files(a.adapter, a.path, a.since, a.limit)
    by_type = Counter()
    stats = {}
    failed_files = []
    inserted = skipped = 0
    conn = None if a.dry_run else envelope.connect()
    for f in files:
        # One unreadable file costs that file only; it is reported, and the run exits 3 (partial).
        try:
            if a.adapter == "ep_transcript":
                host = EP_TRANSCRIPT_HOSTS[next(k for k in EP_TRANSCRIPT_HOSTS if k in f)]
                parsed = mod.parse(f, host, stats=stats)
            elif a.adapter in ("codex", "claude_native"):
                parsed = mod.parse(f, strict=a.strict, stats=stats)
            elif a.adapter in ("trae", "antigravity", "doubao"):
                parsed = mod.parse(f, stats=stats)
            else:
                parsed = mod.parse(f, stats=stats)
            rows = [finish_row(r, a.batch_id) for r in parsed if r.get("session_id")]
        except Exception as exc:
            if a.strict and not isinstance(exc, (OSError, subprocess.CalledProcessError)):
                raise
            failed_files.append(f)
            print("failed file: %s (%s)" % (f, type(exc).__name__), file=sys.stderr)
            continue
        by_type.update(r["event_type"] for r in rows)
        if a.dry_run:
            continue
        try:
            i, s = envelope.insert_events(conn, rows)
            inserted += i
            skipped += s
            for key in {(r["host"], r["session_id"], r["source_kind"]) for r in rows}:
                envelope.upsert_session(conn, *key)
        except Exception as exc:
            if conn.closed:  # the database went away: that is not about this file
                raise
            conn.rollback()
            failed_files.append(f)
            print("failed file: %s (%s)" % (f, type(exc).__name__), file=sys.stderr)
    if conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ep_events.replay_batches (batch_id, adapter, finished_at, files, events_inserted, events_skipped) "
                "VALUES (%s,%s, now(), %s,%s,%s) ON CONFLICT (batch_id) DO UPDATE SET "
                "adapter = CASE WHEN replay_batches.adapter = EXCLUDED.adapter THEN replay_batches.adapter "
                "ELSE replay_batches.adapter || '+' || EXCLUDED.adapter END, finished_at = now(), "
                "files = replay_batches.files + EXCLUDED.files, "
                "events_inserted = replay_batches.events_inserted + EXCLUDED.events_inserted, "
                "events_skipped = replay_batches.events_skipped + EXCLUDED.events_skipped",
                (a.batch_id, a.adapter, len(files), inserted, skipped),
            )
        conn.commit()
        conn.close()
    total = sum(by_type.values())
    out = {"files": len(files), "inserted": inserted if not a.dry_run else 0,
           "skipped": skipped, "by_type": dict(by_type), **({"dry_run_events": total} if a.dry_run else {}),
           "sanitized": SAN, "redacted": RED}
    code = 0
    if stats:
        bad = stats["bad_lines"]
        bad_total = sum(len(v) for v in bad.values())
        for path, lns in sorted(bad.items()):
            print("bad lines: %s lines=%s" % (path, ",".join(map(str, lns[:20]))), file=sys.stderr)
        out.update({"ignored": stats["ignored"], "unmapped": stats["unmapped"],
                    "unknown_outcomes": stats.get("unknown_outcomes", {}),
                    "bad_lines": {"total": bad_total, "files": len(bad)},
                    "failed_files": len(failed_files), "lines_read": stats["lines_read"]})
        if stats["unmapped"] or failed_files or bad_total * 1000 > stats["lines_read"]:
            code = 3
    print(json.dumps(out))
    sys.exit(code)


if __name__ == "__main__":
    main()
