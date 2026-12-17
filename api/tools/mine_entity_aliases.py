#!/usr/bin/env python3
"""Mine candidate entity aliases (EP 7.0 M3 round 2, D4). Dry-run by default; no model is called.

    # read-only: scan, print statistics, write every candidate to a file
    python tools/mine_entity_aliases.py --bank-id BANK --out candidates.jsonl --samples 30

    # write the high-confidence candidates in batches (needs --expect-db to equal current_database())
    python tools/mine_entity_aliases.py --bank-id BANK --apply --expect-db NAME \
        --min-confidence 0.85 --batch-size 100 --max-batches 1

    # undo one batch (the id is printed by --apply and kept in entities.metadata.alias_mining)
    python tools/mine_entity_aliases.py --bank-id BANK --rollback BATCH_ID --expect-db NAME

The database URL comes from --dsn or EVOLVING_PROFILE_API_DATABASE_URL. Without --apply/--rollback
the session is forced read-only. Recall only reads the aliases when
EVOLVING_PROFILE_API_RECALL_ALIAS_EXPANSION is on.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncpg  # noqa: E402

from evolving_profile_api.engine import alias_mining as am  # noqa: E402


def _dsn(args) -> str:
    dsn = args.dsn or os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL")
    if not dsn:
        raise SystemExit("no database URL: pass --dsn or set EVOLVING_PROFILE_API_DATABASE_URL")
    return dsn.strip().strip('"').replace("postgresql+asyncpg", "postgresql")


async def main_async(args) -> int:
    writing = bool(args.apply or args.rollback)
    conn = await asyncpg.connect(_dsn(args), statement_cache_size=0)
    try:
        db = await conn.fetchval("select current_database()")
        if writing and args.expect_db != db:
            raise SystemExit(f"refusing to write: current_database() is {db!r}, --expect-db was {args.expect_db!r}")
        if args.expect_db and args.expect_db != db:
            raise SystemExit(f"current_database() is {db!r}, --expect-db was {args.expect_db!r}")
        if not writing:
            await conn.execute("set default_transaction_read_only = on")
        schema = args.schema
        ents, units = f'"{schema}".entities', f'"{schema}".memory_units'

        if args.rollback:
            print(json.dumps(await am.rollback_batch(conn, ents, args.bank_id, args.rollback), ensure_ascii=False))
            return 0

        entities = await am.load_entities(conn, args.bank_id, ents)
        texts = [(i, t) async for i, t in am.iter_units(conn, args.bank_id, units)]
        min_conf = args.min_confidence if args.min_confidence is not None else (0.85 if args.apply else 0.0)
        cands = am.mine_candidates(texts, entities, min_confidence=min_conf)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as fh:
                for c in cands:
                    fh.write(json.dumps(c.as_dict(), ensure_ascii=False) + "\n")
        stats = {
            "database": db,
            "entities": len(entities),
            "entities_with_aliases_before": sum(1 for e in entities if e.aliases),
            "memories_scanned": len(texts),
            "candidates": len(cands),
            "entities_affected": len({c.entity_id for c in cands}),
            "by_pattern": dict(Counter(c.pattern for c in cands)),
            "by_confidence": dict(Counter(f">={t}" for c in cands for t in (0.9, 0.8, 0.6) if c.confidence >= t)),
        }
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        if args.samples:
            import random

            rng = random.Random(args.seed)
            for c in rng.sample(cands, min(args.samples, len(cands))):
                print(json.dumps({"entity": c.entity_id, "alias": c.alias, "pattern": c.pattern,
                                  "confidence": c.confidence, "support": c.support_count,
                                  "units": c.support[:2]}, ensure_ascii=False))
        if args.apply:
            batch_id = args.batch_id or am.new_batch_id()
            todo = cands[: args.batch_size * args.max_batches] if args.max_batches else cands
            for n in range(0, len(todo), args.batch_size):
                part = todo[n : n + args.batch_size]
                res = await am.apply_batch(conn, ents, args.bank_id, part, f"{batch_id}:{n // args.batch_size:04d}")
                print(json.dumps(res, ensure_ascii=False))
        else:
            print("dry-run: nothing written (use --apply --expect-db NAME to write)")
        return 0
    finally:
        await conn.close()


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--bank-id", required=True)
    p.add_argument("--dsn")
    p.add_argument("--schema", default="public")
    p.add_argument("--expect-db", help="required for --apply/--rollback; must equal current_database()")
    p.add_argument("--min-confidence", type=float, default=None,
                   help="default 0.0 for a dry-run, 0.85 with --apply (declarations, initialisms, spelling variants)")
    p.add_argument("--out", help="write all candidates here (JSON lines)")
    p.add_argument("--samples", type=int, default=0, help="print N random candidates")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--batch-size", type=int, default=100)
    p.add_argument("--max-batches", type=int, default=0, help="0 = all candidates")
    p.add_argument("--batch-id")
    p.add_argument("--rollback", metavar="BATCH_ID")
    return asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
