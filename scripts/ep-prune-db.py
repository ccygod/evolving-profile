#!/usr/bin/env python3
"""Prune old EP audit_log and llm_requests rows to keep Postgres and daily backups lean."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HOST_ADAPTER = Path(__file__).resolve().parents[1] / "runtime" / "host-adapter"
if str(HOST_ADAPTER) not in sys.path:
    sys.path.insert(0, str(HOST_ADAPTER))


def run(*, days: int = 14, dry_run: bool = False, vacuum: bool = False) -> dict:
    from lib.exhaustive_query import _connect

    conn = _connect()
    conn.rollback()
    conn.set_session(autocommit=True)
    report: dict = {"days": days, "dry_run": dry_run, "tables": {}}
    try:
        with conn.cursor() as cur:
            for table, ts_col in (("public.audit_log", "started_at"), ("public.llm_requests", "started_at")):
                if dry_run:
                    cur.execute(
                        f"SELECT count(*) FROM {table} WHERE {ts_col} < NOW() - (%s || ' days')::interval",
                        (str(days),),
                    )
                    report["tables"][table] = {"would_delete": cur.fetchone()[0]}
                else:
                    cur.execute(
                        f"DELETE FROM {table} WHERE {ts_col} < NOW() - (%s || ' days')::interval",
                        (str(days),),
                    )
                    deleted = cur.rowcount
                    if vacuum and deleted > 0:
                        cur.execute(f"VACUUM {table}")
                    cur.execute(f"SELECT count(*), pg_size_pretty(pg_total_relation_size('{table}')) FROM {table}")
                    remaining, size = cur.fetchone()
                    report["tables"][table] = {"deleted": deleted, "remaining": remaining, "size": size}
            op_days = max(30, days)
            if dry_run:
                cur.execute(
                    "SELECT count(*) FROM public.async_operations WHERE status IN ('completed','failed','cancelled') AND updated_at < NOW() - (%s || ' days')::interval",
                    (str(op_days),),
                )
                report["tables"]["public.async_operations"] = {"would_delete": cur.fetchone()[0]}
            else:
                cur.execute(
                    "DELETE FROM public.async_operations WHERE status IN ('completed','failed','cancelled') AND updated_at < NOW() - (%s || ' days')::interval",
                    (str(op_days),),
                )
                deleted = cur.rowcount
                if vacuum and deleted > 0:
                    cur.execute("VACUUM public.async_operations")
                cur.execute("SELECT count(*), pg_size_pretty(pg_total_relation_size('public.async_operations')) FROM public.async_operations")
                remaining, size = cur.fetchone()
                report["tables"]["public.async_operations"] = {"deleted": deleted, "remaining": remaining, "size": size}
    finally:
        conn.close()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--vacuum", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(days=max(1, args.days), dry_run=args.dry_run, vacuum=args.vacuum), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
