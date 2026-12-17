#!/usr/bin/env python3
"""Supersession backfill (EP 7.0 M2, E3). Dry-run by default; never calls a model.

Examples::

    # read-only report (the session is forced read-only)
    python tools/supersession_backfill.py --bank-id BANK --dry-run --samples 30 --out report.json

    # (a) exact duplicates, 200 groups per batch, resumable
    python tools/supersession_backfill.py --bank-id BANK --apply duplicates \\
        --batch-size 200 --checkpoint state.json --journal journal.jsonl

    # (b) write verdicts produced by an adjudicator (one JSON object per line:
    #     {"old": ID, "new": ID, "verdict": "supersede|conflict|coexist", "reason": "..."})
    python tools/supersession_backfill.py --bank-id BANK --apply decisions --decisions verdicts.jsonl

    # undo one batch
    python tools/supersession_backfill.py --bank-id BANK --rollback BATCH_ID

The database URL comes from ``--dsn`` or ``EVOLVING_PROFILE_API_DATABASE_URL``. ``--expect-db``
refuses to run when ``current_database()`` differs (guards against a derived DSN pointing at the
wrong database).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

import asyncpg

from evolving_profile_api.engine.memories import supersession_backfill as bf
from evolving_profile_api.engine.memories.supersession_store import rollback_batch


def fq_table(name: str) -> str:
    return f"public.{name}"


class _Pool:
    """Minimal pool over one connection (the tool is single-threaded)."""

    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        conn = self._conn

        class _Ctx:
            async def __aenter__(self_inner):
                return conn

            async def __aexit__(self_inner, *exc):
                return False

        return _Ctx()


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dsn", default=os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL"))
    p.add_argument("--expect-db", default=None, help="Refuse to run unless current_database() equals this.")
    p.add_argument("--bank-id", required=True)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--apply", choices=("duplicates", "decisions"))
    mode.add_argument("--rollback", metavar="BATCH_ID")
    p.add_argument("--batch-size", type=int, default=200)
    p.add_argument("--max-batches", type=int, default=None)
    p.add_argument("--checkpoint", type=Path, default=None)
    p.add_argument("--journal", type=Path, default=None)
    p.add_argument("--decisions", type=Path, default=None)
    p.add_argument("--hub-mentions", type=int, default=1000)
    p.add_argument("--samples", type=int, default=30)
    p.add_argument("--out", type=Path, default=None, help="Write the JSON report here.")
    p.add_argument("--emit-candidates", type=Path, default=None, help="Write (b) candidate pairs as JSONL.")
    return p.parse_args(argv)


async def run(args: argparse.Namespace) -> dict:
    if not args.dsn:
        raise SystemExit("database URL missing (--dsn or EVOLVING_PROFILE_API_DATABASE_URL)")
    conn = await asyncpg.connect(args.dsn)
    try:
        db = await conn.fetchval("select current_database()")
        if args.expect_db and db != args.expect_db:
            raise SystemExit(f"current_database() is {db!r}, expected {args.expect_db!r}")
        writing = bool(args.apply or args.rollback)
        if not writing:
            await conn.execute("SET default_transaction_read_only = on")
        pool = _Pool(conn)
        journal_fh = args.journal.open("a", encoding="utf-8") if (writing and args.journal) else None

        def journal(entry: dict) -> None:
            if journal_fh is not None:
                journal_fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                journal_fh.flush()

        try:
            if args.rollback:
                async with conn.transaction():
                    rep = await rollback_batch(conn, fq_table, bank_id=args.bank_id, batch_id=args.rollback)
                journal({"op": "rollback", **asdict(rep)})
                return {"database": db, "rollback": asdict(rep)}

            groups = await bf.load_duplicate_groups(conn, fq_table, args.bank_id)
            pairs = await bf.load_value_candidates(conn, fq_table, args.bank_id, hub_mentions=args.hub_mentions)

            if args.apply == "duplicates":
                cp = bf.Checkpoint.load(args.checkpoint)
                cp = await bf.apply_duplicate_groups(
                    pool,
                    fq_table,
                    bank_id=args.bank_id,
                    groups=groups,
                    batch_size=args.batch_size,
                    max_batches=args.max_batches,
                    checkpoint=cp,
                    checkpoint_path=args.checkpoint,
                    journal=journal,
                )
                return {"database": db, "checkpoint": asdict(cp)}
            if args.apply == "decisions":
                if not args.decisions:
                    raise SystemExit("--apply decisions needs --decisions FILE")
                decisions = [json.loads(line) for line in args.decisions.read_text(encoding="utf-8").splitlines() if line.strip()]
                by_key = {(p.old_id, p.new_id): p for p in pairs}
                result = await bf.apply_decisions(
                    pool, fq_table, bank_id=args.bank_id, decisions=decisions, pairs_by_key=by_key, journal=journal
                )
                return {"database": db, "decisions": result}

            # dry run
            authority = await bf.authority_distribution(conn, fq_table, args.bank_id)
            if args.emit_candidates:
                with args.emit_candidates.open("w", encoding="utf-8") as fh:
                    for p in pairs:
                        fh.write(json.dumps(asdict(p), ensure_ascii=False) + "\n")
            dup_rows = sum(len(g.others) for g in groups)
            merge_modes = {"max": 0, "sum": 0}
            for g in groups:
                for mode in g.merge_modes.values():
                    merge_modes[mode] = merge_modes.get(mode, 0) + 1
            n = max(0, args.samples)
            half = n // 2
            return {
                "database": db,
                "bank_id": args.bank_id,
                "duplicates": {
                    "groups": len(groups),
                    "rows_to_supersede": dup_rows,
                    "proof_merge_modes": merge_modes,
                    "by_fact_type": {
                        ft: sum(1 for g in groups if g.fact_type == ft) for ft in sorted({g.fact_type for g in groups})
                    },
                    "samples": [
                        {"keeper": g.keeper, "others": g.others[:3], "n": 1 + len(g.others), "brief": g.brief}
                        for g in groups[:half]
                    ],
                },
                "value_candidates": {
                    **bf.summarize_pairs(pairs),
                    "samples": [asdict(p) for p in pairs[: n - half]],
                },
                "source_authority": authority,
            }
        finally:
            if journal_fh is not None:
                journal_fh.close()
    finally:
        await conn.close()


def main(argv=None) -> None:
    args = parse_args(argv)
    report = asyncio.run(run(args))
    text = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    print(text if not args.out else json.dumps({k: v for k, v in report.items() if k != "value_candidates"}, default=str)[:2000])


if __name__ == "__main__":
    sys.exit(main())
