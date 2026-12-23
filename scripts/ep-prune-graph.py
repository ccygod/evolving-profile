#!/usr/bin/env python3
"""Prune redundant low-weight memory_links edges while preserving top-K semantic and all causal/entity edges."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HOST_ADAPTER = Path(__file__).resolve().parents[1] / "runtime" / "host-adapter"
if str(HOST_ADAPTER) not in sys.path:
    sys.path.insert(0, str(HOST_ADAPTER))


def run(*, top_k_semantic: int = 10, min_temporal_weight: float = 0.75, dry_run: bool = False, vacuum: bool = True) -> dict:
    from lib.exhaustive_query import _connect

    conn = _connect()
    conn.rollback()
    conn.set_session(autocommit=True)
    report: dict = {"top_k_semantic": top_k_semantic, "min_temporal_weight": min_temporal_weight, "dry_run": dry_run}
    try:
        with conn.cursor() as cur:
            if dry_run:
                cur.execute(
                    """
                    WITH ranked AS (
                        SELECT ctid, row_number() OVER (PARTITION BY from_unit_id ORDER BY weight DESC, to_unit_id) AS rn
                        FROM public.memory_links WHERE link_type = 'semantic'
                    )
                    SELECT count(*) FROM ranked WHERE rn > %s
                    """,
                    (top_k_semantic,),
                )
                report["would_delete_semantic"] = cur.fetchone()[0]
                cur.execute(
                    "SELECT count(*) FROM public.memory_links WHERE link_type = 'temporal' AND weight < %s",
                    (min_temporal_weight,),
                )
                report["would_delete_temporal"] = cur.fetchone()[0]
            else:
                cur.execute(
                    """
                    WITH ranked AS (
                        SELECT ctid, row_number() OVER (PARTITION BY from_unit_id ORDER BY weight DESC, to_unit_id) AS rn
                        FROM public.memory_links WHERE link_type = 'semantic'
                    )
                    DELETE FROM public.memory_links WHERE ctid IN (SELECT ctid FROM ranked WHERE rn > %s)
                    """,
                    (top_k_semantic,),
                )
                report["deleted_semantic"] = cur.rowcount
                cur.execute(
                    "DELETE FROM public.memory_links WHERE link_type = 'temporal' AND weight < %s",
                    (min_temporal_weight,),
                )
                report["deleted_temporal"] = cur.rowcount
                if vacuum and (report["deleted_semantic"] > 0 or report["deleted_temporal"] > 0):
                    cur.execute("VACUUM ANALYZE public.memory_links")
                cur.execute("SELECT count(*), pg_size_pretty(pg_total_relation_size('public.memory_links')) FROM public.memory_links")
                remaining, size = cur.fetchone()
                report["remaining_links"] = remaining
                report["table_size"] = size
    finally:
        conn.close()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--min-temporal-weight", type=float, default=0.75)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-vacuum", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(top_k_semantic=max(3, args.top_k), min_temporal_weight=args.min_temporal_weight,
                         dry_run=args.dry_run, vacuum=not args.no_vacuum), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
