#!/usr/bin/env python3
"""Find and (optionally) repair warm-tier leftovers. Dry-run by default; reversible.

    # list what is wrong (read-only; the default)
    python tools/clean_warm_tier.py

    # repair, writing a rollback manifest first
    python tools/clean_warm_tier.py --apply --expect-db NAME --manifest warm-cleanup.json

    # undo a previous --apply
    python tools/clean_warm_tier.py --rollback warm-cleanup.json --apply --expect-db NAME

What it looks for (``memory_unit_warm`` keeps the vector of a unit moved to the warm tier; the unit
row then has ``embedding IS NULL`` and ``metadata.memory_tier = 'warm'``):

  residual_vector  the unit is warm but has a vector again (a consolidation update wrote one back
                   before the fix in ``memories/warm_tier.py``). Repair: the current vector is copied
                   into the warm record and the unit's vector is cleared, so the unit is cold again
                   and ``restore`` brings back a current vector. Rollback copies the vector back and
                   puts the previous warm vector back.
  orphan           the warm record's unit no longer exists. Repair: the record is MARKED, not deleted
                   (``reason`` gets the prefix ``orphan:``). Rollback strips the prefix.

Nothing is ever deleted. ``--apply`` needs ``--expect-db`` equal to ``current_database()`` and runs
in one transaction. Never run it against a live database without a backup and the manifest.

The database URL comes from --dsn or EVOLVING_PROFILE_API_DATABASE_URL.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ORPHAN_PREFIX = "orphan:"


def _tables(schema: str) -> tuple[str, str]:
    return f'"{schema}".memory_units', f'"{schema}".memory_unit_warm'


async def find_issues(conn, schema: str = "public") -> dict[str, list[dict]]:
    """Read-only. ``{"residual_vector": [...], "orphan": [...]}`` with one small dict per record."""
    units, warm = _tables(schema)
    residual = await conn.fetch(
        f"""
        SELECT w.unit_id::text AS unit_id, w.reason, u.fact_type, u.bank_id
        FROM {warm} w JOIN {units} u ON u.id = w.unit_id
        WHERE u.embedding IS NOT NULL AND COALESCE(u.metadata->>'memory_tier', '') = 'warm'
        ORDER BY w.unit_id
        """
    )
    orphans = await conn.fetch(
        f"""
        SELECT w.unit_id::text AS unit_id, w.reason, w.bank_id
        FROM {warm} w LEFT JOIN {units} u ON u.id = w.unit_id
        WHERE u.id IS NULL AND w.reason NOT LIKE '{ORPHAN_PREFIX}%'
        ORDER BY w.unit_id
        """
    )
    return {"residual_vector": [dict(r) for r in residual], "orphan": [dict(r) for r in orphans]}


async def apply_repairs(conn, issues: dict[str, list[dict]], schema: str = "public") -> dict:
    """Repair inside one transaction and return the rollback manifest (nothing is deleted)."""
    units, warm = _tables(schema)
    manifest: dict = {"created_at": datetime.now(UTC).isoformat(), "schema": schema, "residual_vector": [], "orphan": []}
    async with conn.transaction():
        for item in issues["residual_vector"]:
            uid = item["unit_id"]
            row = await conn.fetchrow(
                f"SELECT w.embedding::text AS old_warm, u.embedding::text AS cur FROM {warm} w "
                f"JOIN {units} u ON u.id = w.unit_id "
                f"WHERE w.unit_id = $1::uuid AND u.embedding IS NOT NULL "
                f"AND COALESCE(u.metadata->>'memory_tier', '') = 'warm' FOR UPDATE OF w, u",
                uid,
            )
            if row is None:  # changed since the dry run
                continue
            manifest["residual_vector"].append({"unit_id": uid, "previous_warm_embedding": row["old_warm"]})
            await conn.execute(f"UPDATE {warm} SET embedding = $2::text::{await _emb_type(conn, schema)} WHERE unit_id = $1::uuid", uid, row["cur"])
            await conn.execute(f"UPDATE {units} SET embedding = NULL WHERE id = $1::uuid", uid)
        for item in issues["orphan"]:
            uid = item["unit_id"]
            done = await conn.execute(
                f"UPDATE {warm} SET reason = '{ORPHAN_PREFIX}' || reason "
                f"WHERE unit_id = $1::uuid AND reason NOT LIKE '{ORPHAN_PREFIX}%' "
                f"AND NOT EXISTS (SELECT 1 FROM {units} u WHERE u.id = {warm}.unit_id)",
                uid,
            )
            if done.endswith(" 1"):
                manifest["orphan"].append({"unit_id": uid})
    return manifest


async def rollback(conn, manifest: dict) -> dict:
    schema = manifest.get("schema", "public")
    units, warm = _tables(schema)
    counts = {"residual_vector": 0, "orphan": 0}
    emb_type = await _emb_type(conn, schema)
    async with conn.transaction():
        for item in manifest.get("residual_vector", []):
            uid = item["unit_id"]
            cur = await conn.fetchval(f"SELECT embedding::text FROM {warm} WHERE unit_id = $1::uuid", uid)
            if cur is None:
                continue
            await conn.execute(
                f"UPDATE {units} SET embedding = $2::text::{emb_type} WHERE id = $1::uuid AND embedding IS NULL", uid, cur
            )
            await conn.execute(
                f"UPDATE {warm} SET embedding = $2::text::{emb_type} WHERE unit_id = $1::uuid",
                uid,
                item.get("previous_warm_embedding"),
            )
            counts["residual_vector"] += 1
        for item in manifest.get("orphan", []):
            done = await conn.execute(
                f"UPDATE {warm} SET reason = substr(reason, {len(ORPHAN_PREFIX) + 1}) "
                f"WHERE unit_id = $1::uuid AND reason LIKE '{ORPHAN_PREFIX}%'",
                item["unit_id"],
            )
            counts["orphan"] += 1 if done.endswith(" 1") else 0
    return counts


async def _emb_type(conn, schema: str) -> str:
    units, _ = _tables(schema)
    return await conn.fetchval(
        "SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = $1::regclass AND attname = 'embedding'",
        units,
    )


async def main_async(args) -> int:
    import asyncpg

    dsn = (args.dsn or os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL") or "").strip().strip('"')
    if not dsn:
        raise SystemExit("no database URL: pass --dsn or set EVOLVING_PROFILE_API_DATABASE_URL")
    conn = await asyncpg.connect(dsn.replace("postgresql+asyncpg", "postgresql"), statement_cache_size=0)
    try:
        db = await conn.fetchval("select current_database()")
        if args.rollback:
            manifest = json.loads(Path(args.rollback).read_text(encoding="utf-8"))
            print(json.dumps({"database": db, "rollback_of": args.rollback,
                              "residual_vector": len(manifest["residual_vector"]), "orphan": len(manifest["orphan"])}))
            if not args.apply:
                print("dry-run: nothing written (add --apply --expect-db NAME)")
                return 0
            if args.expect_db != db:
                raise SystemExit(f"--expect-db must equal current_database() ({db!r})")
            print(json.dumps({"rolled_back": await rollback(conn, manifest)}))
            return 0
        if not args.apply:
            await conn.execute("set default_transaction_read_only = on")
        issues = await find_issues(conn, args.schema)
        print(json.dumps({"database": db, "residual_vector": len(issues["residual_vector"]), "orphan": len(issues["orphan"])}))
        for kind, items in issues.items():
            for item in items[: args.list]:
                print(json.dumps({"kind": kind, **item}, ensure_ascii=False))
        if not args.apply:
            print("dry-run: nothing written")
            return 0
        if args.expect_db != db:
            raise SystemExit(f"--apply needs --expect-db equal to current_database() ({db!r})")
        if not args.manifest:
            raise SystemExit("--apply needs --manifest PATH (the rollback file)")
        manifest = await apply_repairs(conn, issues, args.schema)
        Path(args.manifest).write_text(json.dumps(manifest), encoding="utf-8")
        print(json.dumps({"applied": {k: len(manifest[k]) for k in ("residual_vector", "orphan")}, "manifest": args.manifest}))
        return 0
    finally:
        await conn.close()


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dsn")
    p.add_argument("--schema", default="public")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--expect-db")
    p.add_argument("--manifest", help="where --apply writes the rollback manifest")
    p.add_argument("--rollback", help="undo the repairs recorded in this manifest")
    p.add_argument("--list", type=int, default=20, help="how many records of each kind to print")
    return asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
