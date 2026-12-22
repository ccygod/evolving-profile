"""Replay past Claude Code transcripts through lib.error_fix to seed the error -> fix ledger.

Usage: python backfill_error_fixes.py [--root ~/.claude/projects] [--since-days 90] [--dry-run]
Pending state goes to a throwaway directory; only finished pairs are persisted
(to EP_ERROR_FIX_ROOT, default ~/.evolving-profile/process-memory).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _ts(value) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _result_text(content) -> str:
    if isinstance(content, list):
        return "\n".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
    return str(content or "")


def events(path: Path):
    """Yield (timestamp, hook_input) per tool result, in transcript order."""
    calls = {}
    session = path.stem
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("isSidechain"):
                continue
            message = row.get("message") or {}
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use":
                    calls[part.get("id")] = (part.get("name"), part.get("input") or {})
                elif part.get("type") == "tool_result" and part.get("tool_use_id") in calls:
                    name, tool_input = calls.pop(part["tool_use_id"])
                    text = _result_text(part.get("content"))
                    response = ({"is_error": True, "error": text[:4000]} if part.get("is_error")
                                else {"stdout": text[:2000]})
                    yield _ts(row.get("timestamp")), {"session_id": row.get("sessionId") or session,
                                                      "cwd": row.get("cwd") or "", "tool_name": name,
                                                      "tool_input": tool_input, "tool_response": response}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(Path.home() / ".claude/projects"))
    parser.add_argument("--since-days", type=float, default=90)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    os.environ["HINDSIGHT_MIDTASK_STATE_DIR"] = tempfile.mkdtemp(prefix="ep-errorfix-backfill-")
    from lib import error_fix

    cutoff = time.time() - args.since_days * 86400
    files = [p for p in Path(args.root).expanduser().glob("*/*.jsonl") if p.stat().st_mtime >= cutoff]
    pairs, failures = [], 0
    store_factory = (lambda: type("Null", (), {"record_trajectory": lambda self, r: r})()) if args.dry_run else None
    persist = error_fix.persist
    if args.dry_run:
        error_fix.persist = lambda pair, store_factory=None: None
    try:
        for path in sorted(files, key=lambda p: p.stat().st_mtime):
            for at, hook_input in events(path):
                if at < cutoff:
                    continue
                out = error_fix.observe(hook_input, now=at, store_factory=store_factory)
                failures += bool(out.get("pending"))
                if out.get("paired"):
                    pairs.append(out["paired"])
    finally:
        error_fix.persist = persist
    real = [p for p in pairs if not p.get("retry_only")]
    print(json.dumps({"files": len(files), "failures": failures, "pairs": len(pairs), "real_fixes": len(real),
                      "dry_run": args.dry_run}, ensure_ascii=False))
    for pair in real[-12:]:
        print("-", error_fix.render([pair])[:260])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
