"""Backlog adjudication of value-conflict candidates (EP 7.0 M2, E3 second half).

The online pass (:mod:`.supersession_pass`) only looks at recent facts. The backlog — the
bank-wide candidate list of :func:`.supersession_backfill.load_value_candidates` — is
adjudicated here, with exactly the same pieces as the online pass:

* the same prompt and the same call (:func:`.supersession_pass.adjudicate`),
* the same authority + recency gate and the same writes (:func:`.supersession_pass.record_decision`),
* the same budget: the caller passes the API's own model wrapper, marked as background work,
  and a ``budget_gate`` that reads the daily token guard before every call.

Discipline:

* a pair that already carries a verdict (superseded, conflict, coexist) is skipped — re-runs are
  idempotent and never pay twice;
* when the budget pauses (gate says so, or the wrapper raises ``ProviderRateLimitResetError``)
  the adjudicated pairs of the open batch are written, the checkpoint is saved with the pause
  reason and the run returns normally. Pairs that were not adjudicated get no mark at all;
* writes go in batches, one transaction and one batch id each, so
  :func:`.supersession_store.rollback_batch` undoes a batch (supersede, conflict, coexist and
  review marks alike);
* every verdict is appended to a JSONL verdicts log (model verdict, gated action, reasons),
  readable for spot checks and replayable with ``--apply decisions``.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..llm_interface import ProviderRateLimitResetError
from .supersession_backfill import ValuePair
from .supersession_pass import _ROW_COLS, PassStats, adjudicate, record_decision, row_to_memory
from .supersession_rules import CandidatePair, decide
from .supersession_store import already_adjudicated, new_batch_id

logger = logging.getLogger(__name__)

DECIDED_BY = "model:supersession_adjudication:backlog"
MAX_CONSECUTIVE_ERRORS = 3


def pair_key(old_id: str, new_id: str) -> str:
    return f"{old_id}>{new_id}"


@dataclass
class AdjudicationCheckpoint:
    done: list[str] = field(default_factory=list)  # pair keys with a written verdict or a skip
    batches: list[dict[str, Any]] = field(default_factory=list)
    calls: int = 0
    paused: dict[str, Any] | None = None

    @classmethod
    def load(cls, path: Path | None) -> "AdjudicationCheckpoint":
        if path is None or not path.exists():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(**{k: v for k, v in data.items() if k in ("done", "batches", "calls", "paused")})

    def save(self, path: Path | None) -> None:
        if path is None:
            return
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)


@dataclass
class AdjudicationReport:
    considered: int = 0
    skipped_done: int = 0
    skipped_decided: dict[str, int] = field(default_factory=dict)
    model_calls: int = 0
    superseded: int = 0
    conflicts: int = 0
    coexist: int = 0
    reviews_marked: int = 0
    errors: int = 0
    unparsed: int = 0
    batches: list[str] = field(default_factory=list)
    stopped: str = ""  # "" (all done) | "max_calls" | "budget" | "errors"
    pause_reason: str = ""


def load_verdict_keys(path: Path | None) -> set[str]:
    """Pair keys already present in a verdicts log (a previous run's output)."""
    keys: set[str] = set()
    if path is None or not path.exists():
        return keys
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("old") and row.get("new") and row.get("action"):
            keys.add(pair_key(str(row["old"]), str(row["new"])))
    return keys


async def _load_rows(conn, fq_table, bank_id: str, ids: list[str]) -> dict[str, Any]:
    rows = await conn.fetch(
        f"SELECT {_ROW_COLS}, mu.superseded_by_id FROM {fq_table('memory_units')} mu "
        f"WHERE mu.bank_id = $1 AND mu.id = ANY($2::uuid[])",
        bank_id,
        [uuid.UUID(i) for i in ids],
    )
    return {str(r["id"]): r for r in rows}


async def pending_pairs(
    conn, fq_table, *, bank_id: str, pairs: list[ValuePair], skip_keys: set[str]
) -> tuple[list[tuple[ValuePair, CandidatePair]], dict[str, int]]:
    """The pairs still needing a verdict, as full :class:`CandidatePair` (texts from the DB).

    Returns ``(pending, skipped_by_reason)``. Read-only.
    """
    skipped: dict[str, int] = {}
    ids = sorted({p.old_id for p in pairs} | {p.new_id for p in pairs})
    rows: dict[str, Any] = {}
    for start in range(0, len(ids), 500):
        rows.update(await _load_rows(conn, fq_table, bank_id, ids[start : start + 500]))
    out: list[tuple[ValuePair, CandidatePair]] = []
    for vp in pairs:
        key = pair_key(vp.old_id, vp.new_id)
        if key in skip_keys:
            skipped["done_before"] = skipped.get("done_before", 0) + 1
            continue
        old, new = rows.get(vp.old_id), rows.get(vp.new_id)
        if old is None or new is None:
            skipped["missing_row"] = skipped.get("missing_row", 0) + 1
            continue
        if old["superseded_by_id"] is not None or new["superseded_by_id"] is not None:
            skipped["already_superseded"] = skipped.get("already_superseded", 0) + 1
            continue
        mo, mn = row_to_memory(old), row_to_memory(new)
        prior = already_adjudicated(mo.metadata, mo.id, mn.metadata, mn.id)
        if prior:
            skipped[f"already_{prior}"] = skipped.get(f"already_{prior}", 0) + 1
            continue
        out.append(
            (
                vp,
                CandidatePair(
                    old=mo,
                    new=mn,
                    attribute=vp.attribute,
                    old_value=vp.old_value,
                    new_value=vp.new_value,
                    shared_subjects=[vp.subject],
                ),
            )
        )
    return out, skipped


def _version_tuple(value: Any) -> tuple[int, ...] | None:
    import re

    m = re.search(r"(\d+(?:\.\d+)+)", str(value or ""))
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def version_step_plausible(old_value: Any, new_value: Any) -> bool:
    """Backlog only: a newer version of the SAME thing goes up and stays in its major line.

    A lower number or a jump to another major line usually means the two rows talk about
    different components (a module's VERSION constant vs a product release), where hiding
    the "old" one would be wrong. Those are kept as conflicts for review.
    """
    a, b = _version_tuple(old_value), _version_tuple(new_value)
    if a is None or b is None:
        return False
    return a[0] == b[0] and b > a


#: The calendar a "same day" is judged in (B6): the user's day, not UTC's. 07:00 and 09:00
#: Beijing time are one day; in UTC they straddle midnight.
LOCAL_TZ = "Asia/Shanghai"


def _local_date(value: datetime):
    from zoneinfo import ZoneInfo

    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(ZoneInfo(LOCAL_TZ)).date()


def _same_day(pair: CandidatePair) -> bool:
    a, b = pair.old.known_at, pair.new.known_at
    if a is None or b is None:
        return True
    return _local_date(a) == _local_date(b)


def backlog_guard(pair: CandidatePair, attribute: str, old_value: Any, new_value: Any, verdict: str, reason: str) -> tuple[str, str]:
    """The backlog's extra protections, applied to a verdict BEFORE the common gate (B6).

    Backlog rows are legacy rows; hiding one wrongly hides the current value. So a model
    "supersede" becomes a "conflict" (both kept, annotated) when

    * both statements fall on the same local calendar day — legacy rows often carry day-level
      times, so their order within a day is not reliable;
    * the attribute is a version and the step is implausible for one subject (lower, or another
      major line);
    * the attribute is not a version at all — legacy rows often hold several amounts or counts at
      once (a total plus line items), so the extracted pair may not be the one the model saw.

    Used by :func:`adjudicate_backlog` and by ``--apply decisions``
    (:func:`.supersession_backfill.apply_decisions`), so an external verdict file cannot bypass
    them. Day-to-day (online) writes are not affected. Idempotent: replaying this tool's own
    verdicts log (already downgraded) changes nothing.
    """
    if str(verdict or "").strip().lower() != "supersede":
        return verdict, reason
    if _same_day(pair):
        return "conflict", f"same-day order uncertain; model said supersede: {reason}"
    if attribute == "version" and not version_step_plausible(old_value, new_value):
        return "conflict", f"version step implausible for one subject; model said supersede: {reason}"
    if attribute != "version":
        return (
            "conflict",
            f"non-version value on a legacy row is annotated, not hidden; model said supersede: {reason}",
        )
    return verdict, reason


async def adjudicate_backlog(
    pool: Any,
    fq_table,
    *,
    bank_id: str,
    pairs: list[ValuePair],
    llm_config: Any,
    max_calls: int,
    batch_size: int = 20,
    checkpoint: AdjudicationCheckpoint,
    checkpoint_path: Path | None = None,
    journal: Callable[[dict[str, Any]], None] = lambda _e: None,
    verdicts_out: Path | None = None,
    budget_gate: Callable[[], Awaitable[str | None]] | None = None,
) -> AdjudicationReport:
    """Adjudicate up to ``max_calls`` pending pairs and write the verdicts in batches."""
    rep = AdjudicationReport()
    skip = set(checkpoint.done) | load_verdict_keys(verdicts_out)
    async with pool.acquire() as conn:
        todo, skipped = await pending_pairs(conn, fq_table, bank_id=bank_id, pairs=pairs, skip_keys=skip)
    rep.skipped_done = skipped.pop("done_before", 0)
    rep.skipped_decided = skipped
    rep.considered = len(pairs)
    checkpoint.paused = None
    verdict_fh = verdicts_out.open("a", encoding="utf-8") if verdicts_out else None
    buffer: list[tuple[ValuePair, CandidatePair, str, str]] = []  # (vp, pair, verdict, reason)
    consecutive_errors = 0

    async def flush() -> None:
        if not buffer:
            return
        batch_id = new_batch_id("backfill-adjudicate")
        stats = PassStats(batch_id=batch_id)
        lines: list[dict[str, Any]] = []
        async with pool.acquire() as conn:
            async with conn.transaction():
                for vp, pair, verdict, reason in buffer:
                    verdict, reason = backlog_guard(pair, vp.attribute, vp.old_value, vp.new_value, verdict, reason)
                    gated = decide(pair, verdict, reason)
                    action = await record_decision(
                        conn,
                        fq_table,
                        bank_id=bank_id,
                        pair=pair,
                        verdict=verdict,
                        model_reason=reason,
                        decided_by=DECIDED_BY,
                        batch_id=batch_id,
                        stats=stats,
                        record_coexist=True,
                    )
                    lines.append(
                        {
                            "old": pair.old.id,
                            "new": pair.new.id,
                            "verdict": verdict,
                            "reason": reason,
                            "action": action,
                            "gate_reason": gated.reason,
                            "attribute": vp.attribute,
                            "subject": vp.subject,
                            "old_value": vp.old_value,
                            "new_value": vp.new_value,
                            "old_authority": pair.old.authority,
                            "new_authority": pair.new.authority,
                            "batch_id": batch_id,
                            "decided_by": DECIDED_BY,
                            "at": datetime.now(UTC).isoformat(),
                        }
                    )
        # the transaction committed: only now record the keys as done
        for line in lines:
            checkpoint.done.append(pair_key(line["old"], line["new"]))
            journal({"batch_id": batch_id, "op": f"adjudicate_{line['action']}", "old": line["old"], "new": line["new"]})
            if verdict_fh is not None:
                verdict_fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        if verdict_fh is not None:
            verdict_fh.flush()
        rep.superseded += stats.superseded
        rep.conflicts += stats.conflicts
        rep.coexist += stats.coexist
        rep.reviews_marked += stats.reviews_marked
        rep.batches.append(batch_id)
        checkpoint.batches.append(
            {
                "batch_id": batch_id,
                "pairs": len(lines),
                "superseded": stats.superseded,
                "conflicts": stats.conflicts,
                "coexist": stats.coexist,
                "reviews": stats.reviews_marked,
            }
        )
        checkpoint.save(checkpoint_path)
        journal({"batch_id": batch_id, "op": "batch_done", "pairs": len(lines)})
        buffer.clear()

    try:
        for vp, pair in todo:
            if rep.model_calls >= max_calls:
                rep.stopped = "max_calls"
                break
            if budget_gate is not None:
                why = await budget_gate()
                if why:
                    rep.stopped, rep.pause_reason = "budget", why
                    break
            rep.model_calls += 1
            checkpoint.calls += 1
            try:
                verdict = await adjudicate(llm_config, pair, raise_errors=True)
            except ProviderRateLimitResetError as exc:
                rep.model_calls -= 1  # a refused call is not a spent call
                checkpoint.calls -= 1
                retry_at = getattr(exc, "retry_at", None)
                rep.stopped = "budget"
                rep.pause_reason = f"{type(exc).__name__}: {exc}" + (f" (retry_at {retry_at.isoformat()})" if retry_at else "")
                break
            except Exception as exc:  # provider error on this pair: leave it unmarked for next time
                rep.errors += 1
                consecutive_errors += 1
                logger.warning("[ADJUDICATE] %s -> %s failed: %s", pair.old.id, pair.new.id, exc)
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    rep.stopped = "errors"
                    rep.pause_reason = f"{consecutive_errors} consecutive errors, last: {type(exc).__name__}: {exc}"
                    break
                continue
            consecutive_errors = 0
            if verdict is None:
                rep.unparsed += 1  # unreadable answer: no mark, asked again next run
                continue
            buffer.append((vp, pair, verdict.verdict, verdict.reason))
            if len(buffer) >= max(1, batch_size):
                await flush()
        await flush()
    finally:
        if rep.stopped in ("budget", "errors"):
            checkpoint.paused = {"at": datetime.now(UTC).isoformat(), "reason": rep.pause_reason, "kind": rep.stopped}
        checkpoint.save(checkpoint_path)
        if verdict_fh is not None:
            verdict_fh.close()
    logger.info(
        "[ADJUDICATE] bank=%s calls=%d superseded=%d conflicts=%d coexist=%d errors=%d stopped=%s",
        bank_id,
        rep.model_calls,
        rep.superseded,
        rep.conflicts,
        rep.coexist,
        rep.errors,
        rep.stopped or "done",
    )
    return rep
