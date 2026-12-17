#!/usr/bin/env python3
"""Record which embedding model made a bank's stored vectors (EP 7.0 M3 round 2, H6). Dry-run by default.

    # show the running model's identity and every bank's stamp (read-only)
    python tools/stamp_embedding_model.py

    # stamp one bank with the running model: only after you are sure ALL its vectors came from it
    python tools/stamp_embedding_model.py --bank-id BANK --apply --expect-db NAME

With EVOLVING_PROFILE_API_RECALL_EMBEDDING_GUARD on, a recall compares the running model with the
stamp and skips the dense arms on a mismatch (the coverage report says so). A bank with no stamp
runs as before and is flagged ``unstamped``.

Changing the embedding model (procedure; this tool does not do the rebuild):
  1. keep the old model serving until the rebuild is done, or accept dense recall being skipped;
  2. re-embed every memory of the bank — including the warm tier (memory_unit_warm.embedding) and
     the mental models — with the NEW model, same dimension, in batches that can resume;
  3. only then switch the API to the new model and run this tool with --apply to re-stamp;
  4. rebuild the vector indexes (HNSW) if the metric or dimension changed.
Until step 3 the guard keeps the dense arms off for a bank still stamped with the old model.

The database URL comes from --dsn or EVOLVING_PROFILE_API_DATABASE_URL. The embedding settings are
read exactly as the API reads them (EVOLVING_PROFILE_API_EMBEDDINGS_* in the environment).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncpg  # noqa: E402

from evolving_profile_api.engine.embeddings import create_embeddings_from_env  # noqa: E402
from evolving_profile_api.engine.search import embedding_guard as eg  # noqa: E402


async def main_async(args) -> int:
    dsn = (args.dsn or os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL") or "").strip().strip('"')
    if not dsn:
        raise SystemExit("no database URL: pass --dsn or set EVOLVING_PROFILE_API_DATABASE_URL")
    emb = create_embeddings_from_env()
    await emb.initialize()
    current = eg.embedding_model_id(emb)
    print(json.dumps({"running_model": current, "details": eg.describe(emb)}, ensure_ascii=False, default=str))
    conn = await asyncpg.connect(dsn.replace("postgresql+asyncpg", "postgresql"), statement_cache_size=0)
    try:
        db = await conn.fetchval("select current_database()")
        banks_table = f'"{args.schema}".banks'
        if args.apply:
            if not args.bank_id or args.expect_db != db:
                raise SystemExit(f"--apply needs --bank-id and --expect-db equal to current_database() ({db!r})")
            await eg.write_stamp(conn, banks_table, args.bank_id, current, emb.dimension)
            print(f"stamped bank {args.bank_id!r} in {db!r} with {current}")
            return 0
        await conn.execute("set default_transaction_read_only = on")
        for row in await conn.fetch(f"SELECT bank_id FROM {banks_table} ORDER BY bank_id"):
            if args.bank_id and row["bank_id"] != args.bank_id:
                continue
            stamp = await eg.read_stamp(conn, banks_table, row["bank_id"])
            status = "unstamped" if not stamp else ("match" if stamp.get("id") == current else "MISMATCH")
            print(json.dumps({"bank": row["bank_id"], "status": status, "stamp": stamp}, ensure_ascii=False))
        print("dry-run: nothing written")
        return 0
    finally:
        await conn.close()


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dsn")
    p.add_argument("--schema", default="public")
    p.add_argument("--bank-id")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--expect-db")
    return asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
