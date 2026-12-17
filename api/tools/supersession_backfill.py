#!/usr/bin/env python3
"""Supersession backfill (EP 7.0 M2, E3). Dry-run by default.

Only ``--apply adjudicate`` calls a model (the API's own consolidation model wrapper, run as
background work under the daily token guard, with usage reported to the off-ledger log so the
API's budget counts it). Every other mode is model-free.

Examples::

    # read-only report (the session is forced read-only)
    python tools/supersession_backfill.py --bank-id BANK --dry-run --samples 30 --out report.json

    # (a) exact duplicates, 200 groups per batch, resumable
    python tools/supersession_backfill.py --bank-id BANK --apply duplicates \\
        --batch-size 200 --checkpoint state.json --journal journal.jsonl

    # (b) write verdicts produced by an adjudicator (one JSON object per line:
    #     {"old": ID, "new": ID, "verdict": "supersede|conflict|coexist", "reason": "..."})
    python tools/supersession_backfill.py --bank-id BANK --apply decisions --decisions verdicts.jsonl

    # undo one batch (any batch: duplicates, decisions, adjudicate)
    python tools/supersession_backfill.py --bank-id BANK --rollback BATCH_ID

Backlog adjudication (E3 second half) — spot-check first, then scale up:

    # 0. what would be adjudicated, and roughly how many tokens (read-only, no model)
    python tools/supersession_backfill.py --bank-id BANK --apply adjudicate --dry-run \
        --checkpoint adj.json --verdicts-out verdicts.jsonl --attribute price

    # 1. a first small batch: 40 calls, one attribute
    python tools/supersession_backfill.py --bank-id BANK --apply adjudicate --max-calls 40 \
        --attribute price --checkpoint adj.json --journal adj-journal.jsonl --verdicts-out verdicts.jsonl

    # 2. read verdicts.jsonl (verdict, gated action, reasons per pair). If a batch looks wrong:
    python tools/supersession_backfill.py --bank-id BANK --rollback backfill-adjudicate:...

    # 3. the rest (re-runs skip every pair that already has a verdict; same files resume)
    python tools/supersession_backfill.py --bank-id BANK --apply adjudicate --max-calls 1000 \
        --checkpoint adj.json --journal adj-journal.jsonl --verdicts-out verdicts.jsonl

When the daily budget pauses background work the run writes what it has, records the pause in
the checkpoint and exits 0; run the same command again after the reset. Pairs that were not
adjudicated carry no mark.

The database URL comes from ``--dsn`` or ``EVOLVING_PROFILE_API_DATABASE_URL``. ``--expect-db``
refuses to run when ``current_database()`` differs (guards against a derived DSN pointing at the
wrong database). Any mode that writes (``--apply`` without ``--dry-run``, ``--rollback``)
requires it.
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
    mode.add_argument("--apply", choices=("duplicates", "decisions", "adjudicate"))
    mode.add_argument("--rollback", metavar="BATCH_ID")
    p.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Without --apply: the read-only report (the default). With --apply adjudicate: list the "
        "pairs that would be adjudicated and the estimated tokens; no model, no writes.",
    )
    p.add_argument("--max-calls", type=int, default=40, help="adjudicate: model calls in this run (default 40).")
    p.add_argument("--attribute", default="", help="Comma-separated attributes (price,version,date,count).")
    p.add_argument("--verdicts-out", type=Path, default=None, help="adjudicate: append one JSON line per verdict.")
    p.add_argument("--adjudicate-batch", type=int, default=20, help="adjudicate: pairs per write batch.")
    p.add_argument(
        "--pause-at",
        choices=("downgrade", "hard_cap"),
        default="downgrade",
        help="adjudicate: daily budget tier at which the run pauses (default downgrade: backlog work yields first).",
    )
    p.add_argument("--no-role-screen", action="store_true", help="Candidate list without the role screen (for comparison).")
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
    writing = bool((args.apply and not args.dry_run) or args.rollback)
    if writing and not args.expect_db:
        raise SystemExit("--expect-db is required with --apply / --rollback (name the database you mean to write)")
    conn = await asyncpg.connect(args.dsn)
    try:
        db = await conn.fetchval("select current_database()")
        if args.expect_db and db != args.expect_db:
            raise SystemExit(f"current_database() is {db!r}, expected {args.expect_db!r}")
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

            attributes = [a.strip() for a in (args.attribute or "").split(",") if a.strip()] or None
            drops: dict[str, int] = {}
            pairs = await bf.load_value_candidates(
                conn,
                fq_table,
                args.bank_id,
                hub_mentions=args.hub_mentions,
                attributes=attributes,
                role_screen=not args.no_role_screen,
                drops=drops,
            )
            if args.apply == "adjudicate":
                return await _adjudicate(args, conn, pool, db, pairs, drops, journal)
            groups = await bf.load_duplicate_groups(conn, fq_table, args.bank_id)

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
                    "role_screen_drops": drops,
                    "samples": [asdict(p) for p in pairs[: n - half]],
                },
                "source_authority": authority,
            }
        finally:
            if journal_fh is not None:
                journal_fh.close()
    finally:
        await conn.close()


async def _budget_gate_factory(dsn: str, pause_at: str):
    """A gate reading the API's daily token guard (same settings file, same llm_requests sum,
    plus the off-ledger log this tool writes to)."""
    from evolving_profile_api.engine.daily_token_budget import get_daily_token_budget

    budget_pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
    tiers = {"hard_cap"} if pause_at == "hard_cap" else {"hard_cap", "downgrade"}

    async def gate() -> str | None:
        state = await get_daily_token_budget(budget_pool, force_refresh=True)
        if not state.get("enabled", True):
            return None
        tier = state.get("effective_tier")
        if tier in tiers:
            return f"daily_token_budget_{tier}:{state.get('today_tokens')}"
        return None

    return gate, budget_pool


def build_llm_config():
    """The consolidation model wrapper exactly as the API builds it (same env, same members,
    same call defaults). The engine is not initialised: no pool, no workers, no model loads."""
    from evolving_profile_api.engine.memory_engine import MemoryEngine

    engine = MemoryEngine(run_migrations=False, skip_llm_verification=True)
    return engine._consolidation_llm_config


async def _adjudicate(args, conn, pool, db, pairs, drops, journal) -> dict:
    from evolving_profile_api.engine.memories import supersession_adjudicate as adj

    cp = adj.AdjudicationCheckpoint.load(args.checkpoint)
    if args.dry_run:
        await conn.execute("SET default_transaction_read_only = on")
        skip = set(cp.done) | adj.load_verdict_keys(args.verdicts_out)
        todo, skipped = await adj.pending_pairs(conn, fq_table, bank_id=args.bank_id, pairs=pairs, skip_keys=skip)
        tokens = sum(vp.est_tokens for vp, _p in todo)
        first = todo[: max(0, args.max_calls)]
        return {
            "database": db,
            "mode": "adjudicate-dry-run",
            "candidates": len(pairs),
            "role_screen_drops": drops,
            "skipped": skipped,
            "pending": len(todo),
            "pending_by_attribute": bf.summarize_pairs([vp for vp, _p in todo])["by_attribute"],
            "est_tokens_all_pending": tokens,
            "this_run_calls": len(first),
            "est_tokens_this_run": sum(vp.est_tokens for vp, _p in first),
            "this_run_pairs": [
                {"old": vp.old_id, "new": vp.new_id, "attribute": vp.attribute, "est_tokens": vp.est_tokens}
                for vp, _p in first
            ],
            "checkpoint_paused": cp.paused,
        }

    from evolving_profile_api.engine.daily_token_budget import reset_background_work, set_background_work
    from evolving_profile_api.engine.multi_llm import patient_background_work
    from evolving_profile_api.engine.offledger_usage import OffLedgerRecorder
    from evolving_profile_api.tracing import register_span_recorder, unregister_span_recorder

    gate, budget_pool = await _budget_gate_factory(args.dsn, args.pause_at)
    recorder = OffLedgerRecorder("supersession_backfill_adjudicate")
    register_span_recorder(recorder)
    token = set_background_work(True)
    try:
        llm = build_llm_config()
        with patient_background_work(args.pause_at == "downgrade"):
            rep = await adj.adjudicate_backlog(
                pool,
                fq_table,
                bank_id=args.bank_id,
                pairs=pairs,
                llm_config=llm,
                max_calls=max(0, args.max_calls),
                batch_size=args.adjudicate_batch,
                checkpoint=cp,
                checkpoint_path=args.checkpoint,
                journal=journal,
                verdicts_out=args.verdicts_out,
                budget_gate=gate,
            )
    finally:
        reset_background_work(token)
        unregister_span_recorder(recorder)
        await budget_pool.close()
    return {
        "database": db,
        "mode": "adjudicate",
        "report": asdict(rep),
        "tokens_reported": recorder.tokens,
        "checkpoint_paused": cp.paused,
    }


def main(argv=None) -> None:
    args = parse_args(argv)
    report = asyncio.run(run(args))
    text = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    print(text if not args.out else json.dumps({k: v for k, v in report.items() if k != "value_candidates"}, default=str)[:2000])


if __name__ == "__main__":
    sys.exit(main())
