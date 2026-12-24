"""What did a background run actually achieve?

"ok" only says that a job did not crash. Several jobs returned "ok" for weeks while producing nothing, so every run
is put into one of six outcomes, from two numbers the job already prints:

    result    it had input and produced something (or it is a check, and it looked at something)
    empty     there was no input: normal
    nothing   there was input and nothing came of it
    failed    it raised, or reported a failure of its own
    not_run   it was started and declined to work (budget pause, script missing)
    unclear   its output does not say; never to be read as normal

READS declares, per job, where those numbers are. The daemon adds each run to one row per job, day and outcome
(table job_runs); scripts/ep-health-watch.py judges the history. Nothing here may stop a job: count() never raises.
"""
from __future__ import annotations

import sys
from dataclasses import asdict, dataclass
from fnmatch import fnmatchcase
from typing import Any

FAILED = {"error", "worker_error", "acknowledgement_conflict", "status_unavailable", "retry_requested",
          "retry_quarantined", "retry_pending"}
NOT_RUN = {"skipped", "paused_budget", "budget_paused", "postponed", "already_running"}
IDLE = {"idle", "unchanged"}
KEEP_DAYS = 60  # two months hold eight runs of a weekly job

SCHEMA = """
    CREATE TABLE IF NOT EXISTS job_runs (
        name TEXT NOT NULL, day TEXT NOT NULL, outcome TEXT NOT NULL,
        runs INTEGER NOT NULL DEFAULT 0, seen INTEGER NOT NULL DEFAULT 0, made INTEGER NOT NULL DEFAULT 0,
        first_at REAL NOT NULL, last_at REAL NOT NULL,
        PRIMARY KEY (name, day, outcome)
    ) WITHOUT ROWID
"""
ADD = """
    INSERT INTO job_runs (name, day, outcome, runs, seen, made, first_at, last_at) VALUES (?,?,?,1,?,?,?,?)
    ON CONFLICT (name, day, outcome) DO UPDATE SET runs=runs+1, seen=seen+excluded.seen, made=made+excluded.made,
        last_at=max(last_at, excluded.last_at), first_at=min(first_at, excluded.first_at)
"""


@dataclass(frozen=True)
class Reads:
    """Fields are dotted paths into the run's summary (a list counts its items, `*` matches any key), or a function.
    Several fields are added up; fields that are absent are skipped."""
    seen: tuple = ()
    made: tuple = ()
    zero_ok: str = ""          # why "nothing found" is a good answer
    unclear: str = ""          # why the output cannot tell
    absent_is_empty: bool = False  # the job prints its numbers only when it had something to do
    idle: tuple[str, ...] = ()     # further statuses of this job that mean "nothing to do"
    due_days: float = 0        # decides for itself when to work, at least this often

    def facts(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if k in ("zero_ok", "unclear", "due_days") and v}


def _values(node: Any, parts: list[str]):
    if not parts:
        if isinstance(node, (list, tuple)):
            yield len(node)
        elif isinstance(node, (int, float)):
            yield int(node)
    elif isinstance(node, dict):
        for key, value in node.items():
            if fnmatchcase(str(key), parts[0]):
                yield from _values(value, parts[1:])


def _total(summary: dict[str, Any], fields: tuple) -> int | None:
    found = []
    for field in fields:
        if callable(field):
            value = field(summary)
            found += [] if value is None else [value]
        else:
            found += _values(summary, field.split("."))
    return sum(found) if found else None


def count(reads: Reads | None, status: str, summary: dict[str, Any]) -> tuple[str, int | None, int | None]:
    """(outcome, seen, made) of one run."""
    try:
        if status in FAILED:
            return "failed", None, None
        if status in NOT_RUN:
            return "not_run", None, None
        if status in IDLE or (reads and status in reads.idle):
            return "empty", 0, 0
        if reads is None or reads.unclear:
            return "unclear", None, None
        seen, made = _total(summary, reads.seen), _total(summary, reads.made)
        if seen is None and made is None and reads.absent_is_empty:
            return "empty", 0, 0
        if made:
            return "result", seen, made
        if status == "partial":  # it reported errors and has nothing to show
            return "failed", seen, made
        if reads.zero_ok and seen:
            return "result", seen, made or 0
        if seen == 0:
            return "empty", 0, 0
        if seen is None or made is None:
            return "unclear", seen, made
        return "nothing", seen, made
    except Exception as error:  # a summary of an unexpected shape says nothing, and must not fail the job
        print(f"job_evidence: {type(error).__name__}: {str(error)[:120]}", file=sys.stderr)
        return "unclear", None, None


def _items(field: str, *, only: str = "*", skip: tuple[str, ...] = ()):
    """Sum of a {kind: number} dictionary over the kinds that match `only` and not `skip`; kinds may carry a "host:" prefix."""
    def total(summary):
        counts = (summary.get("output") or {}).get(field)
        if not isinstance(counts, dict):
            return None
        plain = [(kind.rsplit(":", 1)[-1], n) for kind, n in counts.items()]
        return sum(n for kind, n in plain if fnmatchcase(kind, only) and not any(fnmatchcase(kind, s) for s in skip))
    return total


def _jobs(*, only: tuple[str, ...] = (), skip: tuple[str, ...] = ()):
    def total(summary):
        jobs = (summary.get("output") or {}).get("jobs")
        if not isinstance(jobs, list):
            return None
        states = [str(j.get("status")) for j in jobs if isinstance(j, dict)]
        return sum((s in only) if only else (s not in skip) for s in states)
    return total


_rollout = Reads(seen=(_items("counts", skip=("unchanged", "skipped*", "settling")),), made=(_items("counts", only="written"),))

READS: dict[str, Reads] = {
    "retention-worker": Reads(("output.item_count",), ("output.item_count",),
                              idle=("processing", "recovered_acknowledgement", "outage_quarantine_requeued")),
    "context-worker": Reads((_jobs(skip=("idle", "waiting_source", "source_not_applicable", "protected", "superseded")),),
                            (_jobs(only=("complete",)),)),
    "antigravity-rollout": _rollout,
    "ledger-rollout": _rollout,
    "error-fix-backfill": Reads((), ("output.total_real_fixes",)),
    "guidance-worker": Reads(("output.candidate_count", "output.decisions"), ("output.published",), absent_is_empty=True),
    "topic-catalog": Reads(("output.rebuilt",), ("output.rebuilt",)),
    "topic-semantics": Reads(("output.coverage.total_memory_count",), ("output.coverage.indexed_memory_count",)),
    "context-links": Reads(("output.scanned_records",), ("output.linked_records",)),
    "events-sync": Reads(("files",), ("events",)),
    "transcript-fidelity": Reads(("output.sessions",), ("output.rewritten", "output.created"), zero_ok="nothing to repair"),
    "host-capture-check": Reads(("output.hosts",), (), zero_ok="a check without findings"),
    "outcome-signals": Reads(("output.extract.files_processed",), ("output.extract.signals",)),
    "preference-promote": Reads(("output.summary.situational_candidates",), ("output.summary.promotable",)),
    "injection-probe": Reads(unclear="prints nothing; the injection_probe check reads its state file"),
    "health-watch-alive": Reads(unclear="a check of one thing; it raises an alarm of its own"),
    "random-audit": Reads(("output.eligible",), ("output.appended",)),
    "utility-nightly": Reads(("output.tokens.total",), ("output.pairs_ingested",), due_days=2),
    "mechanism-review": Reads(("output.measure.planned",), ("output.measure.compared",), due_days=3),
    "sample-gates": Reads(("output.summary.total",), ("output.newly_reached",), zero_ok="no gate reached that day"),
    "judge-checkup": Reads(unclear="reports a verdict, not a count", due_days=8),
    "process-journal-compact": Reads(("output.journal_bytes",), ("output.records",)),
    "scenario-hub-audit": Reads(("output.queries",), ("output.flagged",), zero_ok="no overused session"),
    "process-memory-audit": Reads(("output.total",), (), zero_ok="a report"),
    "injection-delivery": Reads(("output.expected",), ("output.states.完整",)),
    "restore-drill": Reads(unclear="the backup check reads its receipt", due_days=35),
    "ledger-bank-bridge": Reads(("output.sessions_processed", "output.failed"), ("output.submitted",)),
    "incremental-sync": Reads(("output.exported_events",), ("output.exported_events",)),
    "entity-graph": Reads(("output.candidate_edges",), ("output.inserted_edges",)),
    "entity-state": Reads(("output.total_projected",), ("output.inserted", "output.updated", "output.superseded")),
    "artifact-index": Reads(("output.work_ledger_scanned", "output.chunks_scanned"), ("output.artifacts_upserted",)),
    "ontology-hygiene": Reads(("output.guidance.scope_counts.*",), (), zero_ok="nothing to clean"),
    "sqlite-hygiene": Reads(("output.capture_sqlite.delivered_before",), (), zero_ok="nothing to clean"),
    "pg-analyze": Reads((), ("output.apply_result.analyzed",)),
    "events-retention": Reads(("output.sessions",), ("output.rows",)),
    "memory-tiering": Reads((), ("output.low_value_to_warm", "output.duplicates_merged")),
}


def backfill(state_db: str, logs: list[str]) -> int:
    """Fill job_runs from daemon logs, so that the history does not start on the day this was installed. Days that
    already have a row for a job are left alone. Lines from before 2026-12-22 carry no time and are skipped."""
    import gzip
    import json
    import sqlite3
    from datetime import datetime

    totals: dict[tuple, list] = {}
    for log in logs:
        with (gzip.open if log.endswith(".gz") else open)(log, "rt", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                    at = datetime.fromisoformat(row["at"])
                    name, status = row["job"], row["status"]
                except (ValueError, KeyError, TypeError):
                    continue
                outcome, seen, made = count(READS.get(name), status, row.get("summary") or {})
                cell = totals.setdefault((name, at.date().isoformat(), outcome), [0, 0, 0, at.timestamp(), at.timestamp()])
                cell[0] += 1
                cell[1] += seen or 0
                cell[2] += made or 0
                cell[3], cell[4] = min(cell[3], at.timestamp()), max(cell[4], at.timestamp())
    conn = sqlite3.connect(state_db, timeout=10)
    try:
        with conn:
            conn.execute(SCHEMA)
            present = set(conn.execute("SELECT DISTINCT name, day FROM job_runs"))
            rows = [(*key, *cell) for key, cell in totals.items() if key[:2] not in present]
            conn.executemany("INSERT INTO job_runs VALUES (?,?,?,?,?,?,?,?)", rows)
    finally:
        conn.close()
    return len(rows)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit("usage: python -m v6.job_evidence STATE_DB DAEMON_LOG...")
    print(backfill(sys.argv[1], sys.argv[2:]))
