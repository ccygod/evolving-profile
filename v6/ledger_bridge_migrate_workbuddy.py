"""One-off: hand WorkBuddy over from its own session bridge to ``v6.ledger_bank_bridge``.

The old bridge remembers, per transcript file, how many bytes it has submitted. The ledger bridge remembers, per
session, the last ledger ``seq``. This reads one or more old state files (the larger offset wins per transcript),
parses each transcript with the ledger's own adapter and writes ``workbuddy:<session>`` watermarks into the ledger
bridge's state, plus the marker that lets that bridge read WorkBuddy at all.

    python -m v6.ledger_bridge_migrate_workbuddy --legacy-state A.json --legacy-state B.json            # dry run
    python -m v6.ledger_bridge_migrate_workbuddy --legacy-state A.json --legacy-state B.json --apply

Stop the old bridge first. Existing watermarks are never lowered. A transcript the old bridge never read keeps
position -1 and is submitted by the next run, except sub-agent runs (``subagents/agent-*.jsonl``): nobody typed
those, so they are closed at their last message. When several transcripts share one session id their positions
overlap, so the watermark stops before the first message any of them still misses. ``--apply`` keeps the previous
state file as ``<state>.before-workbuddy-<UTC>`` (put it back to undo). Prints counts only, never text.
"""
from __future__ import annotations

import argparse
import contextlib
import glob
import importlib
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import ledger_bank_bridge as bridge

HOST = "workbuddy"
MESSAGES = ("user_message", "assistant_message")


def _adapter(events_dir: Path):
    sys.path.insert(0, str(events_dir))
    return importlib.import_module("adapters.workbuddy")


def legacy_offsets(paths: list[Path]) -> dict[str, int]:
    """{transcript stem: bytes submitted}; an unreadable state file stops the migration."""
    out: dict[str, int] = {}
    for path in paths:
        for stem, rec in json.loads(path.read_text(encoding="utf-8"))["sessions"].items():
            out[stem] = max(out.get(stem, 0), int(rec.get("offset") or 0))
    return out


def watermarks(transcripts: list[str], offsets: dict[str, int], parse) -> tuple[dict[str, int], dict[str, int]]:
    """({session id: seq}, counts). Positions come from the transcript lines the old bridge had read in full."""
    counts = {"transcripts": 0, "never_read": 0, "messages_covered": 0, "messages_remaining": 0, "messages_resubmitted": 0,
              "subagent_transcripts_closed": 0}
    per_session: dict[str, list[tuple[int, bool]]] = {}
    for path in transcripts:
        rows = [r for r in parse(path, stats={}) if r.get("session_id")]
        if not rows:
            continue
        counts["transcripts"] += 1
        if Path(path).parent.name == "subagents":
            counts["subagent_transcripts_closed"] += 1
            for r in rows:
                per_session.setdefault(r["session_id"], []).append((int(r["seq"]), True))
            continue
        offset = offsets.get(Path(path).stem, 0)
        counts["never_read"] += offset == 0
        with open(path, "rb") as handle:  # bytes, like the old bridge
            lines_read = handle.read(offset).count(b"\n")
        for r in rows:
            if r["event_type"] in MESSAGES:
                counts["messages_covered"] += int(r["source_locator"]) <= lines_read
                per_session.setdefault(r["session_id"], []).append((int(r["seq"]), int(r["source_locator"]) <= lines_read))
    marks: dict[str, int] = {}
    for sid, items in per_session.items():
        missing = [seq for seq, read in items if not read]
        marks[sid] = min(missing) - 1 if missing else max(seq for seq, _ in items)
        if missing and not any(read and seq <= marks[sid] for seq, read in items):
            marks[sid] = -1
        counts["messages_remaining"] += len(missing)
        counts["messages_resubmitted"] += sum(1 for seq, read in items if read and seq > marks[sid])
    return marks, counts


def migrate(*, state_path: Path, marks: dict[str, int], apply: bool) -> dict[str, Any]:
    result: dict[str, Any] = {"sessions": len(marks), "watermarks_new": 0, "watermarks_raised": 0, "watermarks_kept": 0}
    with bridge.state_lock(state_path) if apply else contextlib.nullcontext(True) as held:  # a dry run creates nothing
        if not held:
            raise SystemExit("the ledger bridge is running; try again in a minute")
        if state_path.exists():
            json.loads(state_path.read_text(encoding="utf-8"))  # a damaged state must not be replaced by an empty one
        state = bridge._load_state(state_path)
        for sid, seq in marks.items():
            key = f"{HOST}:{sid}"
            rec = state["sessions"].get(key)
            if rec is None:
                result["watermarks_new"] += 1
                state["sessions"][key] = {"seq": seq, "batches": 0, "migrated": True}
            elif int(rec["seq"]) < seq:
                result["watermarks_raised"] += 1
                rec["seq"] = seq
            else:
                result["watermarks_kept"] += 1
        now = datetime.now(timezone.utc)
        state.setdefault("migrations", {})[HOST] = {"at": now.isoformat(), "sessions": len(marks)}
        if apply:
            if state_path.exists():
                backup = state_path.with_name(f"{state_path.name}.before-workbuddy-{now:%Y%m%dT%H%M%SZ}")
                shutil.copy2(state_path, backup)
                result["backup"] = str(backup)
            bridge._save_state(state_path, state)
    return result


def main(argv: list[str] | None = None) -> int:
    root = Path(os.environ.get("EP_DATA_ROOT") or Path.home() / ".evolving-profile").expanduser()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--legacy-state", action="append", required=True, type=Path)
    ap.add_argument("--state", type=Path, default=root / "state" / "ledger-bank-bridge.json")
    ap.add_argument("--transcripts", default=str(Path.home() / ".workbuddy/projects/**/*.jsonl"))
    installed = root / "events"  # the deployed copy keeps events/ beside runtime/, a checkout keeps it beside v6/
    ap.add_argument("--events-dir", type=Path,
                    default=installed if installed.is_dir() else Path(__file__).resolve().parents[1] / "events")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    marks, counts = watermarks(sorted(glob.glob(args.transcripts, recursive=True)), legacy_offsets(args.legacy_state),
                               _adapter(args.events_dir).parse)
    if not marks:
        raise SystemExit("no WorkBuddy transcript found; nothing migrated")
    print(json.dumps({"status": "ok", "mode": "apply" if args.apply else "dry-run", **counts,
                      **migrate(state_path=args.state, marks=marks, apply=args.apply)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
