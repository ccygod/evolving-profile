#!/usr/bin/env python3
"""Failure ledger cleanup for consolidation and mental-model refresh (EP 7.0 M2, E8).

Dry-run by default: reads ``async_operations`` (failed ``consolidation`` /
``refresh_mental_model``) and ``memory_units.consolidation_failed_at`` in a read-only session,
classifies every failure and prints what would be done with it. Nothing is written unless
``--apply`` is given.

Classes (from the stored error message):

=====================  =========================================================================
``key_expired``        authentication / invalid key (401/403, "invalid api key")
``budget_paused``      daily budget pause / rate-limit reset that ended as a failure
``too_long``           output hit the token cap (``OutputTooLongError``, finish_reason=length)
``timeout``            the operation timed out (long inputs make this likely)
``structured_output``  the model's structured output could not be parsed / applied
``lease_expired``      the worker lost its lease (restart, crash) — not a property of the input
``deploy_error``       a code error at the time (SyntaxError, ImportError, …)
``provider_request``   the provider rejected the request shape (400: unsupported parameter, …)
``retrieval``          reflect retrieval unavailable
``other``              anything else
=====================  =========================================================================

Actions:

``abandon``             a newer run of the same work (same bank for consolidation, same mental
                        model for a refresh) has completed or is queued: retrying the old one
                        would repeat it. With ``--apply`` the row is set to ``cancelled`` with
                        ``result_metadata.ep_abandoned`` (reason + previous status); ``--undo``
                        puts such rows back to ``failed``.
``retry_now``           no newer run, and the class is transient → ``POST …/operations/{id}/retry``.
``retry_after_deploy``  no newer run, and the class is fixed by the E4/E8 code changes (too long,
                        timeout) → retry only after those changes are live.
``recover_after_deploy`` (memories) ``consolidation_failed_at`` rows → ``POST
                        …/consolidation/recover`` for the bank after the E8 change is live.

``--apply`` needs ``--api-url`` for the HTTP actions; the abandon marks are written directly
(``--expect-db`` guards the target database and is required with ``--apply`` / ``--undo``).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import urllib.request
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

import asyncpg

OPS = ("consolidation", "refresh_mental_model")

_CLASSES: list[tuple[str, re.Pattern]] = [
    ("key_expired", re.compile(r"\b401\b|\b403\b|invalid[_ ]api[_ ]key|authentication|unauthori[sz]ed|api key", re.I)),
    ("budget_paused", re.compile(r"daily_token_budget|DailyBudgetPaused|RateLimitReset|\b429\b|quota", re.I)),
    ("too_long", re.compile(r"OutputTooLong|finish_reason=length|token cap|too long|context length|maximum context", re.I)),
    ("timeout", re.compile(r"timed out|TimeoutError|timeout", re.I)),
    ("structured_output", re.compile(r"ValidationError|JSONDecodeError|delta operations did not reach|structured output|parse", re.I)),
    ("lease_expired", re.compile(r"lease expired|claim fenced|exceeded max recovery attempts", re.I)),
    ("deploy_error", re.compile(r"SyntaxError|ImportError|ModuleNotFoundError|NameError|AttributeError", re.I)),
    ("provider_request", re.compile(r"BadRequestError|\b400\b|does not support", re.I)),
    ("retrieval", re.compile(r"RetrievalUnavailable|Retrieval unavailable", re.I)),
]
TRANSIENT = {"key_expired", "budget_paused", "lease_expired", "retrieval", "other", "provider_request", "deploy_error"}
FIXED_BY_DEPLOY = {"too_long", "timeout", "structured_output"}


def classify(error: str | None) -> str:
    # Only the head of the message (exception type + text) — tracebacks mention every word.
    text = str(error or "").split("Traceback", 1)[0][:600]
    for name, rx in _CLASSES:
        if rx.search(text):
            return name
    return "other"


@dataclass
class Plan:
    operation_id: str
    bank_id: str
    operation_type: str
    target: str  # bank for consolidation, mental model id for a refresh
    created_at: str
    failure_class: str
    action: str
    reason: str


def plan_operation(row: dict, newer_exists: bool) -> Plan:
    """Pure: how one failed operation is cleared."""
    cls = classify(row.get("error_message"))
    target = row["bank_id"] if row["operation_type"] == "consolidation" else str(row.get("mental_model_id") or "")
    if newer_exists:
        action, reason = "abandon", "a newer run of the same work completed or is queued"
    elif cls in FIXED_BY_DEPLOY:
        action, reason = "retry_after_deploy", f"{cls}: fixed by the E4/E8 changes"
    else:
        action, reason = "retry_now", f"{cls}: transient"
    created = row["created_at"]
    return Plan(
        operation_id=str(row["operation_id"]),
        bank_id=row["bank_id"],
        operation_type=row["operation_type"],
        target=target,
        created_at=created.isoformat() if hasattr(created, "isoformat") else str(created),
        failure_class=cls,
        action=action,
        reason=reason,
    )


async def load_plans(conn) -> list[Plan]:
    rows = await conn.fetch(
        """
        SELECT f.operation_id, f.bank_id, f.operation_type, f.created_at, f.error_message,
               f.task_payload->>'mental_model_id' AS mental_model_id,
               EXISTS (
                   SELECT 1 FROM async_operations c
                   WHERE c.bank_id = f.bank_id AND c.operation_type = f.operation_type
                     AND c.status IN ('completed', 'pending', 'processing')
                     AND c.created_at > f.created_at
                     AND (f.operation_type <> 'refresh_mental_model'
                          OR c.task_payload->>'mental_model_id' = f.task_payload->>'mental_model_id')
               ) AS newer_exists
        FROM async_operations f
        WHERE f.status = 'failed' AND f.operation_type = ANY($1::text[])
        ORDER BY f.created_at
        """,
        list(OPS),
    )
    return [plan_operation(dict(r), bool(r["newer_exists"])) for r in rows]


async def load_failed_memories(conn) -> list[dict]:
    rows = await conn.fetch(
        """
        SELECT bank_id, fact_type, count(*) AS n, min(consolidation_failed_at) AS first, max(consolidation_failed_at) AS last
        FROM memory_units WHERE consolidation_failed_at IS NOT NULL
        GROUP BY 1, 2 ORDER BY 1, 2
        """
    )
    return [
        {
            "bank_id": r["bank_id"],
            "fact_type": r["fact_type"],
            "count": r["n"],
            "first": r["first"].isoformat(),
            "last": r["last"].isoformat(),
            "action": "recover_after_deploy",
        }
        for r in rows
    ]


def summarize(plans: list[Plan]) -> dict:
    table: dict[str, Counter] = defaultdict(Counter)
    for p in plans:
        table[f"{p.operation_type}/{p.failure_class}"][p.action] += 1
    return {k: dict(v) for k, v in sorted(table.items())}


def _post(url: str) -> int:
    req = urllib.request.Request(url, data=b"{}", method="POST", headers={"Content-Type": "application/json"})
    token = os.environ.get("EVOLVING_PROFILE_API_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - operator-given URL
        return resp.status


async def apply(conn, plans: list[Plan], memories: list[dict], args) -> dict:
    done = Counter()
    now = datetime.now(UTC).isoformat()
    for p in plans:
        if p.action == "abandon":
            await conn.execute(
                "UPDATE async_operations SET status = 'cancelled', "
                "result_metadata = COALESCE(result_metadata, '{}'::jsonb) || jsonb_build_object("
                "'ep_abandoned', $2::text, 'ep_abandoned_at', $3::text, 'ep_abandoned_previous_status', 'failed') "
                "WHERE operation_id = $1 AND status = 'failed'",
                __import__("uuid").UUID(p.operation_id),
                p.reason,
                now,
            )
            done["abandoned"] += 1
        elif p.action == "retry_now" or (p.action == "retry_after_deploy" and args.deployed):
            if not args.api_url:
                done["retry_skipped_no_api_url"] += 1
                continue
            _post(f"{args.api_url.rstrip('/')}/v1/default/banks/{p.bank_id}/operations/{p.operation_id}/retry")
            done["retried"] += 1
    if args.deployed and args.api_url:
        for bank in sorted({m["bank_id"] for m in memories}):
            _post(f"{args.api_url.rstrip('/')}/v1/default/banks/{bank}/consolidation/recover")
            done["banks_recovered"] += 1
    return dict(done)


async def undo(conn) -> int:
    res = await conn.fetch(
        "UPDATE async_operations SET status = 'failed', "
        "result_metadata = result_metadata - ARRAY['ep_abandoned','ep_abandoned_at','ep_abandoned_previous_status'] "
        "WHERE status = 'cancelled' AND result_metadata ? 'ep_abandoned' RETURNING operation_id"
    )
    return len(res)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dsn", default=os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL"))
    p.add_argument("--expect-db", default=None)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Write the abandon marks and call the retry endpoints.")
    mode.add_argument("--undo", action="store_true", help="Put rows marked abandoned back to failed.")
    p.add_argument("--api-url", default=None, help="API base URL for the retry / recover calls.")
    p.add_argument("--deployed", action="store_true", help="The E4/E8 changes are live: also run retry_after_deploy / recover.")
    p.add_argument("--details", action="store_true", help="List every operation, not only the summary.")
    return p.parse_args(argv)


async def run(args) -> dict:
    if not args.dsn:
        raise SystemExit("database URL missing (--dsn or EVOLVING_PROFILE_API_DATABASE_URL)")
    if (args.apply or args.undo) and not args.expect_db:
        raise SystemExit("--expect-db is required with --apply / --undo (name the database you mean to write)")
    conn = await asyncpg.connect(args.dsn)
    try:
        db = await conn.fetchval("select current_database()")
        if args.expect_db and db != args.expect_db:
            raise SystemExit(f"current_database() is {db!r}, expected {args.expect_db!r}")
        if args.undo:
            async with conn.transaction():
                return {"database": db, "undone": await undo(conn)}
        if not args.apply:
            await conn.execute("SET default_transaction_read_only = on")
        plans = await load_plans(conn)
        memories = await load_failed_memories(conn)
        report = {
            "database": db,
            "mode": "apply" if args.apply else "dry-run",
            "operations": len(plans),
            "by_type_class_action": summarize(plans),
            "consolidation_failed_memories": memories,
        }
        if args.details:
            report["plans"] = [asdict(p) for p in plans]
        if args.apply:
            async with conn.transaction():
                report["applied"] = await apply(conn, plans, memories, args)
        return report
    finally:
        await conn.close()


def main(argv=None) -> None:
    print(json.dumps(asyncio.run(run(parse_args(argv))), ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    sys.exit(main())
