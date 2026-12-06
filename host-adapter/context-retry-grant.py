#!/usr/bin/env python3
"""Grant exactly one more summary attempt to failed jobs after an infrastructure repair.

The attempts budget is deliberately never reset by the worker. When failures were
caused by the environment rather than by the source (for example the primary model
was blocked and every job ran on fallback models, or a misconfigured worker could
not see the source files), an operator can grant ONE additional attempt here.

Same discipline as source reassessment:
  * read-only dry run by default, printing a plan and its sha256;
  * --apply requires --expected-plan-sha256 from that dry run;
  * only jobs in status 'failed' (or 'waiting_source' with an exhausted budget) qualify;
  * attempts are capped at 2, so a job gets at least one attempt and never loses budget;
  * every grant is written to job_evidence with the operator reason.
The regular background worker then processes the jobs; no model call happens here.
"""
import argparse
import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.context_incremental import _record_job_evidence  # noqa: E402

MAX_GRANTS = 64


def plan(db, session_ids, all_failed):
    query = ("SELECT * FROM jobs WHERE (status='failed' OR (status='waiting_source' AND attempts>=3))")
    args = []
    if not all_failed:
        query += " AND session_id IN (" + ",".join("?" for _ in session_ids) + ")"
        args = list(session_ids)
    rows = db.execute(query + " ORDER BY session_id", args).fetchall()
    items = [{"session_id": r["session_id"], "status": r["status"], "error_code": r["error_code"],
              "attempts": r["attempts"], "revision": r["revision"]} for r in rows]
    digest = hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()
    return items, digest


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--state-root", default=str(Path.home() / ".evolving-profile"))
    p.add_argument("--session-id", action="append", default=[])
    p.add_argument("--all-failed", action="store_true", help="every failed job instead of explicit sessions")
    p.add_argument("--reason", required=True, help="why the earlier failures were environmental")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--expected-plan-sha256")
    a = p.parse_args()
    if bool(a.session_id) == a.all_failed:
        p.error("give either --session-id ... or --all-failed")
    if a.apply and not a.expected_plan_sha256:
        p.error("--apply requires --expected-plan-sha256 from a dry run")

    path = Path(a.state_root).expanduser() / "context" / "context-incremental.sqlite"
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.isolation_level = None
    db.execute("BEGIN IMMEDIATE" if a.apply else "BEGIN")
    try:
        items, digest = plan(db, a.session_id, a.all_failed)
        if len(items) > MAX_GRANTS:
            raise SystemExit(f"refusing: {len(items)} jobs exceeds the {MAX_GRANTS}-grant bound")
        receipt = {"schema": "evolving-profile.retry-grant.v1", "dry_run": not a.apply, "model_calls": 0,
                   "plan_sha256": digest, "reason": a.reason, "jobs": items}
        if a.apply:
            if a.expected_plan_sha256 != digest:
                raise SystemExit("plan changed since the dry run; run the dry run again")
            now = time.time()
            for item in items:
                current = db.execute("SELECT * FROM jobs WHERE session_id=?", (item["session_id"],)).fetchone()
                _record_job_evidence(db, current, "operator_retry_grant",
                                     qualification={"reason": a.reason, "plan_sha256": digest, "granted_attempts": 1})
                db.execute("UPDATE jobs SET status='retrying', attempts=MIN(attempts,2), due=?, lease_until=0, token=NULL, "
                           "error_code=NULL WHERE session_id=?", (now, item["session_id"]))
            receipt["granted"] = len(items)
        db.execute("COMMIT" if a.apply else "ROLLBACK")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    print(json.dumps(receipt, ensure_ascii=False))


if __name__ == "__main__":
    main()
