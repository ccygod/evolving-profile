"""Retain Codex sessions whose hooks never ran, from the event ledger (EP 7.0).

``v6.host_capture_check`` keeps a durable record of such sessions. This module closes the records: it reads the
session's messages from ``ep_events.events`` and submits them to the ordinary retain endpoint. Off by default; the
check runs it only with ``--backfill`` or ``EP_CODEX_CAPTURE_BACKFILL=1``.

Record status::

    missing      found, not retained yet                          -> attention
    submitted    accepted by the API, documents not seen yet      -> attention
    backfilled   every submitted document is in the Bank
    captured     the hook queue or a hook document has it after all
    no_content   nothing worth retaining (greeting only) or never answered: the Stop hook would not have kept it
    prohibited   the user forbade writing this conversation to memory (same rule as the hook)
    excluded     its directory or session id is on the exclusion lists of codex.json

Repeating a run adds nothing: a session continues after the last ``seq`` found in its own Bank documents or in the
record, and document id and operation id are derived from the content.
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import ledger_bank_bridge as bridge

SOURCE = "codex-ledger-bridge"
OPEN = ("missing", "submitted")
MIN_IDLE_HOURS = 24.0  # a session still in use may get its hooks back, and the hook then retains it from the start
DOCS_SQL = """SELECT id, retain_params->'metadata'->>'source', retain_params->'metadata'->>'seq_range'
              FROM public.documents WHERE bank_id=%s AND retain_params->'metadata'->>'session_ids' LIKE %s"""
ROWS_SQL = """SELECT seq, role, occurred_at, body, project_path FROM ep_events.events
              WHERE host='codex' AND session_id=%s AND event_type IN ('user_message','assistant_message')
                AND NOT coalesce(is_sidechain, false) AND NOT coalesce(is_automated, false) AND coalesce(body,'') <> ''
              ORDER BY seq"""


TAIL_DAYS = 21.0
LAST_WORDS_SQL = """SELECT session_id, max(occurred_at), max(project_path) FROM ep_events.events
                    WHERE host='codex' AND event_type='user_message' AND NOT coalesce(is_sidechain, false)
                      AND NOT coalesce(is_automated, false) AND coalesce(body,'') <> ''
                    GROUP BY session_id HAVING max(occurred_at) BETWEEN %s AND %s"""
STORED_SQL = """SELECT retain_params->'metadata'->>'session_ids', max(created_at) FROM public.documents
                WHERE bank_id=%s AND retain_params->'metadata'->>'source' IN ('codex-hook-token-batch', 'codex-ledger-bridge')
                GROUP BY 1"""


def find_tails(records: dict[str, dict], cur, bank: str, *, now: float, waiting: set[str], ignored) -> list[str]:
    """Sessions the hook stored once and then stopped storing: the person spoke after the last document was made.

    The queue remembers the session id, so the check by id calls them captured. Adds records with ``tail_after``."""
    cur.execute(LAST_WORDS_SQL, tuple(datetime.fromtimestamp(now - days * 86400, timezone.utc)
                                      for days in (TAIL_DAYS, MIN_IDLE_HOURS / 24)))
    spoken = cur.fetchall()
    stored: dict[str, Any] = {}
    cur.execute(STORED_SQL, (bank,))
    for ids, at in cur.fetchall():
        for sid in str(ids or "").split(","):
            stored[sid.strip()] = max(at, stored.get(sid.strip(), at))
    found = []
    for sid, last, project in spoken:
        known = records.get(sid)
        if sid not in stored or last <= stored[sid] or sid in waiting or ignored(project):
            continue
        if known and (known["status"] in OPEN or known["modified_at"] >= last.timestamp()):
            continue
        records[sid] = {**(known or {"first_seen": round(now)}), "status": "missing", "modified_at": last.timestamp(),
                        "cwd": project, "tail_after": stored[sid].timestamp()}
        found.append(sid)
    return found


def load_policy(state_root: Path):
    """The hook's own retention rules (write prohibition, exclusions). Raises when they cannot be loaded."""
    for base in (state_root / "runtime" / "host-adapter", Path(__file__).resolve().parents[1] / "host-adapter"):
        if (base / "lib" / "retention_policy.py").is_file():
            sys.path.insert(0, str(base))
            try:
                from lib import retention_policy
                return retention_policy
            finally:
                sys.path.remove(str(base))
    raise RuntimeError("retention_policy_not_found")


def _seq_end(value: Any) -> int:
    try:
        return int(str(value).rsplit("-", 1)[-1])
    except ValueError:
        return -1


def plan_session(rows: list[tuple], after_seq: int, policy, assistant_limit: int) -> tuple[str, list[tuple]]:
    """``(outcome, rows to submit)``; outcome is ready / no_content / prohibited."""
    turns = policy.retention_turns([{"role": r, "content": b} for _s, r, _t, b, _p in rows])
    if not any(r == "assistant" for _s, r, *_ in rows):
        return "no_content", []
    allowed = [row for turn in turns if turn["write_policy"]["knowledge_allowed"] for row in rows[turn["start"]:turn["end"]]]
    if rows and not allowed:
        return "prohibited", []
    fresh = [row for row in allowed if row[0] > after_seq]
    if not any(r == "user" and len(b.strip()) >= bridge.MIN_MSG_CHARS for _s, r, _t, b, _p in fresh):
        return "no_content", []
    out = []
    for seq, role, at, body, project in fresh:
        text = body.strip()
        if role == "assistant" and assistant_limit > 0:
            text = bridge._truncate(text, assistant_limit)
        out.append((seq, role, at, text, project))
    return "ready", out


def build_item(sid: str, project: str, batch: list[tuple], config: dict[str, Any]) -> dict[str, Any]:
    first, last = batch[0][0], batch[-1][0]
    src = {"session_id": sid, "host": "codex", "project": project, "seq_range": [first, last],
           "recorded_at": batch[0][2].astimezone(timezone.utc).isoformat(),
           "time_semantics": "host_recorded_time_not_claim_valid_time", "capture": "ep_events ledger backfill (hooks did not run)"}
    content = bridge.build_content(src, batch)
    digest = hashlib.sha256(f"codex:{sid}:{first}:{last}:{content}".encode()).hexdigest()
    names = {"project_key": hashlib.sha256(project.encode()).hexdigest()[:12], "session_id": sid}
    tags = []
    for tag in config.get("retainTags") or ["codex"]:
        for key, value in names.items():
            tag = str(tag).replace("{" + key + "}", value)
        tags.append(tag)
    item = {
        "content": content,
        "context": str(config.get("retainContext") or "codex"),
        "timestamp": batch[0][2].astimezone().isoformat(),
        "metadata": {"source": SOURCE, "host": "codex", "origin_agent": "codex", "project": project, "session_ids": sid,
                     "seq_range": f"{first}-{last}", "turn_count": str(len(batch)), "estimated_tokens": str(len(content) // 3),
                     "source_attribution_required": bridge.ATTRIBUTION_REQUIRED},
        "tags": list(dict.fromkeys(tags + ["ledger-backfill"])),
        "observation_scopes": config.get("retainObservationScopes") or "shared",
        "document_id": f"codex-ledger-{sid[:8]}-{digest[:12]}",
    }
    if config.get("retainStrategy"):
        item["strategy"] = config["retainStrategy"]
    return item


def reconcile(records: dict[str, dict], cur, bank: str) -> dict[str, tuple[list[str], int]]:
    """Close records whose documents are in the Bank. Returns {sid: (our document ids, last seq they cover)}."""
    covered: dict[str, tuple[list[str], int]] = {}
    for sid, rec in records.items():
        if rec["status"] not in OPEN:
            continue
        cur.execute(DOCS_SQL, (bank, f"%{sid}%"))
        docs = cur.fetchall()
        ours = [(d, _seq_end(rng)) for d, source, rng in docs if source == SOURCE]
        covered[sid] = ([d for d, _ in ours], max((end for _, end in ours), default=-1))
        if len(ours) < len(docs) and not rec.get("tail_after"):
            rec["status"] = "captured"          # the hook path stored it (from the start of the session)
        elif rec["status"] == "submitted" and set(rec.get("documents") or []) <= set(covered[sid][0]):
            rec["status"] = "backfilled"
    return covered


def run(records: dict[str, dict], *, config: dict[str, Any], state_root: Path, bank: str, api_base: str, dsn: str | None,
        dry_run: bool, submit: bool = True, now: float | None = None, max_batches: int = 10, save=lambda: None,
        waiting: set[str] = frozenset(), ignored=None) -> dict[str, Any]:
    """Reconcile, then (``submit``) retain open sessions. Changes ``records`` in place; ``save`` persists them."""
    now = time.time() if now is None else now
    out: dict[str, Any] = {"mode": "dry-run" if dry_run else ("backfill" if submit else "reconcile"), "sessions": {}, "batches_submitted": 0}
    policy = load_policy(state_root) if submit else None
    conn = bridge._connect(dsn)
    try:
        conn.set_session(readonly=True, autocommit=True)
        cur = conn.cursor()
        out["tails_found"] = len(find_tails(records, cur, bank, now=now, waiting=waiting, ignored=ignored)) if ignored else 0
        covered = reconcile(records, cur, bank)
        for sid, rec in records.items():
            if not submit or rec["status"] != "missing":
                continue
            if now - float(rec["modified_at"]) < MIN_IDLE_HOURS * 3600:
                out["sessions"][sid] = {"outcome": "still_recent"}
                continue
            cur.execute(ROWS_SQL, (sid,))
            rows = cur.fetchall()
            if not rows:
                out["sessions"][sid] = {"outcome": "not_in_ledger"}     # stays open: the ledger may still catch up
                continue
            project = next((r[4] for r in rows if r[4]), "") or ""
            if policy.retention_exclusion(project, [sid], config):
                rec["status"] = "excluded"
                out["sessions"][sid] = {"outcome": "excluded"}
                continue
            after = max(int(rec.get("last_seq", -1)), covered[sid][1])
            if rec.get("tail_after"):
                after = max([after, *(r[0] for r in rows if r[2].timestamp() <= rec["tail_after"])])
            outcome, ready = plan_session(rows, after, policy, int(config.get("retainMaxAssistantChars") or 0))
            if outcome != "ready":
                # documents from an earlier run make "nothing new" a finished backfill
                rec["status"] = "backfilled" if outcome == "no_content" and after >= 0 else outcome
                out["sessions"][sid] = {"outcome": rec["status"]}
                continue
            items = [build_item(sid, project, b, config) for b in bridge._batches(ready)]
            info = out["sessions"][sid] = {"outcome": "would_submit" if dry_run else "submitted", "messages": len(ready),
                                           "documents": [i["document_id"] for i in items], "chars": sum(len(i["content"]) for i in items)}
            if dry_run:
                continue
            for item in items:
                if out["batches_submitted"] >= max_batches:
                    info["outcome"] = "partly_submitted"
                    break
                op = str(uuid.uuid5(uuid.NAMESPACE_URL, f"ep-codex-backfill:{bank}:{sid}:{item['document_id']}"))
                status, reply = bridge._post(api_base, bank, item, op)
                if status not in (200, 201, 202, 409):
                    info["outcome"], info["error"] = "failed", f"status={status} {str(reply)[:120]}"
                    break
                out["batches_submitted"] += 1
                rec["documents"] = list(dict.fromkeys([*(rec.get("documents") or []), item["document_id"]]))
                rec["last_seq"] = _seq_end(item["metadata"]["seq_range"])
                save()                                  # an interrupted run resumes behind what was accepted
            else:
                rec["status"] = "submitted"
                save()
        return out
    finally:
        conn.close()
