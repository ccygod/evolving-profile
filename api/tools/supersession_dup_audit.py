"""Read-only audit of duplicate batches already applied (review A2, 2026-12-17).

Before the A2 fix, ``supersession_backfill --apply duplicates`` kept the EARLIEST copy of each
group and hid the later ones, and grouped without looking at tags. Two consequences for batches
already in a bank:

* **reversal risk** — a later copy from another session restated the value AFTER a different
  value had been stated ("45" at t1, "50" at t2, "45" again at t3). The surviving keeper looks
  as old as t1, so value adjudication would read "45 -> 50" and hide the current 45.
* **cross scope** — a hidden copy carried a different tag set than its keeper, so a tag-scoped
  recall in the copy's scope no longer finds the fact.

This tool counts both, per batch, from the database alone. It never writes (the session is
read-only) and prints ids and counts only, never memory text.

    python tools/supersession_dup_audit.py --bank-id BANK --expect-db DBNAME [--out report.json]

Groups and batches listed under ``batches_to_redo`` are the candidates for
``supersession_backfill --rollback <batch>`` followed by a new ``--apply duplicates`` with the
fixed code (which records ``ep_last_affirmed_at`` and splits by tags). That decision is the
operator's; this tool only measures.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from evolving_profile_api.engine.memories.exact_dedup import provenance  # noqa: E402
from evolving_profile_api.engine.memories.source_authority import classify_source_authority  # noqa: E402
from evolving_profile_api.engine.memories.supersession_rules import (  # noqa: E402
    attribute_keyword_regex,
    extract_claims,
    roles_incompatible,
    values_differ,
)


def _meta(value):
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value) if value else {}
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _known(row):
    return row["mentioned_at"] or row["created_at"]


def _qualifies(other, claim, kept_known, latest_known) -> bool:
    """``other`` states a different value of ``claim``'s attribute between the two times."""
    when = _known(other)
    if when is None or kept_known is None or not (kept_known < when < latest_known):
        return False
    for c in extract_claims(other["text"]):
        if c.attribute == claim.attribute and c.kind == claim.kind:
            return values_differ(c.kind, c.value, claim.value) and roles_incompatible(c, claim) is None
    return False


async def audit(conn, bank_id: str, hub_mentions: int = 1000, samples: int = 10) -> dict:
    copies = await conn.fetch(
        """
        SELECT c.id, c.superseded_by_id AS keeper, c.text, c.fact_type, c.metadata, c.document_id,
               c.mentioned_at, c.created_at, COALESCE(ARRAY(SELECT unnest(c.tags) ORDER BY 1), '{}') AS tk,
               c.metadata->>'ep_supersession_batch' AS batch
        FROM public.memory_units c
        WHERE c.bank_id = $1 AND c.supersession_scope = 'duplicate' AND c.superseded_by_id IS NOT NULL
        """,
        bank_id,
    )
    by_keeper: dict[str, list] = defaultdict(list)
    for r in copies:
        by_keeper[str(r["keeper"])].append(r)
    keepers = {
        str(r["id"]): r
        for r in await conn.fetch(
            """
            SELECT id, text, fact_type, metadata, document_id, mentioned_at, created_at, superseded_by_id,
                   COALESCE(ARRAY(SELECT unnest(tags) ORDER BY 1), '{}') AS tk
            FROM public.memory_units WHERE bank_id = $1 AND id = ANY($2::uuid[])
            """,
            bank_id,
            [r["keeper"] for r in copies] or [],
        )
    }
    later_groups: dict[str, object] = {}  # keeper id -> latest later reaffirmation time
    cross_scope: set[str] = set()
    for kid, rows in by_keeper.items():
        k = keepers.get(kid)
        if k is None:
            continue
        klevel = classify_source_authority(k["text"], _meta(k["metadata"]), k["fact_type"])[0]
        kprov = provenance(k["metadata"], k["document_id"])
        latest = None
        for r in rows:
            if list(r["tk"]) != list(k["tk"]):
                cross_scope.add(kid)
            if _known(r) is None or _known(k) is None or _known(r) <= _known(k):
                continue
            if kprov.overlaps(provenance(r["metadata"], r["document_id"])):
                continue  # same session re-import: not a restatement
            if classify_source_authority(r["text"], _meta(r["metadata"]), r["fact_type"])[0] != klevel:
                continue
            latest = _known(r) if latest is None or _known(r) > latest else latest
        if latest is not None:
            later_groups[kid] = latest

    # value-bearing keepers among them, and their neighbours sharing a non-hub entity
    claims = {kid: extract_claims(keepers[kid]["text"]) for kid in later_groups}
    valued = [kid for kid, cl in claims.items() if cl]
    risky: dict[str, list[str]] = {}
    if valued:
        pattern = attribute_keyword_regex()
        neighbours = await conn.fetch(
            """
            SELECT ue_k.unit_id AS keeper, mu.id, mu.text, mu.mentioned_at, mu.created_at
            FROM public.unit_entities ue_k
            JOIN public.entities e ON e.id = ue_k.entity_id AND e.mention_count <= $3
            JOIN public.unit_entities ue ON ue.entity_id = ue_k.entity_id AND ue.unit_id <> ue_k.unit_id
            JOIN public.memory_units mu ON mu.id = ue.unit_id
            WHERE ue_k.unit_id = ANY($2::uuid[]) AND mu.bank_id = $1
              AND mu.fact_type IN ('world', 'experience') AND mu.text ~* $4
              AND COALESCE(mu.supersession_scope, '') <> 'duplicate'
            """,
            bank_id,
            [keepers[k]["id"] for k in valued],
            hub_mentions,
            pattern,
        )
        seen: set[tuple[str, str]] = set()
        for n in neighbours:
            kid, oid = str(n["keeper"]), str(n["id"])
            if (kid, oid) in seen:
                continue
            seen.add((kid, oid))
            for claim in claims[kid]:
                if _qualifies(n, claim, _known(keepers[kid]), later_groups[kid]):
                    risky.setdefault(kid, []).append(oid)
                    break

    batches_risky: dict[str, int] = defaultdict(int)
    batches_scope: dict[str, int] = defaultdict(int)
    for kid in risky:
        for b in {r["batch"] for r in by_keeper[kid]}:
            batches_risky[b or "unknown"] += 1
    for kid in cross_scope:
        for b in {r["batch"] for r in by_keeper[kid]}:
            batches_scope[b or "unknown"] += 1
    all_batches = sorted({r["batch"] or "unknown" for r in copies})
    return {
        "bank_id": bank_id,
        "duplicate_batches": len(all_batches),
        "hidden_copies": len(copies),
        "groups": len(by_keeper),
        "groups_with_later_restatement": len(later_groups),
        "of_which_value_bearing": len(valued),
        "reversal_risk_groups": len(risky),
        "cross_scope_groups": len(cross_scope),
        "batches_to_redo": sorted(set(batches_risky) | set(batches_scope)),
        "reversal_risk_by_batch": dict(sorted(batches_risky.items())),
        "cross_scope_by_batch": dict(sorted(batches_scope.items())),
        "samples": {
            "reversal_risk": [{"keeper": k, "between": v[:3]} for k, v in list(risky.items())[:samples]],
            "cross_scope": sorted(cross_scope)[:samples],
        },
    }


async def run(args) -> dict:
    if not args.dsn:
        raise SystemExit("database URL missing (--dsn or EVOLVING_PROFILE_API_DATABASE_URL)")
    conn = await asyncpg.connect(args.dsn)
    try:
        await conn.execute("SET default_transaction_read_only = on")
        db = await conn.fetchval("select current_database()")
        if args.expect_db and db != args.expect_db:
            raise SystemExit(f"current_database() is {db!r}, expected {args.expect_db!r}")
        report = await audit(conn, args.bank_id, args.hub_mentions, args.samples)
        report["database"] = db
        return report
    finally:
        await conn.close()


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dsn", default=os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL"))
    p.add_argument("--expect-db", default=None)
    p.add_argument("--bank-id", required=True)
    p.add_argument("--hub-mentions", type=int, default=1000)
    p.add_argument("--samples", type=int, default=10)
    p.add_argument("--out", type=Path, default=None)
    return p.parse_args(argv)


def main(argv=None) -> None:
    args = parse_args(argv)
    report = asyncio.run(run(args))
    text = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    sys.exit(main())
