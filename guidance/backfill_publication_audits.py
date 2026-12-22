"""Give active units that were published without an audit the audit activate() now writes.

Uses the stored publication review; no model call, no payload change. Dry run by
default; --apply first copies the registry to --backup.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sqlite3

from mcp_runtime import load_repository
from repository import publication_audit


def live_memory_ids(ids: set[str], dsn: str) -> set[str]:
    import psycopg2

    with psycopg2.connect(dsn) as db, db.cursor() as cur:
        cur.execute("SET default_transaction_read_only = on")
        cur.execute("SELECT id::text FROM memory_units WHERE id::text = ANY(%s) AND superseded_by_id IS NULL", (sorted(ids),))
        return {row[0] for row in cur.fetchall()}


def plan(repo, live: set[str] | None) -> list[tuple[dict, dict]]:
    """``live`` None skips the evidence check."""
    rows = []
    with repo._conn() as db:
        for unit in repo.active_units():
            if unit["preference_audit"]["state"] != "not_reviewed":
                continue
            published = db.execute("SELECT review_json FROM publications WHERE unit_id=? AND state='active' "
                                   "ORDER BY activated_at DESC LIMIT 1", (unit["id"],)).fetchone()
            ids = memory_ids(unit)
            alive = live is None or not ids or bool(ids & live)
            rows.append((unit, publication_audit(unit, json.loads(published[0]) if published else {}, live_evidence=alive)))
    return rows


def memory_ids(unit: dict) -> set[str]:
    return {str(ref["memory_id"]) for ref in unit.get("evidence_refs") or [] if ref.get("memory_id")}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--dsn", default=os.getenv("EVOLVING_PROFILE_API_DATABASE_URL"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup")
    args = parser.parse_args()
    if not args.dsn:
        parser.error("--dsn is required to check that the evidence is still live")
    repo = load_repository(args.config)
    ids = set().union(*(memory_ids(u) for u in repo.active_units() if u["preference_audit"]["state"] == "not_reviewed"), set())
    rows = plan(repo, live_memory_ids(ids, args.dsn))
    print(json.dumps({"apply": args.apply, "states": Counter(a["state"] for _, a in rows),
                      "scopes": Counter(a["scope_level"] for _, a in rows),
                      "not_approved": [[u["id"], a["state"], a["reason"], u["text"][:60]] for u, a in rows if a["state"] != "approved"]},
                     ensure_ascii=False, indent=1))
    if args.apply:
        if not args.backup or Path(args.backup).exists():
            parser.error("--apply needs --backup pointing to a new file")
        with sqlite3.connect(repo.path) as source, sqlite3.connect(args.backup) as target:
            source.backup(target)
        for unit, audit in rows:
            repo.set_unit_audit(unit["id"], unit["revision"], audit)


if __name__ == "__main__":
    main()
