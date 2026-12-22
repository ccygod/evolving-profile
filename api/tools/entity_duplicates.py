#!/usr/bin/env python3
"""List existing entities that are one name in several spellings. Read-only: it never merges anything.

    python tools/entity_duplicates.py --out entity-duplicates.json [--bank BANK] [--expect-db NAME]

New mentions are folded at write time (``engine/entity_resolver.py``, same key). Rows created before
that stay as they are; this prints which ones would belong together, for a person to decide on. In each
group ``keep`` is the row write-time folding already prefers (most mentions, then oldest).

The database URL comes from --dsn or EVOLVING_PROFILE_API_DATABASE_URL. The list holds entity names from
the memory bank, so keep the output file private.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

# Loaded by path: importing the engine package would pull in the whole API.
_KEY_FILE = Path(__file__).resolve().parents[1] / "evolving_profile_api" / "engine" / "entity_name_key.py"
_spec = importlib.util.spec_from_file_location("entity_name_key", _KEY_FILE)
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
entity_name_key = _module.entity_name_key


def group_duplicates(rows: list[dict]) -> list[dict]:
    """``rows``: id, bank_id, canonical_name, mention_count, unit_count, first_seen. Largest groups first."""
    by_key: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in rows:
        key = entity_name_key(row["canonical_name"])
        if key is not None:
            by_key[(row["bank_id"], key)].append(row)
    groups = []
    for (bank_id, key), members in by_key.items():
        if len(members) < 2:
            continue
        members.sort(key=lambda r: (-(r["mention_count"] or 0), str(r["first_seen"] or "9999"), str(r["id"])))
        groups.append({"bank_id": bank_id, "key": key, "keep": members[0], "duplicates": members[1:]})
    groups.sort(key=lambda g: (-sum(d["unit_count"] or 0 for d in g["duplicates"]), g["bank_id"], g["key"]))
    return groups


async def fetch_entities(conn, bank_id: str | None = None) -> list[dict]:
    rows = await conn.fetch(
        """
        SELECT e.id::text AS id, e.bank_id, e.canonical_name, e.mention_count, e.first_seen::text AS first_seen,
               (SELECT count(*) FROM public.unit_entities ue WHERE ue.entity_id = e.id) AS unit_count
        FROM public.entities e
        WHERE e.entity_kind <> 'label' AND ($1::text IS NULL OR e.bank_id = $1)
        """,
        bank_id,
    )
    return [dict(r) for r in rows]


async def _run(args: argparse.Namespace) -> int:
    import asyncpg

    dsn = args.dsn or os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL")
    if not dsn:
        print("no database URL: use --dsn or EVOLVING_PROFILE_API_DATABASE_URL", file=sys.stderr)
        return 2
    conn = await asyncpg.connect(
        dsn, server_settings={"default_transaction_read_only": "on", "statement_timeout": "60000"}
    )
    try:
        database = await conn.fetchval("SELECT current_database()")
        if args.expect_db and database != args.expect_db:
            print(f"connected to {database!r}, expected {args.expect_db!r}", file=sys.stderr)
            return 2
        rows = await fetch_entities(conn, args.bank)
    finally:
        await conn.close()
    groups = group_duplicates(rows)
    report = {
        "database": database,
        "entities": len(rows),
        "groups": len(groups),
        "extra_rows": sum(len(g["duplicates"]) for g in groups),
        "items": groups,
    }
    if args.out:
        out = Path(args.out)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        out.chmod(0o600)
    print(json.dumps({k: v for k, v in report.items() if k != "items"}, ensure_ascii=False))
    if not args.out:
        for g in groups:
            print(" <- ".join([g["keep"]["canonical_name"], *(d["canonical_name"] for d in g["duplicates"])]))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dsn")
    parser.add_argument("--bank", help="only this bank (default: all)")
    parser.add_argument("--expect-db", help="stop unless current_database() is this")
    parser.add_argument("--out", help="write the full list here as JSON (default: print the names)")
    return asyncio.run(_run(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
