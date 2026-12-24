"""Messages a forked conversation copied from another session, which that session already sent to the Bank.

Forking copies the whole history into the new transcript, and the new session's first capture starts at zero, so
everything said before the fork was extracted a second time and dated as of the fork. The desktop bridge names
the session each copied message was first said in (``source_record.inherited_from``; see message_origin). A copy
is left out only on proof: that session's own transcript holds the same message inside the part its capture
cursor has passed. No transcript, no cursor, a message it filtered differently, not captured yet: sent as usual.

Switch: ``EP_RETAIN_SKIP_INHERITED=0`` sends every copy again.
"""
import json
import os
from collections import Counter
from pathlib import Path

SWITCH = "EP_RETAIN_SKIP_INHERITED"


def enabled(env=None) -> bool:
    value = (os.environ if env is None else env).get(SWITCH)
    return str(value or "1").strip().lower() not in ("0", "false", "off", "no")


def said_in(message):
    return (message.get("source_record") or {}).get("inherited_from")


def stored_transcript(session_id, beside):
    """The newest stored transcript of a session, next to the one of the fork.

    ``beside``: .../transcripts/revisions/<sha>/<session>.jsonl (or .../transcripts/<session>.jsonl)."""
    folder = Path(beside).parent
    root = folder.parent.parent if folder.parent.name == "revisions" else folder
    name = f"{session_id}.jsonl"
    try:
        latest = root / "revisions" / (root / "latest" / f"{session_id}.rev").read_text(encoding="ascii").strip() / name
        if latest.is_file():
            return latest
    except OSError:
        pass
    found = [p for p in (*root.glob(f"revisions/*/{name}"), root / name) if p.is_file()]
    return max(found, key=lambda p: p.stat().st_mtime_ns, default=None)


def read_messages(path):
    rows = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and "role" in row and "content" in row:
                rows.append(row)
    return rows


def already_sent(queue, bank_id, session_id, messages, transcript_path, start=0) -> set[int]:
    """Positions in ``messages`` (from ``start`` on) of copies whose own session has captured them."""
    copies = {}
    for index in range(start, len(messages)):
        origin = said_in(messages[index])
        if origin and origin != session_id and all(c.isalnum() or c in "-_" for c in origin):
            copies.setdefault(origin, []).append(index)
    sent = set()
    for origin, places in copies.items():
        try:
            path = stored_transcript(origin, transcript_path)
            marks = queue.captured_marks(origin, bank_id, read_messages(path)) if path else set()
        except (OSError, ValueError):
            continue                # nothing proven: these copies are sent
        sent.update(i for i in places if queue._message_mark(messages[i]) in marks)
    return sent


def plan(queue, bank_id, session_id, messages, turns, transcript_path, cursor) -> tuple[set[int], dict]:
    """(starts of the turns to leave out, a record of it). A turn is left out whole or not at all: a new answer to
    a copied question still goes with its question."""
    if not enabled():
        return set(), {}
    sent = already_sent(queue, bank_id, session_id, messages, transcript_path, cursor)
    skip, origins, count = set(), Counter(), 0
    for turn in turns:
        places = range(max(cursor, turn["start"]), turn["end"])
        if places and all(i in sent for i in places):
            skip.add(turn["start"])
            count += len(places)
            origins.update(said_in(messages[i]) for i in places)
    return skip, {"turns": len(skip), "messages": count, "from": sorted(origins)} if skip else {}
