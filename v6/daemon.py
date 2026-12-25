"""EP v6 Unified Event-Driven Scheduler Daemon replacing fragmented polling LaunchAgents."""
from __future__ import annotations

import ast
import json
import queue
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from v6 import job_evidence


MAIN_LANE = "main"
CLOCK_SLACK = 120.0  # a last run further in the future than this means the clock was set back
WEEK = 7 * 86400.0


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class ScheduledJob:
    name: str
    interval_seconds: float
    handler: Callable[[], dict[str, Any]]
    max_backoff_seconds: float = 1800.0
    # "main" runs inline on the scheduler loop. Any other lane name gets its own worker
    # thread that runs that lane's due jobs one after another, so a long job only delays
    # jobs that share its lane, never the short periodic ones on "main".
    lane: str = MAIN_LANE
    reads: job_evidence.Reads | None = None  # where the run's summary says how much came in and went out


class SchedulerDaemon:
    """Single resident scheduler with SQLite state, non-overlapping locks, exponential backoff, and quiet idle logs."""

    def __init__(self, state_db: Path, *, clock: Callable[[], float] = time.time):
        self.state_db = Path(state_db)
        self.state_db.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._jobs: dict[str, ScheduledJob] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._stop_event = threading.Event()
        self._lane_threads: dict[str, threading.Thread] = {}
        self._lane_results: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self._unsaved_due: dict[str, float] = {}  # next due times the state file could not take (disk full)
        self._init_db()
        # Held open, never used: closing the last connection to a WAL database checkpoints it and deletes
        # the -wal/-shm files, so ~35 due-time checks per 5 s tick wrote about 14 MB a minute while idle.
        self._keep_open = sqlite3.connect(str(self.state_db), check_same_thread=False)
        self._keep_open.execute("SELECT count(*) FROM job_state").fetchone()

    @contextmanager
    def _connect(self):
        """Open, commit and always close. sqlite3's own context manager only commits; the
        connection then waits for the cycle collector, and a resident daemon that opens
        several per tick ran out of its 256 file descriptors within hours."""
        self.state_db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.state_db), timeout=10.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS job_state (
                    name TEXT PRIMARY KEY,
                    last_run_at REAL NOT NULL DEFAULT 0,
                    next_due_at REAL NOT NULL DEFAULT 0,
                    last_status TEXT NOT NULL DEFAULT 'never',
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    last_summary_json TEXT NOT NULL DEFAULT '{}',
                    consecutive_partials INTEGER NOT NULL DEFAULT 0,
                    interval_seconds REAL NOT NULL DEFAULT 0,
                    registered_at REAL NOT NULL DEFAULT 0,
                    evidence_json TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(job_evidence.SCHEMA)
            # State files from before 12-21 and 12-24 lack the last columns. Older code ignores them.
            present = {row[1] for row in conn.execute("PRAGMA table_info(job_state)")}
            for column, kind in (("consecutive_partials", "INTEGER NOT NULL DEFAULT 0"), ("interval_seconds", "REAL NOT NULL DEFAULT 0"),
                                 ("registered_at", "REAL NOT NULL DEFAULT 0"), ("evidence_json", "TEXT NOT NULL DEFAULT ''")):
                if column not in present:
                    conn.execute(f"ALTER TABLE job_state ADD COLUMN {column} {kind}")
            conn.commit()

    def register(self, job: ScheduledJob) -> None:
        self._jobs[job.name] = job
        self._locks.setdefault(job.name, threading.Lock())
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO job_state (name, next_due_at) VALUES (?, 0)",
                (job.name,),
            )
            # interval 0: retired until now, so it counts as registered anew.
            conn.execute("UPDATE job_state SET registered_at=? WHERE name=? AND (registered_at=0 OR interval_seconds=0)",
                         (self._clock(), job.name))
            facts = json.dumps(job.reads.facts(), ensure_ascii=False) if job.reads else ""
            conn.execute("UPDATE job_state SET interval_seconds=?, evidence_json=? WHERE name=?", (job.interval_seconds, facts, job.name))
            conn.commit()

    def retire_unregistered(self) -> None:
        """Mark rows of jobs this daemon no longer runs (interval 0), so that the health watch
        does not report them as overdue. Call once every job is registered."""
        marks = ",".join("?" * len(self._jobs))
        with self._connect() as conn:
            conn.execute(f"UPDATE job_state SET interval_seconds=0 WHERE name NOT IN ({marks})", tuple(self._jobs))
            conn.commit()

    def _record(self, name: str, next_due: float, sql: str, params: tuple, evidence: tuple) -> None:
        """Store a job's result. A state file that cannot be written must not make the job start again on
        every tick (some of them call a model), so the due time is then kept in memory."""
        try:
            with self._connect() as conn:
                conn.execute(sql, params)
                outcome, seen, made = evidence
                now = self._clock()
                day = datetime.fromtimestamp(now, timezone.utc)
                conn.execute(job_evidence.ADD, (name, day.date().isoformat(), outcome, seen or 0, made or 0, now, now))
                conn.execute("DELETE FROM job_runs WHERE name=? AND day<?",
                             (name, (day - timedelta(days=job_evidence.KEEP_DAYS)).date().isoformat()))
                conn.commit()
            self._unsaved_due.pop(name, None)
        except sqlite3.Error as error:
            self._unsaved_due[name] = next_due
            print(json.dumps({"at": _utc_now(), "job": name, "status": "state_not_saved", "error": str(error)[:200]}), flush=True)

    def run_job(self, name: str, *, force: bool = False) -> dict[str, Any]:
        job = self._jobs[name]
        lock = self._locks[name]
        if not lock.acquire(blocking=False):
            return {"job": name, "status": "already_running"}
        try:
            now = self._clock()
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT next_due_at, consecutive_failures, last_run_at FROM job_state WHERE name=?",
                    (name,),
                ).fetchone()
                next_due, failures = (row[0], row[1]) if row else (0.0, 0)
                if row and row[2] > now + CLOCK_SLACK:  # the clock was set back: that due time means nothing now
                    next_due = 0.0
                next_due = max(next_due, self._unsaved_due.get(name, 0.0))
            if not force and now < next_due:
                return {"job": name, "status": "not_due", "next_due_at": next_due}
            started = time.monotonic()
            try:
                summary = job.handler() or {}
                status = str(summary.get("status") or "ok")
                # A partial run is not a failure (no backoff), but one that never gets better has to
                # show up somewhere: count it on its own. A budget pause says nothing either way.
                # A worker that caught its own exception exits 0 with status worker_error: same treatment.
                partials = {"partial": "consecutive_partials+1", "worker_error": "consecutive_partials+1",
                            "acknowledgement_conflict": "consecutive_partials+1",
                            "paused_budget": "consecutive_partials"}.get(status, "0")
                evidence = job_evidence.count(job.reads, status, summary)
                self._record(
                    name, now + job.interval_seconds,
                    f"""
                    UPDATE job_state
                    SET last_run_at=?, next_due_at=?, last_status=?, consecutive_failures=0,
                        consecutive_partials={partials}, last_summary_json=?
                    WHERE name=?
                    """,
                    (now, now + job.interval_seconds, status, json.dumps(summary, ensure_ascii=False), name),
                    evidence,
                )
                return {"at": _utc_now(), "job": name, "status": status, "lane": job.lane,
                        "elapsed_seconds": round(time.monotonic() - started, 1),
                        "evidence": dict(zip(("outcome", "seen", "made"), evidence)), "summary": summary}
            except Exception as exc:
                failures += 1
                backoff = min(job.max_backoff_seconds, job.interval_seconds * (2 ** min(failures, 6)))
                err = {"error": type(exc).__name__, "detail": str(exc)[:200]}
                self._record(
                    name, now + backoff,
                    """
                    UPDATE job_state
                    SET last_run_at=?, next_due_at=?, last_status='error', consecutive_failures=?, last_summary_json=?
                    WHERE name=?
                    """,
                    (now, now + backoff, failures, json.dumps(err, ensure_ascii=False), name),
                    ("failed", None, None),
                )
                return {"at": _utc_now(), "job": name, "status": "error", "lane": job.lane, "backoff_seconds": backoff,
                        "elapsed_seconds": round(time.monotonic() - started, 1), **err}
        finally:
            lock.release()

    def _is_due(self, name: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT next_due_at FROM job_state WHERE name=?", (name,)).fetchone()
        return self._clock() >= (row[0] if row else 0.0)

    def _run_lane(self, lane: str) -> None:
        # Keep going while a sibling became due during another job's run, but run each job
        # at most once per thread: a job whose interval is shorter than its own run time
        # would otherwise keep the thread alive forever. The next tick starts a new one.
        done: set[str] = set()
        while not self._stop_event.is_set():
            ran = False
            for name in sorted(n for n, j in self._jobs.items() if j.lane == lane and n not in done):
                if self._stop_event.is_set():
                    return
                res = self.run_job(name, force=False)
                if res.get("status") not in ("not_due", "already_running"):
                    ran = True
                    done.add(name)
                    self._lane_results.put(res)
            if not ran:
                return

    def lane_status(self) -> dict[str, bool]:
        return {lane: thread.is_alive() for lane, thread in self._lane_threads.items()}

    def _due_names(self) -> set[str]:
        """Names due now, read once per tick instead of one connection per job."""
        with self._connect() as conn:
            now = self._clock()
            rows = conn.execute("SELECT name FROM job_state WHERE next_due_at<=? OR last_run_at>?",
                                (now, now + CLOCK_SLACK)).fetchall()
        return {row[0] for row in rows}

    def tick(self) -> list[dict[str, Any]]:
        due = self._due_names()
        lanes = sorted({job.lane for job in self._jobs.values()} - {MAIN_LANE})
        for lane in lanes:
            thread = self._lane_threads.get(lane)
            if thread is not None and thread.is_alive():
                continue
            if any(j.lane == lane and n in due for n, j in self._jobs.items()):
                thread = threading.Thread(target=self._run_lane, args=(lane,), name=f"lane-{lane}", daemon=True)
                self._lane_threads[lane] = thread
                thread.start()
        results = []
        for name in sorted(n for n, j in self._jobs.items() if j.lane == MAIN_LANE and n in due):
            res = self.run_job(name, force=False)
            if res.get("status") != "not_due":
                results.append(res)
        while True:
            try:
                results.append(self._lane_results.get_nowait())
            except queue.Empty:
                break
        return results

    def join_lanes(self, timeout: float | None = None) -> None:
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in list(self._lane_threads.values()):
            thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))

    def status_snapshot(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT name, last_run_at, next_due_at, last_status, consecutive_failures, last_summary_json, consecutive_partials FROM job_state ORDER BY name"
            ).fetchall()
        return {
            "jobs": [
                {
                    "name": r[0],
                    "last_run_at": r[1],
                    "next_due_at": r[2],
                    "last_status": r[3],
                    "consecutive_failures": r[4],
                    "consecutive_partials": r[6],
                    "last_summary": json.loads(r[5]),
                    "lane": self._jobs[r[0]].lane if r[0] in self._jobs else None,
                    "running": self._locks[r[0]].locked() if r[0] in self._locks else False,
                }
                for r in rows
            ]
        }

    def stop(self) -> None:
        self._stop_event.set()


def create_daemon_control_server(daemon: SchedulerDaemon, host: str = "127.0.0.1", port: int = 12096) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path in ("/health", "/jobs"):
                self._send(200, {"status": "healthy", **daemon.status_snapshot()})
            else:
                self._send(404, {"error": "not_found"})

        def do_POST(self) -> None:
            if self.path.startswith("/trigger/"):
                name = self.path.split("/trigger/", 1)[1].strip("/")
                if name not in daemon._jobs:
                    self._send(404, {"error": "unknown_job"})
                    return
                self._send(200, daemon.run_job(name, force=True))
            else:
                self._send(404, {"error": "not_found"})

        def log_message(self, format: str, *args: Any) -> None:
            return

    return ThreadingHTTPServer((host, port), Handler)


_EX_TEMPFAIL = 75  # guidance/llm_budget_guard.py: "paused, try again later"

# EP's own switch file (<state root>/config/switches.env, host-adapter/lib/ep_switch_file.py).
# Set by main() only; None (tests, library use) leaves child environments untouched.
_SWITCHES: tuple[Any, str] | None = None


def enable_switch_file(root: Path) -> dict[str, Any]:
    """Load host-adapter/lib/ep_switch_file.py by path and remember where the switch file is.
    The daemon's own environment is not changed: every child gets the file re-read at spawn
    time (so `ep switch set` reaches the next job run without a daemon restart), with the
    daemon's inherited environment and each job's explicit env taking precedence."""
    global _SWITCHES
    import importlib.util

    try:
        module_path = _code_dir(root, "host-adapter", root / "runtime" / "host-adapter") / "lib" / "ep_switch_file.py"
        spec = importlib.util.spec_from_file_location("ep_switch_file_daemon", module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        path = module.switch_file_path(root=root)
        _SWITCHES = (module, path) if path else None
        return {"status": "enabled" if path else "disabled", "path": path}
    except Exception as error:
        _SWITCHES = None
        return {"status": "unavailable", "error": type(error).__name__}


def _child_env(env: dict[str, str] | None) -> dict[str, str] | None:
    import os

    if _SWITCHES is None:
        return {**os.environ, **env} if env else None
    module, path = _SWITCHES
    try:
        base = module.overlay(dict(os.environ), path)
    except Exception:
        base = dict(os.environ)
    return {**base, **env} if env else base


def _run_cmd(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, timeout: int = 1800,
             whole_json: bool = False) -> dict[str, Any]:
    import subprocess

    full_env = _child_env(env)
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=full_env, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        text = (proc.stderr or proc.stdout or "").strip()
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        final = lines[-1][:200] if lines else ""
        # The shared budget guard pauses background model work at the daily line; scripts say
        # so with EX_TEMPFAIL (75) or by letting BudgetPaused escape. That is a scheduled pause,
        # not a failure: report it as such so it neither counts towards the failure backoff nor
        # shows up as an error (topic-semantics logged ~145 such "errors" in a week).
        if proc.returncode == _EX_TEMPFAIL or "BudgetPaused" in final:
            return {"status": "paused_budget", "tail": final}
        # Lead with the last line (the exception itself); the caller keeps only 200 characters,
        # which used to be the middle of a traceback.
        raise RuntimeError(f"exit_{proc.returncode}:{final} | {text[-300:]}")
    out = (proc.stdout or "").strip()
    last_line = out.splitlines()[-1] if out else ""
    try:
        parsed = json.loads(out if whole_json else last_line)  # whole_json: a report printed over many lines
        if isinstance(parsed, dict):
            return {"status": str(parsed.get("status") or "ok"), "output": parsed}
    except Exception:
        pass
    if last_line.startswith("{'"):  # a script that prints the dict itself
        try:
            return {"status": "ok", "output": ast.literal_eval(last_line)}
        except (ValueError, SyntaxError):
            pass
    return {"status": "ok", "tail": last_line[:200]}


def _resolve_python(root: Path) -> str:
    import sys

    candidates = [
        root / "runtime" / "python-3.11" / "bin" / "python",
        root / "runtime" / "python-3.11" / "python.exe",
        root / ".venv-test" / "bin" / "python",
        root / ".venv-test" / "Scripts" / "python.exe",
    ]
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return sys.executable


CODE_ROOT = Path(__file__).resolve().parents[1]


def _code_dir(root: Path, name: str, legacy: Path) -> Path:
    """Where a code tree lives: the legacy copy under the data root when it exists
    (installs that copied code into ~/.evolving-profile), else the installed code root
    (EP_CODE_ROOT, or the checkout this module runs from). The bootstrap layout keeps
    code out of the data root, so a fresh install has only the code-root tree."""
    import os

    if (legacy / ".").is_dir():
        return legacy
    code_root = Path(os.environ.get("EP_CODE_ROOT") or CODE_ROOT).expanduser()
    return code_root / name


def _run_mechanism_review(py: str, host_adapter: Path, root: Path) -> dict[str, Any]:
    script = host_adapter / "mechanism-review.py"
    if not script.exists():  # host-adapter may come from another copy than this file, and lag behind
        return {"status": "skipped", "reason": "script_not_installed"}
    return _run_cmd([py, str(script), "--state-root", str(root), "tick"], cwd=host_adapter,
                    env={"EVOLVING_PROFILE_STATE_ROOT": str(root)}, timeout=3600)


EVENTS_WINDOW_DAYS = 3
EVENTS_MAX_WINDOW_DAYS = 45


def _events_since(marks: dict[str, Any], step: str, now: datetime) -> datetime:
    """Start of the window one sync step reads: three days, or further back to where that step last
    got through. A fixed window forgets every session that changed during a longer outage (database
    down, machine off, adapter failing) and has not changed since, while the job reports ok."""
    since = now - timedelta(days=EVENTS_WINDOW_DAYS)
    try:
        since = min(since, datetime.fromisoformat(marks[step]) - timedelta(days=1))
    except (KeyError, TypeError, ValueError):
        pass
    return max(since, now - timedelta(days=EVENTS_MAX_WINDOW_DAYS))


def _has_model(root: Path) -> bool:
    from .services import has_model
    return has_model(root)


def _run_events_sync_py(py: str, root: Path) -> dict[str, Any]:
    """Cross-platform pure-Python events sync (no zsh / BSD date dependency)."""
    import os

    ev_dir = _code_dir(root, "events", root / "events")
    if not (ev_dir / "replay.py").exists():
        return {"status": "skipped", "reason": "events_dir_missing"}
    now = datetime.now(timezone.utc)
    batch = "auto-" + now.strftime("%Y%m%d-%H%M%S")
    marks_path = root / "state" / "events-sync-marks.json"
    try:
        marks = json.loads(marks_path.read_text(encoding="utf-8"))
        marks = marks if isinstance(marks, dict) else {}
    except (OSError, ValueError):
        marks = {}
    earliest = now
    errors: list[str] = []
    read = {"files": 0, "events": 0}  # what the adapters saw and stored

    def step(name: str, cmd: list[str], start: datetime, timeout: int, env: dict[str, str] | None = None) -> None:
        # A catch-up window holds more files, so it gets proportionally more time (at most an hour).
        room = max(timeout, min(3600, int(timeout * (now - start).days / EVENTS_WINDOW_DAYS)))
        try:
            res = _run_cmd(cmd, timeout=room, env=env)
            through = not isinstance(res, dict) or res.get("status") != "paused_budget"
            output = res.get("output") if isinstance(res, dict) else None
            if "--adapter" in cmd and isinstance(output, dict):
                read["files"] += int(output.get("files") or 0)
                read["events"] += int(output.get("inserted") or 0)
        except Exception as exc:
            errors.append(f"{name}:{exc}")
            through = str(exc).startswith("exit_3:")  # finished; some single file or line was bad
        if through:
            marks[name] = now.isoformat()

    for adapter in ("codex", "claude_native", "trae", "antigravity", "workbuddy", "doubao"):
        start = _events_since(marks, adapter, now)
        earliest = min(earliest, start)
        step(adapter, [py, str(ev_dir / "replay.py"), "--adapter", adapter, "--since", start.strftime("%Y-%m-%d"),
                       "--batch-id", f"{batch}-{adapter}"], start, 300)
    # Session summaries call the model per changed session; a busy day of long
    # Antigravity sessions exceeded 600 s four times on 11-22/23, so it gets more room.
    # The hourly session summaries must use the same format as the nightly scheduler
    # (summarize-pending runs with EP_EPISODE_SIX_COLUMN=1). Without it this job rewrote
    # active sessions in the legacy format, and the post-compaction handoff card read from
    # those summaries came out degraded with no goal and no "do not" items.
    summarize_env = {"EP_EPISODE_SIX_COLUMN": os.environ.get("EP_EPISODE_SIX_COLUMN") or "1"}
    for script, extra, limit, env in (
        # Needs both sides in the ledger: the app's message and the agent's typing action (events/agent_typed.py).
        ("agent_typed.py", ["--apply", "--since"], 300, None),
        ("ledger.py", ["--since"], 600, None),
        ("entity_state.py", [], 600, None),
        ("summarize.py", ["--level", "session", "--since"], 2400, summarize_env),
    ):
        sp = ev_dir / script
        # ratchet: set by v6/services.py for its own children, not a switch
        if script == "summarize.py" and os.environ.get("EP_SUPERVISED") == "1" and not _has_model(root):
            continue  # an installation without a chat model yet: nothing to summarize with, and no failure
        if sp.exists():
            # Sessions a catching-up adapter just brought in are older than this step's own window.
            start = min(earliest, _events_since(marks, script, now))
            step(script, [py, str(sp), *extra, *([start.strftime("%Y-%m-%d")] if extra else [])], start, limit, env)
    try:
        marks_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = marks_path.with_name(f"{marks_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(marks, indent=1), encoding="utf-8")
        os.replace(tmp, marks_path)
    except OSError as exc:
        errors.append(f"marks:{exc}")
    if errors:
        return {"status": "partial", "errors": errors[:5], **read}
    return {"status": "ok", "since": earliest.strftime("%Y-%m-%d"), **read}


def build_production_jobs(data_root: str | Path, *, bank_id: str | None = None) -> list[ScheduledJob]:
    """Build unified cross-platform EP v6 background jobs (zero shell-script dependency)."""
    import os

    root = Path(data_root).expanduser()
    py = _resolve_python(root)
    host_adapter = _code_dir(root, "host-adapter", root / "runtime" / "host-adapter")
    guidance_dir = _code_dir(root, "guidance", root / "runtime" / "guidance")
    resolved_bank = bank_id or os.environ.get("EVOLVING_PROFILE_BANK_ID") or ""
    path_sep = os.pathsep

    context_cmd = [
        py,
        str(host_adapter / "context-incremental-worker.py"),
        "--state-root", str(root),
        "--session-root", str(Path.home() / ".codex" / "sessions"),
        "--session-root", str(root / "claude-code" / "rollouts"),
        "--session-root", str(root / "antigravity" / "rollouts"),
        "--session-root", str(root / "host-rollouts" / "workbuddy"),
        "--session-root", str(root / "host-rollouts" / "trae"),
        "--session-root", str(root / "host-rollouts" / "doubao"),
        "--process", "--max-jobs", "4", "--scan-limit", "256", "--parallel", "3",
        "--new-after", "2026-10-08T00:00:00Z",
    ]
    if resolved_bank:
        context_cmd.extend(["--bank-id", resolved_bank])

    guidance_env = {
        "EVOLVING_PROFILE_STATE_ROOT": str(root),
        "EVOLVING_PROFILE_SOURCE_API_URL": os.environ.get("EVOLVING_PROFILE_SOURCE_API_URL", "http://127.0.0.1:12088"),
        "PYTHONPATH": str(guidance_dir),
    }
    pg_user = os.environ.get("PGUSER", "evolving_profile_admin")
    pg_port = os.environ.get("PGPORT", "15432")
    pg_db = os.environ.get("PGDATABASE", "evolving_profile")
    default_pg_url = (
        f"postgresql://{pg_user}@127.0.0.1:{pg_port}/{pg_db}"
        if os.name == "nt"
        else f"postgresql:///{pg_db}?port={pg_port}&user={pg_user}"
    )
    pg_url = (
        os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL")
        or os.environ.get("EP_PG_URL")
        or os.environ.get("DATABASE_URL")
        or default_pg_url
    )
    catalog_env = {
        "PYTHONPATH": f"{host_adapter}{path_sep}{guidance_dir}",
        "EVOLVING_PROFILE_API_DATABASE_URL": pg_url,
    }
    topic_catalog_cmd = [
        py,
        str(guidance_dir / "topic_catalog_worker.py"),
        "--output", str(root / "catalog" / "topics.sqlite3"),
        "--markdown", str(root / "catalog" / "topics"),
        "--limit", "500",
    ]
    topic_semantics_cmd = [
        py,
        str(guidance_dir / "bank_hierarchy.py"),
        "--catalog", str(root / "catalog" / "topics.sqlite3"),
        "--output", str(root / "catalog" / "corpus-navigation.json"),
    ]
    if resolved_bank:
        topic_semantics_cmd.extend(["--bank-id", resolved_bank])

    process_store = os.environ.get("EVOLVING_PROFILE_PROCESS_MEMORY_PATH") or str(root / "process-memory" / "records.json")
    storage_env = {**os.environ, "EVOLVING_PROFILE_STATE_ROOT": str(root)}
    # Lanes: only the 30 s retention dispatcher stays on the main loop. Long or bursty
    # jobs each sit in a lane of their own kind, so topic-semantics (~5 min), a context
    # batch (up to 840 s) or the hourly events sync (up to 40 min) cannot starve it, the
    # catalog freshness check, or the Bank write bridge.
    MAINTENANCE = "maintenance"
    tiering_env = {**storage_env, "EVOLVING_PROFILE_BANK_ID": resolved_bank}
    jobs = [
        ScheduledJob("retention-worker", 30.0, lambda: _run_cmd([py, str(host_adapter / "retention_worker.py"), "--once"], timeout=120)),
        # Stay below the 900 s job lease: a kill after that strands a running job as failed.
        ScheduledJob("context-worker", 60.0, lambda: _run_cmd(context_cmd, timeout=840), lane="context"),
        # Antigravity keeps a plain transcript per conversation; this writes settled ones as rollouts the
        # context worker reads (host-adapter/lib/antigravity_rollout.py). Same lane: never mid-scan.
        ScheduledJob("antigravity-rollout", 300.0, lambda: _run_cmd(
            [py, str(host_adapter / "antigravity-rollout-sync.py")], timeout=300), lane="context"),
        # WorkBuddy, Trae and Doubao reach Scenario Summaries from the event ledger the events-sync job
        # fills (host-adapter/lib/ledger_rollout.py); read-only on the ledger.
        ScheduledJob("ledger-rollout", 600.0, lambda: _run_cmd(
            [py, str(host_adapter / "ledger-rollout-sync.py")], env=catalog_env, timeout=300), lane="context"),
        # Error -> fix pairs from every host's own transcript (Claude, Antigravity, WorkBuddy, Doubao,
        # Codex): hooks of most hosts carry no usable tool result, so learning runs here and is
        # idempotent; the failure hook only reads the ledger (host-adapter/lib/error_fix.py).
        ScheduledJob("error-fix-backfill", 1800.0, lambda: _run_cmd(
            [py, str(host_adapter / "backfill_error_fixes.py"), "--since-days", "2", "--samples", "0"],
            timeout=600), lane=MAINTENANCE),
        ScheduledJob("guidance-worker", 300.0, lambda: _run_cmd([py, str(guidance_dir / "guidance_worker.py")], cwd=guidance_dir, env=guidance_env, timeout=600), lane="catalog"),
        ScheduledJob("topic-catalog", 300.0, lambda: _run_cmd(topic_catalog_cmd, env=catalog_env, timeout=600), lane="catalog"),
        ScheduledJob("topic-semantics", 600.0, lambda: _run_cmd(topic_semantics_cmd, env=catalog_env, timeout=900), lane="semantics"),
        ScheduledJob("context-links", 3600.0, lambda: _run_cmd([py, str(host_adapter / "context-bank-associations.py")], cwd=host_adapter, timeout=600), lane=MAINTENANCE),
        ScheduledJob("events-sync", 3600.0, lambda: _run_events_sync_py(py, root), lane=MAINTENANCE),
        # Every desktop transcript is checked against the shared parser: unknown host formats
        # that hide the person's words are reported, and rollouts written by an older parser
        # are rewritten (backed up, never losing stored words). See claude-code/transcript_fidelity_audit.py.
        ScheduledJob("transcript-fidelity", 21600.0, lambda: _run_cmd(
            [py, str(root / "claude-code" / "transcript_fidelity_audit.py")], timeout=900), lane=MAINTENANCE),
        # Read-only: Codex hooks still trusted, EP MCP still declared, recent rollouts captured
        # (a config.toml rewrite silently drops the first two). See v6/host_capture_check.py.
        ScheduledJob("host-capture-check", 3600.0, lambda: _run_cmd(
            [py, "-m", "v6.host_capture_check", "--state-root", str(root)], timeout=120), lane=MAINTENANCE),
        # Outcome signals (corrections, re-asks, failed tests after a turn) are what utility replay,
        # preference validation and the flywheel count. The extractor is deterministic and
        # incremental, but nothing ever scheduled it: the table stopped growing the day it was
        # last run by hand, so every "wait until there are enough samples" gate waited on nothing.
        ScheduledJob("outcome-signals", 3600.0, lambda: _run_cmd(
            [py, str(host_adapter / "outcome-signals.py"), "extract", "--since-days", "3"],
            cwd=host_adapter, timeout=600, whole_json=True), lane=MAINTENANCE),
        # A preference the system was unsure about is parked in the situational layer; it moves to
        # the stable layer once a second independent signal shows up. The step was only ever run
        # as a dry run, so nothing was ever promoted. Batched, logged, and reversible (--rollback).
        ScheduledJob("preference-promote", 86400.0, lambda: _run_cmd(
            [py, str(guidance_dir / "preference_backfill.py"), "--config", str(root / "guidance-v1" / "guidance-v1.json"),
             "--step", "promote", "--apply"], cwd=guidance_dir, env=guidance_env, timeout=600, whole_json=True), lane="catalog"),
        # The injection chain can break without any error reaching the person (a host update drops
        # the hook, the MCP adapter stops listing tools). The probe runs the real hook entries with a
        # synthetic prompt in the probe workspace, calls no model, and raises a health alert when a
        # step fails. Half-hourly keeps its receipts small.
        ScheduledJob("injection-probe", 1800.0, lambda: _run_cmd(
            [py, str(root / "bin" / "ep-injection-probe.py"), "--interval-seconds", "1800"], timeout=180), lane=MAINTENANCE),
        # The health watch checks this daemon; this looks back, so that neither can stop unnoticed.
        ScheduledJob("health-watch-alive", 1800.0, lambda: _run_cmd(
            [py, "-m", "v6.health_watch_alive", "--state-root", str(root)], timeout=60), lane=MAINTENANCE),
        # Draws 5% of high-confidence recall candidates into the spot-check queue, so that what gets
        # reviewed is not only what was already accepted. Deterministic, append-only, no model.
        ScheduledJob("random-audit", 86400.0, lambda: _run_cmd(
            [py, str(root / "bin" / "ep-random-audit.py"), "plan", "--apply"],
            env={"EVOLVING_PROFILE_RANDOM_AUDIT": "1"}, timeout=300), lane=MAINTENANCE),
        # K1 nightly paired replay: the only producer of causal "did this memory help" pairs that
        # credit write-back, demotion lists and the utility board wait on. The script itself
        # decides: it runs once per Asia/Shanghai night between 00:10 and 05:00 (a state file
        # claims the night before any model call, so restarts never repeat it) and returns
        # "idle" otherwise. Its own lane so a long night never delays maintenance; the timeout
        # is a backstop above the script's internal wall-clock limit. EP_UTILITY_NIGHTLY=0 disables.
        ScheduledJob("utility-nightly", 600.0, lambda: _run_cmd(
            [py, str(host_adapter / "utility-nightly.py"), "--state-root", str(root)],
            cwd=host_adapter, env={"EVOLVING_PROFILE_STATE_ROOT": str(root)}, timeout=5400), lane="utility"),
        # Crutch retirement: each night a few real turns are answered with one mechanism on and off,
        # and a mechanism that demonstrably no longer helps strong models is switched off for them
        # (reversible with one command, restored automatically if things get worse). Same night
        # window and lane as K1, so the two never run together. EP_MECHANISM_ABLATION=0 disables.
        ScheduledJob("mechanism-review", 600.0, lambda: _run_mechanism_review(py, host_adapter, root), lane="utility"),
        # Features that wait for enough samples (utility replay pairs, shadow decisions, labels...) are
        # tracked here so nobody has to remember to come back and ask: one row of counts per day, a
        # snapshot for the console, and a local notification the first time a gate is reached or when
        # one has not moved for 7 days. Read-only on the data; it never turns anything on.
        ScheduledJob("sample-gates", 86400.0, lambda: _run_cmd(
            [py, str(root / "bin" / "ep-sample-gates-watch.py"), "--root", str(root)],
            env={"EVOLVING_PROFILE_STATE_ROOT": str(root)}, timeout=300), lane=MAINTENANCE),
        # J7 judge check-up: plants known defects in good answers and checks that the cross-family
        # judge still catches them. The script decides on its own: it runs weekly only when
        # flywheel.judge_checkup_schedule is on, re-tests early when flywheel.judge_checkup_gate is on
        # and the last check-up is stale or failed, and returns "idle" otherwise (no model call).
        ScheduledJob("judge-checkup", 21600.0, lambda: _run_cmd(
            [py, str(host_adapter / "judge-checkup.py"), "--state-root", str(root), "tick"],
            cwd=host_adapter, env={"EVOLVING_PROFILE_STATE_ROOT": str(root)}, timeout=1800), lane="judge"),
        # Process memory appends to records.journal.jsonl and folds it into records.json only once the
        # journal is large; every reader replays the journal until then. Once a day is enough.
        ScheduledJob("process-journal-compact", 86400.0, lambda: _run_cmd(
            [py, str(host_adapter / "process-journal.py"), "compact", "--store", process_store],
            cwd=host_adapter, timeout=300), lane=MAINTENANCE),
        # Two read-only reports that only ever ran by hand. Weekly; the result is the job's last_summary.
        ScheduledJob("scenario-hub-audit", WEEK, lambda: _run_cmd(
            [py, str(host_adapter / "scenario-hub-audit.py"), "--state-root", str(root), "--json"],
            cwd=host_adapter, timeout=900, whole_json=True), lane=MAINTENANCE),
        ScheduledJob("process-memory-audit", WEEK, lambda: _run_cmd(
            [py, str(host_adapter / "process-memory-audit.py"), "--store", process_store,
             "--signals", str(root / "eval" / "outcome-signals" / "signals.sqlite"), "--json"],
            cwd=host_adapter, timeout=900, whole_json=True), lane=MAINTENANCE),
        # Did the text each hook produced arrive in the conversation whole? Read by ep-health-watch.
        ScheduledJob("injection-delivery", 21600.0, lambda: _run_cmd(
            [py, str(host_adapter / "lib" / "delivery_check.py"), "--hours", "24"],
            cwd=host_adapter, timeout=300, whole_json=True), lane=MAINTENANCE),
        # Restores the newest backup into a throwaway server once a month. The script decides: not due is "idle",
        # a bad moment (backup near, machine busy, second disk away) is "postponed" and looked at again an hour
        # later. A lane of its own, because a run takes minutes; it stops itself before this timeout, which
        # would leave its server and directory behind until the next run removes them.
        ScheduledJob("restore-drill", 3600.0, lambda: _run_cmd(
            [py, str(root / "bin" / "ep-restore-drill.py"), "--state-root", str(root), "--if-due"], timeout=6600), lane="restore-drill"),
        # Hosts without a native retain hook (Antigravity) reach the Bank through the ledger.
        ScheduledJob("ledger-bank-bridge", 900.0, lambda: _run_cmd([py, "-m", "v6.ledger_bank_bridge"], timeout=600), lane="bank-write"),
        ScheduledJob("incremental-sync", 3600.0, lambda: _run_cmd([py, "-m", "v6.incremental_sync"], timeout=300), lane=MAINTENANCE),
        ScheduledJob("entity-graph", 3600.0, lambda: _run_cmd([py, "-m", "v6.entity_graph"], timeout=600), lane=MAINTENANCE),
        ScheduledJob("entity-state", 3600.0, lambda: _run_cmd([py, "-m", "v6.entity_state"], timeout=300, whole_json=True), lane=MAINTENANCE),
        # These print an indented report; without whole_json only its closing brace reached the job state.
        ScheduledJob("artifact-index", 3600.0, lambda: _run_cmd([py, "-m", "v6.artifact_index"], timeout=300, whole_json=True), lane=MAINTENANCE),
        ScheduledJob("ontology-hygiene", 86400.0, lambda: _run_cmd([py, "-m", "v6.ontology_hygiene", "--apply"], timeout=600, whole_json=True), lane=MAINTENANCE),
        ScheduledJob("sqlite-hygiene", 86400.0, lambda: _run_cmd([py, "-m", "v6.sqlite_hygiene", "--apply"], timeout=600, whole_json=True), lane=MAINTENANCE),
        ScheduledJob("pg-analyze", 86400.0, lambda: _run_cmd([py, "-m", "v6.pg_autotune", "--analyze-only"], timeout=300, whole_json=True), lane=MAINTENANCE),
        # Storage governance (6.2): archive tool rows of sessions idle > 30 days
        # (self-skips unless the installed ledger carries the archived-session guard).
        ScheduledJob("events-retention", 86400.0, lambda: _run_cmd([py, "-m", "v6.events_retention"], env=storage_env, timeout=900), lane=MAINTENANCE),
    ] + ([
        # Admission tiering (6.2): new low-value units and near-duplicates go warm.
        ScheduledJob("memory-tiering", 600.0, lambda: _run_cmd([py, "-m", "v6.memory_tiering", "admit"],
                                                               env=tiering_env, timeout=600), lane="bank-write"),
    ] if resolved_bank else [])
    # ratchet: set by v6/services.py for its own children, not a switch
    if os.environ.get("EP_SUPERVISED") == "1":
        # Installed by scripts/install.py (v6/services.py runs this daemon). The maintainer's machine has
        # these four as launchd jobs of their own, and its backups in the format restore-drill knows.
        jobs = [job for job in jobs if job.name != "restore-drill"] + [
            ScheduledJob("backup", 86400.0, lambda: _run_cmd([py, "-m", "v6.backup"], timeout=3600, whole_json=True), lane=MAINTENANCE),
            ScheduledJob("log-rotate", 86400.0, lambda: _run_cmd([py, str(root / "bin" / "ep-rotate-logs.py")], timeout=300), lane=MAINTENANCE),
            ScheduledJob("health-watch", 1200.0, lambda: _run_cmd([py, str(root / "bin" / "ep-health-watch.py")], timeout=300), lane=MAINTENANCE),
        ]
        jobs.append(ScheduledJob("summarize-pending", 86400.0, lambda: _run_cmd(
            [py, str(root / "events" / "summarize_pending.py"), "--budget-tokens", "300000", "--max-sessions", "40"],
            env={"EP_EPISODE_SIX_COLUMN": "1", "EP_EPISODE_ROLLUP": "1", "EP_FORWARD_INTENTS": "1"}, timeout=7200) if _has_model(root) else {"status": "idle", "reason": "no model"}, lane="episodes"))
    for job in jobs:
        job.reads = job_evidence.READS.get(job.name)
    return jobs


def _scan_watch_signature(paths: list[Path]) -> float:
    latest = 0.0
    for base in paths:
        if not base.exists():
            continue
        try:
            st = base.stat().st_mtime
            if st > latest:
                latest = st
            for child in base.iterdir():
                cst = child.stat().st_mtime
                if cst > latest:
                    latest = cst
        except OSError:
            continue
    return latest


def main() -> int:
    import argparse
    import os
    import signal

    parser = argparse.ArgumentParser(description="EP v6 Unified Event-Driven Scheduler Daemon")
    parser.add_argument("--data-root", default=os.environ.get("EP_DATA_ROOT") or str(Path.home() / ".evolving-profile"))
    parser.add_argument("--bank-id", default=os.environ.get("EVOLVING_PROFILE_BANK_ID"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=12096)
    parser.add_argument("--tick-seconds", type=float, default=5.0)
    args = parser.parse_args()

    root = Path(args.data_root).expanduser()
    switches = enable_switch_file(root)
    daemon = SchedulerDaemon(root / "state" / "v6-scheduler.sqlite3")
    for job in build_production_jobs(root, bank_id=args.bank_id):
        daemon.register(job)
    daemon.retire_unregistered()

    watch_dirs = [
        Path.home() / ".codex" / "sessions",
        root / "claude-code" / "rollouts",
        root / "antigravity" / "rollouts",
        root / "host-rollouts",
        Path.home() / ".gemini" / "antigravity" / "brain",
    ]
    last_watch_mtime = _scan_watch_signature(watch_dirs)

    server = create_daemon_control_server(daemon, host=args.host, port=args.port)
    control_thread = threading.Thread(target=server.serve_forever, daemon=True)
    control_thread.start()

    def _handle_signal(_sig, _frame):
        daemon.stop()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    print(json.dumps({"at": _utc_now(), "status": "started", "host": args.host, "port": args.port, "jobs": sorted(daemon._jobs),
                      "switch_file": switches}, ensure_ascii=False), flush=True)
    last_states: dict[str, str] = {}
    try:
        while not daemon._stop_event.is_set():
            # Event-driven wake: when new session files appear, immediately mark context-worker due.
            cur_mtime = _scan_watch_signature(watch_dirs)
            if cur_mtime > last_watch_mtime:
                last_watch_mtime = cur_mtime
                with daemon._connect() as conn:
                    conn.execute("UPDATE job_state SET next_due_at=0 WHERE name IN ('context-worker', 'retention-worker')")
                    conn.commit()
            results = daemon.tick()
            for res in results:
                name, st = res.get("job", ""), res.get("status", "")
                # Quiet idle: log only on error or state transition.
                if st == "error" or st != "idle" or last_states.get(name) != st:
                    print(json.dumps({"at": _utc_now(), **res}, ensure_ascii=False), flush=True)
                last_states[name] = st
            daemon._stop_event.wait(args.tick_seconds)
    finally:
        # Lane threads are daemon threads; give a finishing job a moment to record its state.
        daemon.join_lanes(timeout=5.0)
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
