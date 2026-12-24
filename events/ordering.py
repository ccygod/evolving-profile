"""Canonical event read order (WP-219). Shared by the ledger and every program that reads events in sequence.

RULE: ``seq`` is unique only inside ONE source file (source_uri). A session can span several source files
(Codex continuations/forks, Trae per-day files, hook per-day files), so ``seq`` repeats inside a session.
No program may sort events by ``seq`` alone; always use EVENT_ORDER_SQL (or event_sort_key in Python).

- hook_live sessions: occurred_at (NULLS LAST), then source_uri, seq, event_id. Hook records are split per day
  and tool side-channel files exist, so only time can interleave them.
- other sources (native_file, ep_transcript, document_replay): source_uri, seq, event_id. Files of one session
  sort by path; Codex paths embed date-time, so path order is chronological.
- event_id is the primary key and goes last, so there are never ties.
- Antigravity's transcript.jsonl and transcript_full.jsonl are one file, cut and uncut, with the same line numbers. A
  session can hold rows read from either, so both names sort as one; otherwise every row read from the uncut file lands
  behind the whole session and its turn loses its answer.
COLLATE "C" makes the database order identical to Python's code-point order in event_sort_key.
"""
from datetime import datetime, timezone

EVENT_ORDER_SQL = ("(case when source_kind='hook_live' then occurred_at end) nulls last, "
                   "replace(source_uri, '/transcript_full.jsonl', '/transcript.jsonl') collate \"C\", seq, event_id collate \"C\"")

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def event_sort_key(e):
    """Python mirror of EVENT_ORDER_SQL for one event dict (keys: source_kind, occurred_at, source_uri, seq, event_id)."""
    occ = e.get("occurred_at")
    if e.get("source_kind") == "hook_live":
        first = (0, occ) if occ is not None else (1, _EPOCH)
    else:
        first = (0, _EPOCH)
    return (first, (e.get("source_uri") or "").replace("/transcript_full.jsonl", "/transcript.jsonl"), e.get("seq") or 0, e.get("event_id") or "")


def sort_events(events):
    """Sort event dicts in canonical order and stamp each with ``_pos`` (0-based position in the session)."""
    out = sorted(events, key=event_sort_key)
    for i, e in enumerate(out):
        e["_pos"] = i
    return out
