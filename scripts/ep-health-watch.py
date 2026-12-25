#!/usr/bin/env python3
"""EP health watch: look for the failures that otherwise go unnoticed and raise an alert.

Checks (each yields ok/warn/critical plus details):
  mcp_tools        per-tool failure rate over 24 h from audit/mcp-tool-activity.jsonl
                   (argument-validation rejections are counted separately as caller-contract errors)
  mental_models    models set to refresh (after consolidation / cron) but not refreshed for 7+ days; with the
                   on_demand refresh policy, models whose refresh is due and still has not happened
  async_ops        failed async_operations in 24 h; pending ops whose next_retry_at is 7+ days out
  stale_adapters   running evolving_profile_controller_mcp.py older than the newest adapter/guidance .py
  api_log          the API log still grows while the injection probe reports
  audit_disk       size of ~/.evolving-profile/audit and of any single live audit/*.jsonl
  console_assets   every /_next/static file the console home page references must be served (200)
  injection_probe  verdict written by ep-injection-probe.py (hook chain driven with a synthetic prompt, no model):
                   failed steps and a stale report are critical
  ops_config       ops-config-check.py: scheduled jobs pointing at missing/dated paths, env keys set twice, a model
                   address that is a web page (warn only; detail in the check's alerts)
  storage_budget   per top-level area (Postgres via pg_database_size, backups, audit, ...) vs the max_bytes budget in
                   config/retention-registry.json, plus 7-day growth from control-plane/storage-history.jsonl
                   (growth is shown in the console only, it never triggers a notification)
  recall_yield     hook recalls that found candidates and returned none of them, share over 24 h; optional lanes that failed
  never_succeeds   optional steps and model callers that were tried for days without one success
  effect_evidence  jobs, steps and mechanisms that report no error and have input but no result, or never ran
  token_budget     the daily token guard answers and counts everything (it lets calls through when it cannot)
  health_watch     what this script itself could not read during the run
  quiet_failures   steps of recall, injection and capture that failed and were skipped, 5+ times in 24 h at one place
  database_writes  temporary files and WAL written per day (a query that spills or a table rewritten on every recall)
  knowledge_base   golden questions that lost first place or were not re-run, reported tool defects nobody fixed,
                   the automatic review not running
  v6_jobs          state/v6-scheduler.sqlite3: jobs failing or partial 3+ times in a row, jobs that stopped running
  memory_pressure  macOS memory pressure critical, or swap nearly full, for 3 runs in a row
  services         API, controller, worker and scheduler answer /health, 2 runs in a row
  rerank           share of head-rerank attempts skipped in the last hour (from the API log), 2 runs in a row
  host_capture     host transcripts newer than the event ledger for 2+ h, and findings of v6/host_capture_check.py
  event_loop       "EVENT LOOP BLOCKED" lines of the API and the worker in the last hour

Output: control-plane/health-alerts.json, one JSON line appended to logs/health-watch.log, and a
macOS notification when the alert set changes or (while still failing) once per 6 h.
Runs read-only against Postgres via psql; the database URL is read from the profile env file,
handed to psql through PG* environment variables and never logged.

    ep-health-watch.py [--no-notify] [--print]
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

HOME = Path.home()
EP = HOME / ".evolving-profile"
AUDIT = EP / "audit"
API_URL = os.environ.get("EVOLVING_PROFILE_API_URL") or "http://127.0.0.1:12088"
TOKEN_BUDGET_URL = API_URL + "/v1/default/daily-token-budget"
OUT = EP / "control-plane" / "health-alerts.json"
LOG = EP / "logs" / "health-watch.log"
ENV_FILE = EP / "profiles" / "evolving-profile-api.env"
PSQL = os.environ.get("EVOLVING_PROFILE_PSQL") or shutil.which("psql") or "psql"
ADAPTER_DIRS = [EP / "runtime" / "host-adapter", EP / "runtime" / "guidance"]
ADAPTER_SCRIPT = "evolving_profile_controller_mcp.py"

# thresholds
TOOL_WINDOW_H = 24
TOOL_MIN_CALLS, TOOL_FAIL_RATE = 3, 0.5
TOOL_ALLFAIL_WINDOW_H, TOOL_ALLFAIL_MIN_CALLS = 6, 2
MM_STALE_DAYS = 7
MM_DUE_GRACE_DAYS = 2              # on_demand: an unread model falls due at MM_STALE_DAYS, then waits for a consolidation
MENTAL_MODELS_URL = API_URL + "/v1/default/banks/{bank}/mental-models?detail=content&limit=1000"
OP_RETRY_FAR_DAYS = 7
OP_FAILED_CRITICAL = 20
AUDIT_WARN_GB, AUDIT_CRIT_GB = 3.0, 6.0
AUDIT_FILE_WARN_MB = 500           # a live jsonl this big means rotation is not running
RENOTIFY_SECONDS = 6 * 3600
# fixture banks created by tests; reported but never raise status
TEST_BANK_RE = re.compile(r"^(mm[a-z]+-[0-9a-f]{6,}|template_test_)")
CONTRACT_RE = re.compile(r"^(invalid_arguments|[a-z_]+_required\b)|\bmust be\b", re.I)

LEVEL = {"ok": 0, "warn": 1, "critical": 2}


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_ts(value):
    try:
        t = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except (ValueError, OverflowError):
        return None


def result(status="ok", alerts=None, **details):
    return {"status": status, "alerts": alerts or [], "details": details}


def alert(aid, level, message):
    return {"id": aid, "level": level, "message": message}


def write_atomic(path: Path, text: str, mode: int = 0o600) -> None:
    """Replace `path` in one step. The temporary name is unique: two runs at once used to share one
    and the slower run crashed when its file had already been renamed away."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def worst(alerts, default="ok"):
    return max((a["level"] for a in alerts), key=LEVEL.get, default=default)


# ---------------------------------------------------------------- MCP tools
def tail_rows_since(path: Path, since: dt.datetime, max_bytes=64 * 1024 * 1024):
    """Read rows newer than `since` by scanning backwards in chunks (file is time ordered)."""
    rows = []
    if not path.exists():
        return rows
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        floor = max(0, pos - max_bytes)
        carry = b""
        done = False
        while pos > floor and not done:
            step = min(4 * 1024 * 1024, pos - floor)
            pos -= step
            fh.seek(pos)
            block = fh.read(step) + carry
            parts = block.split(b"\n")
            carry = parts[0] if pos > 0 else b""
            lines = parts[1:] if pos > 0 else parts
            for raw in reversed(lines):
                if not raw.strip():
                    continue
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                t = parse_ts(row.get("at"))
                if t is None:
                    continue
                if t < since:
                    done = True
                    break
                row["_t"] = t
                rows.append(row)
    return rows


def check_mcp_tools():
    now = now_utc()
    since = now - dt.timedelta(hours=TOOL_WINDOW_H)
    rows = tail_rows_since(AUDIT / "mcp-tool-activity.jsonl", since)
    per = {}
    for r in rows:
        tool = r.get("tool") or "?"
        s = per.setdefault(tool, {"calls": 0, "real_failures": 0, "contract_errors": 0, "recent_calls": 0,
                                  "recent_real_failures": 0, "last_error": None, "last_failure_at": None})
        failed = bool(r.get("failed")) or r.get("status") == "failed"
        err = str(r.get("error") or "")
        # The adapter now classifies each failure itself (error_kind); fall back to
        # text heuristics only for records written before 2026-11-24.
        kind = r.get("error_kind")
        contract = failed and (kind == "caller_contract" if kind else
                               (r.get("binding_state") == "unbound_invalid_arguments" or CONTRACT_RE.search(err)))
        recent = r["_t"] >= now - dt.timedelta(hours=TOOL_ALLFAIL_WINDOW_H)
        if contract:
            s["contract_errors"] += 1
            continue
        s["calls"] += 1
        s["recent_calls"] += recent
        if failed:
            s["real_failures"] += 1
            s["recent_real_failures"] += recent
            if not s["last_failure_at"] or r["_t"].isoformat() > s["last_failure_at"]:
                s["last_failure_at"], s["last_error"] = r["_t"].isoformat(), err[:160]
    alerts, contract_report = [], {}
    for tool, s in sorted(per.items()):
        s["failure_rate"] = round(s["real_failures"] / s["calls"], 3) if s["calls"] else 0.0
        if s["contract_errors"]:
            contract_report[tool] = s["contract_errors"]
        all_fail = s["recent_calls"] >= TOOL_ALLFAIL_MIN_CALLS and s["recent_real_failures"] == s["recent_calls"]
        if all_fail:
            alerts.append(alert(f"mcp:{tool}:all_failing_{TOOL_ALLFAIL_WINDOW_H}h", "critical",
                                f"{tool}: all {s['recent_calls']} calls failed in last {TOOL_ALLFAIL_WINDOW_H}h "
                                f"(last error: {s['last_error']})"))
        elif s["calls"] >= TOOL_MIN_CALLS and s["failure_rate"] >= TOOL_FAIL_RATE:
            alerts.append(alert(f"mcp:{tool}:failure_rate", "warn",
                                f"{tool}: {s['real_failures']}/{s['calls']} calls failed in {TOOL_WINDOW_H}h "
                                f"({s['failure_rate']:.0%}; last error: {s['last_error']})"))
    return result(worst(alerts), alerts, window_hours=TOOL_WINDOW_H, rows_in_window=len(rows), tools=per,
                  caller_contract_errors=contract_report,
                  note="caller_contract_errors = argument-validation rejections; excluded from failure rates")


# ---------------------------------------------------------------- Postgres
def db_env():
    url = None
    for line in ENV_FILE.read_text(errors="replace").splitlines():
        m = re.match(r"\s*(?:export\s+)?EVOLVING_PROFILE_API_DATABASE_URL\s*=\s*(.*)$", line)
        if m:
            url = m.group(1).strip().strip("'\"")
    if not url:
        raise RuntimeError("EVOLVING_PROFILE_API_DATABASE_URL not found in profile env")
    u = urllib.parse.urlparse(url.replace("postgresql+asyncpg", "postgresql", 1))
    env = dict(os.environ, PGCONNECT_TIMEOUT="10", PGOPTIONS="-c statement_timeout=20000 -c default_transaction_read_only=on")
    env.update(PGHOST=u.hostname or "127.0.0.1", PGPORT=str(u.port or 5432),
               PGDATABASE=(u.path or "/postgres").lstrip("/"))
    if u.username:
        env["PGUSER"] = urllib.parse.unquote(u.username)
    if u.password:
        env["PGPASSWORD"] = urllib.parse.unquote(u.password)
    return env


def sql_json(env, query):
    wrapped = f"select coalesce(json_agg(t), '[]'::json) from ({query}) t"
    p = subprocess.run([PSQL, "-X", "-At", "-v", "ON_ERROR_STOP=1", "-c", wrapped], env=env,
                       capture_output=True, text=True, timeout=40)
    if p.returncode != 0:
        # stderr can echo connection details; keep only the first line without the URL
        raise RuntimeError("psql failed: " + (p.stderr.strip().splitlines() or ["?"])[0][:160])
    return json.loads(p.stdout.strip() or "[]")


def mental_model_freshness(bank, fetch=None):
    """{model id: freshness} as the API judges it, {} under the ``always`` refresh policy (it reports none).

    Asked, not recomputed: a second copy of the rule here is how a page nothing happened to came to be called stale.
    """
    url = MENTAL_MODELS_URL.format(bank=urllib.parse.quote(bank, safe=""))
    body = fetch(url) if fetch else json.loads(urllib.request.urlopen(url, timeout=20).read())
    return {m["id"]: m["freshness"] for m in body.get("items") or [] if m.get("freshness")}


def check_mental_models(env, fetch=None):
    rows = sql_json(env, f"""
        select bank_id, id, name, last_refreshed_at,
               extract(epoch from (now()-last_refreshed_at))/86400 as age_days,
               (trigger->>'refresh_after_consolidation')='true' as after_consolidation,
               nullif(trigger->>'refresh_cron','') as cron
        from mental_models
        where (trigger->>'refresh_after_consolidation')='true' or coalesce(trigger->>'refresh_cron','')<>''""")
    banks, ignored, stale_names, alerts, fresh = {}, {}, [], [], {}
    for bank in sorted({r["bank_id"] for r in rows if not TEST_BANK_RE.search(r["bank_id"])}):
        try:
            fresh[bank] = mental_model_freshness(bank, fetch)
        except (OSError, ValueError) as exc:
            fresh[bank] = None
            alerts.append(alert(f"mental_models:{bank}:unchecked", "warn",
                                f"the API did not say which mental models of {bank} are due: {type(exc).__name__}"))
    for r in rows:
        tgt = ignored if TEST_BANK_RE.search(r["bank_id"]) else banks
        b = tgt.setdefault(r["bank_id"], {"should_refresh": 0, "stale": 0, "oldest_days": 0.0})
        b["should_refresh"] += 1
        judged = (fresh.get(r["bank_id"]) or {}).get(r["id"])
        if judged:
            b["source_changed"] = b.get("source_changed", 0) + (judged["state"] == "source_changed")
            overdue = judged["refresh_due"] and r["age_days"] > MM_STALE_DAYS + MM_DUE_GRACE_DAYS
        else:
            overdue = r["age_days"] > MM_STALE_DAYS and fresh.get(r["bank_id"], {}) is not None
        if overdue:
            b["stale"] += 1
            b["oldest_days"] = round(max(b["oldest_days"], r["age_days"]), 1)
            if tgt is banks:
                stale_names.append((r["age_days"], r["name"]))
    for bank, b in banks.items():
        if b["stale"]:
            level = "critical" if b["stale"] / b["should_refresh"] >= 0.5 else "warn"
            worst_names = [n for _, n in sorted(stale_names, reverse=True)[:5]]
            alerts.append(alert(f"mental_models:{bank}:stale", level,
                                f"{b['stale']}/{b['should_refresh']} refreshable mental models in {bank} not refreshed "
                                f"for >{MM_STALE_DAYS}d (oldest {b['oldest_days']}d): " + "; ".join(worst_names)))
    return result(worst(alerts), alerts, stale_threshold_days=MM_STALE_DAYS, banks=banks,
                  ignored_test_banks={"count": len(ignored), "stale": sum(b["stale"] for b in ignored.values())})


def check_async_ops(env):
    failed = sql_json(env, "select operation_type, count(*) n, max(updated_at) last_at, "
                           "(array_agg(left(error_message,120) order by updated_at desc))[1] last_error "
                           "from async_operations where status='failed' and updated_at > now()-interval '24 hours' "
                           "group by 1")
    far = sql_json(env, f"select operation_type, count(*) n, max(next_retry_at) latest_retry, "
                        f"min(next_retry_at) earliest_retry from async_operations where status='pending' "
                        f"and next_retry_at > now()+interval '{OP_RETRY_FAR_DAYS} days' group by 1")
    alerts = []
    for r in failed:
        alerts.append(alert(f"async_ops:failed:{r['operation_type']}", "critical" if r["n"] >= OP_FAILED_CRITICAL else "warn",
                            f"{r['n']} failed {r['operation_type']} async ops in 24h (last error: {r['last_error']})"))
    for r in far:
        alerts.append(alert(f"async_ops:retry_far:{r['operation_type']}", "warn",
                            f"{r['n']} pending {r['operation_type']} ops retry only after >{OP_RETRY_FAR_DAYS}d "
                            f"(latest {r['latest_retry']})"))
    return result(worst(alerts), alerts, failed_24h=failed, pending_far_retry=far)


# ---------------------------------------------------------------- adapters
def newest_source_mtime():
    best, best_path = 0.0, None
    for base in ADAPTER_DIRS:
        for p in base.rglob("*.py"):
            if "__pycache__" in p.parts or p.name.startswith("test_"):
                continue
            try:
                m = p.stat().st_mtime
            except OSError:
                continue
            if m > best:
                best, best_path = m, p
    return best, best_path


def ps_table():
    if os.name == "nt":  # no ps there; the service checks ask the ports instead
        return {}
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,lstart=,command="], capture_output=True, text=True, timeout=20).stdout
    table = {}
    for line in out.splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+)\s+(\w{3} \w{3}\s+\d+ \d\d:\d\d:\d\d \d{4})\s+(.*)$", line)
        if m:
            started = time.mktime(time.strptime(re.sub(r"\s+", " ", m.group(3)), "%a %b %d %H:%M:%S %Y"))
            table[int(m.group(1))] = {"ppid": int(m.group(2)), "start": started, "cmd": m.group(4)}
    return table


def parent_app(table, pid):
    seen, cur = set(), table.get(pid, {}).get("ppid")
    first = None
    while cur and cur not in seen and cur in table:
        seen.add(cur)
        cmd = table[cur]["cmd"]
        m = re.search(r"/([^/]+)\.app/", cmd)
        if m:
            return m.group(1)
        first = first or cmd.split()[0].rsplit("/", 1)[-1]
        cur = table[cur]["ppid"]
        if cur <= 1:
            break
    return first or "unknown"


# Adapters started after this moment carry the live-reload logic (re-exec on
# source change before serving a request); only older processes need a restart.
SELF_UPDATE_SINCE = dt.datetime(2026, 11, 24, 2, 12).timestamp()


def check_retention_queue():
    state_path = EP / "retention" / "worker-state.json"
    alerts = []
    if not state_path.exists():
        return result("ok", [], present=False)
    data = json.loads(state_path.read_text())
    quarantined = int(data.get("quarantined_items") or 0)
    held = int(data.get("held_items") or 0)
    queue_items = int(data.get("queue_items") or 0)
    if quarantined >= 50:
        alerts.append(alert("retention:quarantined_items", "critical",
                            f"{quarantined} retain items quarantined in retention-queue.json (held={held}, queue={queue_items})"))
    elif quarantined > 0:
        alerts.append(alert("retention:quarantined_items", "warn",
                            f"{quarantined} retain item(s) quarantined in retention-queue.json (held={held}, queue={queue_items})"))
    # The dispatcher submits one batch at a time: a batch that never finishes stops every host's memories.
    waiting_minutes = 0
    queue_path = EP / "codex" / "state" / "retention-queue.json"
    try:
        rows = json.loads(queue_path.read_text())["items"]
        captured = [dt.datetime.fromisoformat(str(r["captured_at"]).replace("Z", "+00:00")).timestamp() for r in rows
                    if r.get("captured_at") and not r.get("retention_origin_hold") and not r.get("retention_quarantine")]
        waiting_minutes = int((time.time() - min(captured)) / 60) if captured else 0
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if waiting_minutes >= 60:
        alerts.append(alert("retention:not_moving", "critical" if waiting_minutes >= 360 else "warn",
                            f"oldest captured turn has waited {waiting_minutes} min to be stored "
                            f"(worker={data.get('status')}, queue={queue_items}, held={held})"))
    return result(worst(alerts), alerts, quarantined_items=quarantined, held_items=held,
                  oldest_waiting_minutes=waiting_minutes, queue_items=queue_items, worker_status=data.get("status"), updated_at=data.get("at"))


def check_transcript_fidelity():
    """The v6 daemon's transcript-fidelity job: no person's words lost between desktop
    transcripts and EP rollouts (claude-code/transcript_fidelity_audit.py)."""
    state_path = EP / "state" / "transcript-fidelity.json"
    if not state_path.exists():
        return result("warn", [alert("fidelity:never_ran", "warn", "transcript fidelity audit has not run yet")], present=False)
    data = json.loads(state_path.read_text())
    alerts = []
    try:
        age_h = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(data["checked_at"])).total_seconds() / 3600
    except (KeyError, TypeError, ValueError):
        age_h = None
    if age_h is None or age_h > 14:      # scheduled every 6 h
        alerts.append(alert("fidelity:stale", "warn", f"transcript fidelity audit last ran {age_h and round(age_h, 1)} h ago"))
    unknown = data.get("unclassified") or {}
    if unknown:
        alerts.append(alert("fidelity:unclassified_text", "warn",
                            f"{len(unknown)} desktop session(s) contain text that is neither parsed nor known host text "
                            f"(possible new loss path): {', '.join(sorted(unknown)[:3])}"))
    blocked = data.get("blocked") or []
    if blocked:
        alerts.append(alert("fidelity:rewrite_blocked", "warn",
                            f"{len(blocked)} stale rollout(s) not rewritten because stored words would be lost"))
    return result(worst(alerts), alerts, sessions=data.get("sessions"), rewritten=data.get("rewritten"),
                  created=data.get("created"), checked_at=data.get("checked_at"))


def check_stale_adapters():
    newest, newest_path = newest_source_mtime()
    table = ps_table()
    stale, fresh, self_updating = [], 0, 0
    for pid, p in table.items():
        if ADAPTER_SCRIPT in p["cmd"] and "ps -axo" not in p["cmd"] and "grep" not in p["cmd"].split()[0]:
            if p["start"] < newest and p["start"] >= SELF_UPDATE_SINCE:
                # Started after live reload shipped: it re-execs with the new code
                # before serving its next request, so idle staleness is harmless.
                self_updating += 1
            elif p["start"] < newest:
                stale.append({"pid": pid, "ppid": p["ppid"], "parent_app": parent_app(table, pid),
                              "started": dt.datetime.fromtimestamp(p["start"]).isoformat(timespec="seconds")})
            else:
                fresh += 1
    alerts = []
    if stale:
        desc = ", ".join(f"pid {s['pid']} ({s['parent_app']}, started {s['started']})" for s in stale)
        alerts.append(alert("adapters:stale", "warn", f"{len(stale)} MCP adapter process(es) run code older than the newest "
                            f"source ({newest_path.name if newest_path else '?'} @ "
                            f"{dt.datetime.fromtimestamp(newest).isoformat(timespec='seconds')}): {desc}"))
    return result(worst(alerts), alerts, up_to_date=fresh, self_updating_idle=self_updating, stale=stale,
                  newest_source=str(newest_path) if newest_path else None,
                  newest_source_mtime=dt.datetime.fromtimestamp(newest).isoformat(timespec="seconds") if newest else None)


# ---------------------------------------------------------------- disk
def dir_bytes(path: Path) -> int:
    p = subprocess.run(["du", "-sk", str(path)], capture_output=True, text=True, timeout=120)
    return int(p.stdout.split()[0]) * 1024


def check_audit_disk():
    total = dir_bytes(AUDIT)
    gb = total / 1024 ** 3
    alerts = []
    if gb >= AUDIT_CRIT_GB:
        alerts.append(alert("disk:audit_size", "critical", f"audit/ is {gb:.2f} GB (>= {AUDIT_CRIT_GB} GB)"))
    elif gb >= AUDIT_WARN_GB:
        alerts.append(alert("disk:audit_size", "warn", f"audit/ is {gb:.2f} GB (>= {AUDIT_WARN_GB} GB)"))
    big = {p.name: round(p.stat().st_size / 1024 ** 2, 1) for p in AUDIT.glob("*.jsonl")
           if p.stat().st_size > AUDIT_FILE_WARN_MB * 1024 ** 2}
    for name, mb in big.items():
        alerts.append(alert(f"disk:unrotated:{name}", "warn", f"audit/{name} is {mb} MB; rotation (ep-rotate-audit.py) is not keeping up"))
    return result(worst(alerts), alerts, audit_gb=round(gb, 2), warn_gb=AUDIT_WARN_GB, critical_gb=AUDIT_CRIT_GB,
                  oversized_live_files_mb=big)


# ---------------------------------------------------------------- storage budgets
REGISTRY = EP / "config" / "retention-registry.json"
STORAGE_HISTORY = EP / "control-plane" / "storage-history.jsonl"


def fmt_bytes(n):
    return f"{n / 1024 ** 3:.2f} GB" if abs(n) >= 1024 ** 3 else f"{n / 1024 ** 2:.0f} MB"


def _important_free_bytes(path):
    """Free space including purgeable data, as Finder shows it; None when unavailable."""
    swift = shutil.which("swift") or "/usr/bin/swift"
    script = ("import Foundation; let v = try! URL(fileURLWithPath: CommandLine.arguments[1])"
              ".resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey]);"
              " print(v.volumeAvailableCapacityForImportantUsage ?? 0)")
    try:
        p = subprocess.run([swift, "-e", script, str(path)], capture_output=True, text=True, timeout=30)
        value = int(p.stdout.strip().splitlines()[-1])
        return value if value > 0 else None
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def check_storage_budget(env):
    if not REGISTRY.is_file():
        return result("ok", [], note="no storage budgets are set on this computer")
    reg = json.loads(REGISTRY.read_text())
    budgets = reg.get("budgets", [])
    growth_cfg = reg.get("growth_alert", {})
    window_days = growth_cfg.get("window_days", 7)
    frac = growth_cfg.get("fraction_of_budget", 0.15)
    keep_days = growth_cfg.get("history_keep_days", 60)
    now = time.time()
    sizes, errors = {}, {}
    for b in budgets:
        area = b["area"]
        try:
            if b.get("kind") == "pg_database_size":
                if env is None:
                    raise RuntimeError("database unavailable")
                sizes[area] = int(sql_json(env, "select pg_database_size(current_database()) as b")[0]["b"])
            else:
                sizes[area] = dir_bytes(EP / area)
        except Exception as exc:
            errors[area] = f"{type(exc).__name__}: {str(exc)[:100]}"
    # An area with its own budget inside another area (context/source-cache in context) is
    # counted once, against its own budget, not again in the parent's.
    for parent in list(sizes):
        nested = [a for a in sizes if a != parent and a.startswith(parent + "/")
                  and not any(o != a and a.startswith(o + "/") and o.startswith(parent + "/") for o in sizes)]
        if nested and next((b for b in budgets if b["area"] == parent), {}).get("kind") != "pg_database_size":
            sizes[parent] = max(0, sizes[parent] - sum(sizes[a] for a in nested))
    history = []
    try:
        for line in STORAGE_HISTORY.read_text().splitlines():
            try:
                row = json.loads(line)
                if now - row["ts"] <= keep_days * 86400:
                    history.append(row)
            except (ValueError, KeyError, TypeError):
                continue
    except FileNotFoundError:
        pass
    ref_rows = [r for r in history if now - r["ts"] <= window_days * 86400 + 3600]
    ref = min(ref_rows, key=lambda r: r["ts"]) if ref_rows else None
    history.append({"ts": round(now, 1), "at": now_utc().isoformat(timespec="seconds"), "sizes": sizes})
    write_atomic(STORAGE_HISTORY, "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in history))
    alerts, rows = [], {}
    for b in budgets:
        area, cap = b["area"], b["max_bytes"]
        if area not in sizes:
            alerts.append(alert(f"storage:{area}:unmeasured", "warn", f"{area}: size not measurable ({errors.get(area)})"))
            continue
        cur = sizes[area]
        row = {"bytes": cur, "budget_bytes": cap, "used_pct": round(100 * cur / cap, 1)}
        if cur > cap:
            alerts.append(alert(f"storage:{area}:over_budget", "warn", f"{area} is {fmt_bytes(cur)}, over budget {fmt_bytes(cap)}"))
        if ref and area in ref["sizes"]:
            span = (now - ref["ts"]) / 86400
            if span >= 1:
                growth7 = (cur - ref["sizes"][area]) / span * window_days
                row.update(growth_7d_bytes=int(growth7), growth_basis_days=round(span, 1),
                           growth_pct_of_budget=round(100 * growth7 / cap, 1))
                if growth7 > frac * cap:
                    days_left = max(0.0, (cap - cur) / (growth7 / window_days))
                    row["days_to_budget"] = round(days_left, 1)
                    alerts.append(alert(f"storage:{area}:fast_growth", "warn",
                                        f"{area} grows ~{fmt_bytes(growth7)}/7d ({100 * growth7 / cap:.0f}% of its {fmt_bytes(cap)} budget, limit {frac:.0%}); "
                                        f"at this rate it reaches the budget in ~{days_left:.0f} days"))
            else:
                row["growth"] = "insufficient_history(<1d)"
        else:
            row["growth"] = "no_history"
        rows[area] = row
    # Budgets bound EP's own areas; the volume itself can still fill up from anything else.
    disk = reg.get("disk_free", {})
    try:
        plain = shutil.disk_usage(EP).free
        # macOS counts Time Machine local snapshots, iCloud-evictable files and caches as
        # "purgeable": not free in statfs, but released automatically when space is needed.
        # Finder reports free + purgeable; judge by that figure, as macOS itself does.
        free = _important_free_bytes(EP) or plain
        rows["disk_free"] = {"bytes": free, "immediately_free_bytes": plain,
                             "basis": "available_for_important_usage" if free != plain else "statfs_free"}
        crit, warn_at = disk.get("critical_bytes", 10 * 1024 ** 3), disk.get("warn_bytes", 25 * 1024 ** 3)
        if free < crit:
            alerts.append(alert("storage:disk_free:critical", "critical", f"only {fmt_bytes(free)} free on the EP volume"))
        elif free < warn_at:
            alerts.append(alert("storage:disk_free:low", "warn", f"only {fmt_bytes(free)} free on the EP volume"))
    except OSError as exc:
        errors["disk_free"] = type(exc).__name__
    return result(worst(alerts), alerts, areas=rows, history_points=len(history), growth_window_days=window_days,
                  growth_limit_pct_of_budget=int(frac * 100), measure_errors=errors or None)


def check_console_assets(base=None, opener=None):
    """The web console must be able to serve the files its own pages ask the browser for.

    A console whose process is up and whose pages return 200 can still be an empty shell when
    `.next/static` is missing: every script and stylesheet 404s and the page never starts (seen
    2026-12-11, stuck on "verifying the memory bank"). Port and API checks cannot see that, so this
    fetches the home page like a browser would and requests each `/_next/static/...` file it names."""
    base = (base or os.environ.get("EVOLVING_PROFILE_CONSOLE_URL") or "http://127.0.0.1:9999").rstrip("/")
    import urllib.request
    open_url = opener or (lambda url: urllib.request.urlopen(url, timeout=8))

    def status(url):
        try:
            with open_url(url) as resp:
                resp.read(1)
                return getattr(resp, "status", 200), resp
        except urllib.error.HTTPError as exc:
            return exc.code, None

    try:
        with open_url(base + "/") as resp:
            html = resp.read(2 * 1024 * 1024).decode("utf-8", "replace")
    except Exception as exc:
        return result("warn", [alert("console:unreachable", "warn", f"console home page unavailable: {type(exc).__name__}")],
                      base=base)
    assets = sorted(set(re.findall(r"/_next/static/[^\"'\s\\)<>]+", html)))
    if not assets:
        return result("warn", [alert("console:no_assets", "warn", "console home page names no static files to check")],
                      base=base, assets=0)
    missing = []
    for path in assets[:60]:
        try:
            code, _ = status(base + path)
        except (OSError, ValueError, http.client.HTTPException):
            code = None
        if code != 200:
            missing.append(path)
    alerts = []
    if missing:
        alerts.append(alert("console:static_missing", "critical",
                            f"console cannot serve {len(missing)} of {min(len(assets), 60)} static files its pages use "
                            f"(e.g. {missing[0]}); pages will not load. Check .next/static in the deployed console and restart it"))
    return result(worst(alerts), alerts, base=base, assets=len(assets), checked=min(len(assets), 60), missing=missing[:5])


_PATH_TOKEN = re.compile(r"""(?:~|/Users/[^/\s"'`$]+|/home/[^/\s"'`$]+)/[^\s"'`$(){}*;|&<>]+""")
_RUNTIME_ONLY = (".log", ".pid", ".lock", ".sock", ".tmp", ".stamp")


def _referenced_paths(plist_dir, home):
    """Absolute paths that the service definitions (and the scripts they start) depend on.

    Read from the launchd plists themselves, so the list follows whatever is installed instead of a
    hand-kept one: program arguments, working directory, and the paths those scripts name."""
    import plistlib
    found = {}
    for plist in sorted(plist_dir.glob("com.evolving-profile.*.plist")):
        try:
            data = plistlib.loads(plist.read_bytes())
        except Exception as exc:
            blind(f"service definition {plist.name}", exc)
            continue
        refs = [str(a) for a in data.get("ProgramArguments", [])] + [str(data.get("WorkingDirectory") or "")]
        refs += [str(v) for v in (data.get("EnvironmentVariables") or {}).values()]
        for arg in list(refs):
            candidate = Path(arg).expanduser()
            if candidate.is_file() and candidate.stat().st_size < 512 * 1024:
                try:
                    refs += _PATH_TOKEN.findall(candidate.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    pass
        for ref in refs:
            for token in _PATH_TOKEN.findall(ref) if not ref.startswith("/") else [ref]:
                path = str(Path(token.rstrip(".,:)'\"")).expanduser())
                if not path.startswith(str(home)) or path.endswith(_RUNTIME_ONLY) or "/logs/" in path:
                    continue
                found.setdefault(path, set()).add(plist.name)
    return found


def _knowledge_paths(home):
    """Knowledge-repo paths from the knowledge-plane config; unreadable config means no extra paths."""
    try:
        cfg = json.loads((home / ".evolving-profile" / "knowledge-plane" / "config.json").read_text(encoding="utf-8"))
        return {str(Path(m["path"]).expanduser()): {"knowledge-plane"}
                for m in cfg.get("mounts", []) if isinstance(m, dict) and m.get("path")}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        blind("knowledge-base folders to protect", exc)
        return {}


def _ep7_paths(home):
    """EP 7.0 state that must not disappear (evaluation bank and results, turn traces, model tiers, ledgers...).

    The list lives in ep7_state_paths.py next to this script so backup, retention and this check agree. A
    missing module only drops the extra paths; it must not stop the health run."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import ep7_state_paths
    except Exception as exc:
        blind("EP state files to protect", exc)
        return {}
    base = Path(home) / ".evolving-profile"
    return {str(base / rel): {"ep7-state"} for rel in ep7_state_paths.PROTECTED}


def check_protected_paths(plist_dir=None, manifest=None, home=None):
    """A path our own services depend on must not disappear.

    On 2026-12-11 a disk clean-up removed the folder the API and worker were started from; the processes
    kept running from memory, so nothing looked wrong until they were restarted. This remembers every
    referenced path that existed once (state/protected-paths.json, which clean-up tools and agents can read
    as a do-not-delete list) and goes critical when one of them is gone while the services still name it."""
    home = Path(home or os.path.expanduser("~"))
    plist_dir = Path(plist_dir or home / "Library" / "LaunchAgents")
    manifest = Path(manifest or home / ".evolving-profile" / "state" / "protected-paths.json")
    referenced = _referenced_paths(plist_dir, home)
    for path, owners in _knowledge_paths(home).items():
        referenced.setdefault(path, set()).update(owners)
    for path, owners in _ep7_paths(home).items():
        referenced.setdefault(path, set()).update(owners)
    try:
        known = json.loads(manifest.read_text(encoding="utf-8")).get("paths", {})
    except FileNotFoundError:
        known = {}  # first run. A damaged list raises: writing a new one would forget every path that is already gone
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    paths, missing = {}, []
    for path, owners in sorted(referenced.items()):
        exists = os.path.exists(path)
        if exists:
            paths[path] = {"first_seen": known.get(path, {}).get("first_seen", now), "last_seen": now,
                           "referenced_by": sorted(owners)}
        elif path in known:
            paths[path] = {**known[path], "referenced_by": sorted(owners)}
            missing.append((path, sorted(owners)))
    write_atomic(manifest, json.dumps({"updated": now, "note": "Paths the Evolving Profile services depend on. Do not delete.",
                                       "paths": paths}, ensure_ascii=False, indent=2, sort_keys=True), mode=0o644)
    alerts = []
    for path, owners in missing[:10]:
        alerts.append(alert("protected_paths:missing", "critical",
                            f"{path} existed before and is gone, but {', '.join(owners)} still depends on it; "
                            "restore it before those services restart"))
    return result(worst(alerts), alerts, tracked=len(paths), missing=[p for p, _ in missing][:10])


# ---------------------------------------------------------------- injection probe (PRD C7)
PROBE_STATE = EP / "state" / "injection-probe.json"
PROBE_MIN_STALE_SECONDS = 15 * 60


def check_injection_probe(state_path=None, now=None):
    """Silent-failure alarm for the injection chain.

    ep-injection-probe.py runs on its own timer, drives the real hook entry with a synthetic prompt (no model)
    and writes its verdict to state/injection-probe.json. This check turns that verdict into the usual alerts, so
    de-duplication and the 6-hour re-notify come from the existing machinery. A missing file means the probe is
    not installed yet (ok); a file that stopped being refreshed means the probe itself died (critical)."""
    path = Path(state_path or PROBE_STATE)
    now = now or now_utc()
    if not path.exists():
        return result("ok", [], present=False, note="injection probe not installed or never ran")
    data = json.loads(path.read_text(encoding="utf-8"))
    alerts = []
    ts = parse_ts(data.get("generated_at"))
    interval = float(data.get("interval_seconds") or 300)
    limit = max(3 * interval, PROBE_MIN_STALE_SECONDS)
    age = (now - ts).total_seconds() if ts else None
    if age is None or age > limit:
        alerts.append(alert("injection_probe:stale", "critical",
                            f"injection probe has not reported for {round(age / 60) if age else '?'} min "
                            f"(expected every {round(interval / 60, 1)} min); the probe or its timer is not running"))
    if data.get("status") == "failed":
        failed = data.get("failed_steps") or ["unknown"]
        detail = "; ".join(f"{n}: {str((data.get('steps') or {}).get(n, {}).get('detail') or '')[:100]}" for n in failed[:3])
        for name in failed:
            alerts.append(alert(f"injection_probe:failed:{name}", "critical",
                                f"injection chain check '{name}' failed ({data.get('consecutive_failures', 1)} in a row since "
                                f"{data.get('first_failed_at')}): {detail}"))
    return result(worst(alerts), alerts, probe_status=data.get("status"), generated_at=data.get("generated_at"),
                  age_seconds=round(age) if age is not None else None, failed_steps=data.get("failed_steps"),
                  consecutive_failures=data.get("consecutive_failures"), last_ok_at=data.get("last_ok_at"))


# ---------------------------------------------------------------- sealed eval exposure (WP-814)
SEALED_LEDGER = EP / "eval" / "memory-golden" / "sealed-ledger.jsonl"


def check_sealed_eval(ledger_path=None):
    """Sealed-set exposure ledger: every `memory-eval.py run --group sealed` appends one row. Once the current batch
    has been used `limit` times (default 12, recorded on each row) the scores leak too much and the batch should be
    replaced; this check turns that into a warn alert so the usual notification channel reminds the user. A missing
    ledger means the sealed set was never run (ok). Only counts are reported, never questions."""
    path = Path(ledger_path or SEALED_LEDGER)
    if not path.exists():
        return result("ok", [], present=False)
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("batch"):
            rows.append(row)
    if not rows:
        return result("ok", [], present=True, used=0)
    batch = rows[-1]["batch"]
    used = sum(1 for r in rows if r.get("batch") == batch)
    try:
        cap = int(rows[-1].get("limit") or 12)
    except (TypeError, ValueError):
        cap = 12
    alerts = []
    if used >= cap:
        alerts.append(alert("sealed_eval:retire_due", "warn",
                            f"这批封印题该换了：{batch} 已用 {used} 次（上限 {cap}）"
                            + ("，之后的结果已标为已过期批次" if used > cap else "")))
    return result(worst(alerts), alerts, present=True, batch=batch, used=used, limit=cap, remaining=max(0, cap - used))


# ---------------------------------------------------------------- background jobs, memory, latency, capture
V6_STATE_DB = EP / "state" / "v6-scheduler.sqlite3"
HOST_CAPTURE_REPORT = EP / "state" / "host-capture-check.json"
API_LOG, WORKER_LOG = EP / "logs" / "api-shadow.log", EP / "logs" / "worker.log"
JOB_FAILURES = JOB_PARTIALS = 3
JOB_OVERDUE_PERIODS, JOB_OVERDUE_MIN_S = 3, 2 * 3600
SWAP_PCT, SWAP_CLEAR_PCT = 90, 80   # once raised, the alert stays until swap is clearly lower, so it does not flap
SWAP_MIN_BYTES, MEMORY_RUNS = 4 * 1024 ** 3, 3   # macOS grows swap on demand: a small full swap is normal
RERANK_MIN_ATTEMPTS, RERANK_SKIP_RATE, RERANK_RUNS = 20, 0.5, 2
LOOP_BLOCKED_PER_HOUR = 20
API_LOG_SILENT_S = 90 * 60
CAPTURE_GAP_S = 2 * 3600
CAPTURE_WINDOW_DAYS = 7
MIN_RUN_SPACING_S = 300            # a manual run right after a scheduled one is not another "run in a row"
# Newest native transcript per ledger host; same files as events/replay.py reads.
_DOUBAO = "Library/Application Support/{}/agent_mode/workspace/.sessions/*/agents/*/system/trajectory.jsonl"
CAPTURE_SOURCES = {
    "codex": (".codex/sessions/**/*.jsonl", ".codex/sessions/**/*.jsonl.zst"),
    "claude-code": (".claude/projects/*/*.jsonl",),
    "trae": (".evolving-profile/trae/raw/*.jsonl",),
    "antigravity": (".gemini/antigravity/brain/*/.system_generated/logs/transcript_full.jsonl",
                    ".gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl"),
    "workbuddy": (".workbuddy/projects/**/*.jsonl",),
    "doubao": (_DOUBAO.format("Doubao/Default/.doubao"), _DOUBAO.format("DoubaoWork/Default/.doubaowork")),
}


def runs_in_a_row(previous, check, bad, now=None):
    """How many health runs in a row found `bad`, counting this one (kept in the check's own details)."""
    if not bad:
        return 0
    before = int((((previous.get("checks") or {}).get(check) or {}).get("details") or {}).get("runs_in_a_row") or 0)
    at = parse_ts(previous.get("generated_at"))
    if before and at and ((now or now_utc()) - at).total_seconds() < MIN_RUN_SPACING_S:
        return before
    return before + 1


def _read_job_state(path, query="select * from job_state order by name"):
    """Rows of the scheduler's state file. With no other connection open there is no WAL file, a read-only open then fails or
    leaves side files behind; the database is complete on its own and `immutable` reads it as it is."""
    in_use = path.with_name(path.name + "-wal").exists()
    conn = sqlite3.connect(f"{path.as_uri()}?{'mode=ro' if in_use else 'immutable=1'}", uri=True, timeout=5)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(query)]
    finally:
        conn.close()


def check_v6_jobs(path=None, now=None):
    path, now = Path(path or V6_STATE_DB), now or time.time()
    if not path.exists():
        return result("ok", [], present=False)
    alerts, overdue, running = [], [], 0
    for row in _read_job_state(path):
        name = row["name"]
        # interval_seconds: written by the daemon at start-up, 0 for a job it no longer runs. Older
        # state files have no such column; there the last scheduled gap stands in for it.
        interval = row.get("interval_seconds")
        if interval is None:
            interval = max(0.0, row["next_due_at"] - row["last_run_at"]) if row["last_run_at"] else 0.0
        elif not interval:
            continue
        running += 1
        failures, partials = row["consecutive_failures"], row.get("consecutive_partials") or 0
        try:
            summary = json.loads(row["last_summary_json"] or "{}")
        except ValueError:
            summary = {}
        if failures >= JOB_FAILURES:
            alerts.append(alert(f"v6_jobs:failing:{name}", "warn", f"background job {name} failed {failures} times in a row "
                                f"({summary.get('error')}: {str(summary.get('detail') or '')[:100]})"))
        elif partials >= JOB_PARTIALS:
            alerts.append(alert(f"v6_jobs:partial:{name}", "warn", f"background job {name} only partly succeeded {partials} times "
                                f"in a row ({str(summary.get('errors') or summary.get('output') or '')[:120]})"))
        if name == "injection-delivery":
            states = (summary.get("output") or {}).get("states") or {}
            lost = (states.get("被截") or 0) + (states.get("未到") or 0)
            if lost:
                alerts.append(alert("v6_jobs:injection_lost", "warn", f"{lost} of {(summary.get('output') or {}).get('expected')} "
                                    "prompt injections in 24h were cut or never arrived in the conversation"))
        limit = max(JOB_OVERDUE_PERIODS * interval, JOB_OVERDUE_MIN_S)
        if row["last_run_at"] and now - row["last_run_at"] > limit:
            overdue.append((name, round((now - row["last_run_at"]) / 3600, 1)))
    if running and len(overdue) > running / 2:
        alerts.append(alert("v6_jobs:scheduler_stopped", "critical", f"{len(overdue)} of {running} background jobs stopped running "
                            f"(last seen {min(h for _, h in overdue)} h ago); the v6 daemon is probably down"))
    else:
        for name, hours in overdue:
            alerts.append(alert(f"v6_jobs:overdue:{name}", "warn", f"background job {name} last ran {hours} h ago"))
    return result(worst(alerts), alerts, jobs=running, overdue=overdue)


def _sysctl(name):
    p = subprocess.run(["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True, timeout=10)
    return p.stdout.strip() if p.returncode == 0 else ""


def check_memory_pressure(previous, read=_sysctl):
    if sys.platform != "darwin" and read is _sysctl:
        return result("ok", [], present=False)
    level = read("kern.memorystatus_vm_pressure_level")          # 1 normal, 2 warning, 4 critical
    units = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}
    swap = {k: float(v) * units[u] for k, v, u in re.findall(r"(total|used) = ([\d.]+)([KMG])", read("vm.swapusage"))}
    total, used = swap.get("total", 0), swap.get("used", 0)
    pct = round(100 * used / total, 1) if total else 0.0
    details = ((previous.get("checks") or {}).get("memory_pressure") or {}).get("details") or {}
    limit = SWAP_CLEAR_PCT if (details.get("runs_in_a_row") or 0) >= MEMORY_RUNS else SWAP_PCT
    critical, swap_full = level == "4", total >= SWAP_MIN_BYTES and pct > limit
    runs = runs_in_a_row(previous, "memory_pressure", critical or swap_full)
    alerts = []
    if runs >= MEMORY_RUNS:
        alerts.append(alert("memory:pressure", "critical" if critical else "warn",
                            f"memory is short for {runs} checks in a row: swap {fmt_bytes(used)} of {fmt_bytes(total)} ({pct:.0f}%), "
                            f"pressure level {'critical' if critical else level or '?'}; recall and hooks get slow"))
    return result(worst(alerts), alerts, pressure_level=level, swap_used_bytes=int(used), swap_total_bytes=int(total),
                  swap_used_pct=pct, runs_in_a_row=runs)


_LOG_TIME = re.compile(rb"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d{3} ", re.M)


def recent_log_lines(path, needle, hours=1, now=None, max_bytes=64 * 1024 * 1024):
    """Lines of a service log (local time stamps) from the last `hours` that contain `needle`."""
    path = Path(path)
    if not path.exists():
        return []
    since = dt.datetime.fromtimestamp((now or time.time()) - hours * 3600).strftime("%Y-%m-%d %H:%M:%S").encode()
    size, span = path.stat().st_size, 2 * 1024 * 1024
    with path.open("rb") as fh:
        while True:
            fh.seek(max(0, size - span))
            data = fh.read(span)
            first = _LOG_TIME.search(data)
            if span >= min(size, max_bytes) or (first and first.group(1) < since):
                break
            span *= 2
    out = []
    for line in data.split(b"\n"):
        if needle in line:
            stamp = _LOG_TIME.match(line)
            if stamp and stamp.group(1) >= since:
                out.append(line.decode("utf-8", "replace"))
    return out


def check_rerank(previous, log=None, now=None):
    """Skipped head reranks do not fail a recall, they only make its order worse, so nobody notices."""
    skipped, attempts = {}, 0
    for line in recent_log_lines(log or API_LOG, b"head rerank outcome=", now=now):
        attempts += 1
        m = re.search(r"outcome=skipped reason=(\w+)", line)
        if m:
            skipped[m.group(1)] = skipped.get(m.group(1), 0) + 1
    rate = sum(skipped.values()) / attempts if attempts else 0.0
    runs = runs_in_a_row(previous, "rerank", attempts >= RERANK_MIN_ATTEMPTS and rate > RERANK_SKIP_RATE)
    alerts = []
    if runs >= RERANK_RUNS:
        alerts.append(alert("rerank:skip_rate", "warn", f"{rate:.0%} of {attempts} reranks were skipped in the last hour "
                            f"({', '.join(f'{k} {v}' for k, v in sorted(skipped.items()))}); recall order is worse"))
    return result(worst(alerts), alerts, attempts_1h=attempts, skipped_1h=skipped, skip_rate=round(rate, 3), runs_in_a_row=runs)


def check_event_loop(logs=None, now=None):
    counts = {name: len(recent_log_lines(path, b"EVENT LOOP BLOCKED", now=now))
              for name, path in (logs or {"api": API_LOG, "worker": WORKER_LOG}).items()}
    alerts = [alert(f"event_loop:blocked:{name}", "warn", f"the {name} event loop was blocked {n} times in the last hour; "
                    "requests stall meanwhile")
              for name, n in counts.items() if n >= LOOP_BLOCKED_PER_HOUR]
    return result(worst(alerts), alerts, blocked_1h=counts)


RECALL_MIN = 20                    # hook recalls with enough candidates in 24 h before the share means anything
RECALL_MIN_CANDIDATES = 10         # a handful of weak candidates may rightly all be refused
RECALL_EMPTY_RATE = 0.2
LANE_FAILURES_PER_DAY = 5
CONTROLLER_LOG = API_LOG.with_name("query-controller-shadow.log")


def check_recall_yield(rows=None, log=None, now=None):
    """A gate that refuses everything looks like a successful recall with nothing to say: status 200, no error.
    31% of the hook recalls ended that way for weeks."""
    if rows is None:
        rows = tail_rows_since(AUDIT / "query-controller.jsonl", now_utc() - dt.timedelta(hours=24))
    seen = empty = 0
    for r in rows:
        found = (r.get("relevance_admission") or {}).get("candidate_count") or 0
        if r.get("client") == "codex-hook" and r.get("prompt_origin") == "user_direct" and found >= RECALL_MIN_CANDIDATES:
            seen += 1
            empty += not r.get("result_count")
    rate = empty / seen if seen else 0.0
    lanes = {}
    for line in recent_log_lines(log or CONTROLLER_LOG, b"optional recall lane", hours=24, now=now):
        name = line.split("optional recall lane ", 1)[1].split(" ", 1)[0]
        lanes[name] = lanes.get(name, 0) + 1
    alerts = []
    if seen >= RECALL_MIN and rate > RECALL_EMPTY_RATE:
        alerts.append(alert("recall_yield:empty", "warn", f"{empty} of {seen} automatic recalls in 24 h found candidates and "
                            "returned none; look at the admission gate, not at the search"))
    alerts += [alert(f"recall_yield:lane:{name}", "warn", f"the optional recall lane {name} failed {n} times in 24 h; "
                     "recalls succeed without its results") for name, n in sorted(lanes.items()) if n >= LANE_FAILURES_PER_DAY]
    return result(worst(alerts), alerts, recalls_24h=seen, empty_24h=empty, empty_rate=round(rate, 3), lane_failures_24h=lanes)


TEMP_GB_PER_DAY, WAL_GB_PER_DAY = 40, 60  # 2026-12 measured 110 GB of temporary files a day before the fix
WRITE_SPAN_H = 6                          # shorter spans turn one nightly job into a daily rate


def check_database_writes(env, previous, counters=None, now=None):
    now = now or time.time()
    if counters is None:
        counters = sql_json(env, "select temp_bytes::float8 temp, (pg_current_wal_lsn() - '0/0'::pg_lsn)::float8 wal "
                                 "from pg_stat_database where datname = current_database()")[0]
    samples = ((previous.get("checks") or {}).get("database_writes") or {}).get("details", {}).get("samples") or []
    samples = [s for s in samples if now - s["ts"] <= 25 * 3600]
    if samples and any(counters[k] < samples[-1][k] for k in ("temp", "wal")):
        samples = []  # statistics were reset or the server replaced
    alerts, per_day = [], {}
    if samples and now - samples[0]["ts"] >= WRITE_SPAN_H * 3600:
        days = (now - samples[0]["ts"]) / 86400
        per_day = {k: round((counters[k] - samples[0][k]) / 1e9 / days, 1) for k in ("temp", "wal")}
        for key, limit, what in (("temp", TEMP_GB_PER_DAY, "temporary files"), ("wal", WAL_GB_PER_DAY, "write-ahead log")):
            if per_day[key] > limit:
                alerts.append(alert(f"database_writes:{key}", "warn", f"PostgreSQL writes {per_day[key]} GB of {what} a day "
                                    f"(limit {limit}): some query spills to disk or some table is rewritten too often"))
    if not samples or now - samples[-1]["ts"] >= 3600:
        samples.append({"ts": round(now), **counters})
    return result(worst(alerts), alerts, gb_per_day=per_day, samples=samples)


QUIET_PER_DAY = 5


def check_quiet_failures(path=None, now=None):
    """Steps of recall, injection and capture that failed and were survived (host-adapter/lib/quiet_failures.py)."""
    path = Path(path or AUDIT / "quiet-failures.jsonl")
    since = dt.datetime.fromtimestamp((now or time.time()) - 24 * 3600, dt.timezone.utc)
    places = {}
    for r in tail_rows_since(path, since, max_bytes=2 * 1024 * 1024):
        if not r.get("synthetic"):
            p = places.setdefault(str(r.get("where")), {"count": 0, "last": f"{r.get('error')} at {r.get('raised_at')}"})
            p["count"] += 1
    alerts = [alert(f"quiet_failures:{where}", "warn", f"{where} failed {p['count']} times in 24 h and was skipped each time ({p['last']})")
              for where, p in sorted(places.items()) if p["count"] >= QUIET_PER_DAY]
    return result(worst(alerts), alerts, places=places)


NEVER_MIN, NEVER_DAYS, NEVER_SPAN_H = 15, 3, 24


def check_never_succeeds(path=None, usage=None, now=None):
    """Something that was tried again and again for days and did not work once. Each single failure falls back quietly
    and returns normally, so only the count over days shows it. Two sources: optional steps that report their outcome
    (host-adapter/lib/feature_outcomes.py) and every caller of a model outside the API (its usage log)."""
    now = now or time.time()
    since = dt.datetime.fromtimestamp(now - NEVER_DAYS * 86400, dt.timezone.utc)
    seen = {}

    def add(name, at, ok, reason):
        f = seen.setdefault(name, {"tries": 0, "ok": 0, "first": at, "last": at, "reasons": {}})
        f["tries"] += 1
        f["ok"] += bool(ok)
        f["first"], f["last"] = min(f["first"], at), max(f["last"], at)
        if not ok:
            f["reasons"][reason] = f["reasons"].get(reason, 0) + 1

    for r in tail_rows_since(Path(path or AUDIT / "feature-outcomes.jsonl"), since, max_bytes=2 * 1024 * 1024):
        if not r.get("synthetic") and r.get("feature") and parse_ts(r.get("at")):
            add(str(r["feature"]), parse_ts(r["at"]).timestamp(), r.get("ok"), str(r.get("reason") or "no reason given"))
    for r in tail_rows_since(Path(usage or EP / "state" / "offledger-llm-usage.jsonl"), since, max_bytes=8 * 1024 * 1024):
        if r.get("caller") and parse_ts(r.get("at")):
            add(f"model calls of {r['caller']}", parse_ts(r["at"]).timestamp(), r.get("status") == "ok", "call failed")
    alerts = []
    for name, f in sorted(seen.items()):
        if f["tries"] >= NEVER_MIN and not f["ok"] and f["last"] - f["first"] >= NEVER_SPAN_H * 3600:
            why = max(f["reasons"], key=f["reasons"].get)
            alerts.append(alert(f"never_succeeds:{name}", "warn", f"{name}: tried {f['tries']} times in {NEVER_DAYS} days and "
                                f"never succeeded ({why}); something else silently stands in for it"))
    return result(worst(alerts), alerts, tried={n: [f["ok"], f["tries"]] for n, f in sorted(seen.items())})


# ---------------------------------------------------------------- did it achieve anything?
EVIDENCE_STATE = EP / "state" / "effect-evidence.json"
EVIDENCE_DAYS = 60
DRY_CHANCE = 0.02                  # a dry spell counts when the step's own record makes it this unlikely
DRY_MIN_TRIES = 15                 # a step that never produced anything: tries before that means something
MECHANISM_TRIAL_DAYS = 7           # they act on the rare turn that needs them
STARTED_DAYS = 14                  # a mechanism somebody switched on should have acted once by then
EVENT_LOGS = {                     # steps whose own log already says what came in and what came of it: (seen, made)
    "proactive_four_tier": ("proactive/decisions.jsonl", lambda r: (1, r.get("n_candidates") or 0)),
    "recall canary v2": ("audit/ham-canary-shadow.jsonl", lambda r: (r.get("v1_result_count") or 0, r.get("v2_evidence_count") or 0)),
}
SUPERSESSION_RE = re.compile(r"\[SUPERSESSION\].* examined=(\d+) .*?superseded=(\d+)")
# What a table should hold, counted from another table: a job that covers a tenth of its input is not "empty".
COVERAGE = {"files in the artifact index": """
    select count(*) seen, count(*) filter (where exists (select 1 from ep_events.artifacts x where x.file_path = f.path)) made
    from (select distinct a.path from ep_events.ledger_artifacts a join ep_events.work_ledger w using (host, session_id, turn_seq)
          where not coalesce(w.is_automated, false) and w.started_at < now() - interval '3 hours'
            and a.path ~ '^/(Users|home|Volumes)/' and a.path ~* '\\.(pdf|docx?|pptx?|xlsx?|md|csv|html)$'
            and a.path !~* '(/\\.git/|/node_modules/|/__pycache__/|/\\.venv|/\\.system_generated/|/Library/Caches/|/\\.cache/|/tmp/|/\\.next/|/site-packages/|\\.bak)') f"""}
COVERAGE_MIN, COVERAGE_SHARE = 20, 0.5


def dry_spell(days, interval=0.0, trial_days=3):
    """How long a step has had input and produced nothing, or None while that is still plausible.

    `days`: {day: {"tries": runs with input and no result, "results": runs with one, "seen": input of the dry runs,
    "first": .., "last": ..}}, times in epoch seconds. The limit is the step's own record: one that delivers every day is
    suspicious after two dry days, one that delivers every fifth day after three weeks."""
    good = [d for d, v in days.items() if v["results"]]
    after = max(good) if good else ""
    dry = {d: v for d, v in days.items() if d > after and v["tries"]}
    if not dry:
        return None
    first, last = min(v["first"] for v in dry.values()), max(v["last"] for v in dry.values())
    tries = sum(v["tries"] for v in dry.values())
    if len(dry) < 2 or last - first < 20 * 3600:
        return None
    if good:
        active = sum(1 for d, v in days.items() if d <= after and (v["tries"] or v["results"]))
        usual = (len(good) + 1) / (active + 2)  # one good day proves little
        if (1 - usual) ** len(dry) > DRY_CHANCE:
            return None
    elif len(dry) < trial_days or tries < (3 if interval >= 6 * 86400 else 5 if interval >= 86400 / 2 else DRY_MIN_TRIES):
        return None  # never produced anything yet: a new step gets some days
    return {"tries": tries, "seen": sum(v["seen"] for v in dry.values()), "days": len(dry), "last_result_day": after or None,
            "since": min(dry)}


def _day_cell():
    return {"tries": 0, "results": 0, "seen": 0, "made": 0, "first": None, "last": None}


def add_try(days, at, seen, made):
    """One run with input: at (epoch seconds), how much came in, how much came out."""
    v = days.setdefault(dt.datetime.fromtimestamp(at, dt.timezone.utc).date().isoformat(), _day_cell())
    v["results" if made else "tries"] += 1
    v["seen"] += 0 if made else int(seen or 0)
    v["made"] += int(made or 0)
    v["first"], v["last"] = min(v["first"] or at, at), max(v["last"] or at, at)


def _step_events(since, now):
    """{step: {day: cell}} of everything outside the scheduler that leaves a record of trying."""
    steps = {}
    start = dt.datetime.fromtimestamp(since, dt.timezone.utc)

    def add(name, at, seen, made):
        t = parse_ts(at)
        if t and seen:
            add_try(steps.setdefault(name, {}), t.timestamp(), seen, made)

    for r in tail_rows_since(AUDIT / "feature-outcomes.jsonl", start, max_bytes=2 * 1024 * 1024):
        if not r.get("synthetic") and r.get("feature"):
            add(str(r["feature"]), r.get("at"), 1, bool(r.get("ok")))
    for r in tail_rows_since(EP / "state" / "offledger-llm-usage.jsonl", start, max_bytes=8 * 1024 * 1024):
        if r.get("caller"):
            add(f"model calls of {r['caller']}", r.get("at"), 1, r.get("status") == "ok")
    for name, (path, read) in EVENT_LOGS.items():
        for r in tail_rows_since(EP / path, start, max_bytes=8 * 1024 * 1024):
            add(name, r.get("at"), *read(r))
    for line in recent_log_lines(EP / "logs" / "worker.log", b"[SUPERSESSION]", hours=(now - since) / 3600, now=now):
        m = SUPERSESSION_RE.search(line)
        if m:
            local = dt.datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").astimezone()
            add("online supersession", local.isoformat(), int(m[1]), int(m[2]))
    return steps


def _mechanism_events(registry, since):
    """({mechanism: {day: cell}}, first day with a record). Only fires that say whether they changed anything count, and
    only for mechanisms meant to change something: a limit or a data rule that never had to act is doing its job."""
    root, steps, days_on_file = AUDIT / "mechanism-fires", {}, sorted(p.stem for p in (AUDIT / "mechanism-fires").glob("????-??-??.jsonl"))
    fired = set()
    useful = {m["id"] for m in registry if m.get("kind") in ("product_feature", "model_workaround") and not (m.get("evidence") or {}).get("zero_ok")}
    first_day = dt.datetime.fromtimestamp(since).date().isoformat()
    for day in days_on_file:
        for row in _jsonl(root / f"{day}.jsonl"):
            t = parse_ts(row.get("at"))
            if row.get("synthetic") or t is None:
                continue
            cells = row.get("fires") or {row.get("id"): [row.get("changed_output") is True, row.get("changed_output") is False, 0]}
            for mid, (changed, same, _unknown) in cells.items():
                fired.add(mid)
                if day < first_day or mid not in useful or not (changed or same):
                    continue
                cell = steps.setdefault(f"mechanism {mid}", {}).setdefault(day, _day_cell())
                at = t.timestamp()
                cell["results"] += int(changed)
                cell["tries"] += int(same)
                cell["seen"] += int(same)
                cell["first"], cell["last"] = min(cell["first"] or at, at), max(cell["last"] or at, at)
    return steps, fired, days_on_file[0] if days_on_file else None


def _jsonl(path):
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def _switched_on(registry):
    """Mechanisms with a record point that somebody turned on in EP's own switch file."""
    try:
        text = (EP / "config" / "switches.env").read_text(encoding="utf-8")
    except FileNotFoundError:
        return set()
    on = {k.strip() for k, _, v in (line.partition("=") for line in text.splitlines() if not line.lstrip().startswith("#"))
          if v.strip().lower() not in ("", "0", "off", "false", "no")}
    return {m["id"] for m in registry if (m.get("fire_point") or {}).get("wired") and (m.get("switch") or {}).get("key") in on}


def _job_history(path):
    """({job: {"days", "idle", "unclear", "not_run", "interval", "facts", "registered_at"}}) from the scheduler's own counts."""
    jobs = {}
    for row in _read_job_state(path):
        if row.get("interval_seconds") and row.get("registered_at"):
            jobs[row["name"]] = {"days": {}, "interval": row["interval_seconds"], "registered_at": row["registered_at"],
                                 "last_run_at": row["last_run_at"], "facts": json.loads(row.get("evidence_json") or "{}"),
                                 "runs": {}, "worked_at": 0}
    if not jobs:
        return {}  # a scheduler from before it kept these counts
    for row in _read_job_state(path, "select * from job_runs"):
        job = jobs.get(row["name"])
        if job is None:
            continue
        job["runs"][row["outcome"]] = job["runs"].get(row["outcome"], 0) + row["runs"]
        if row["outcome"] in ("result", "nothing", "unclear", "failed"):
            job["worked_at"] = max(job["worked_at"], row["last_at"])
        if row["outcome"] in ("result", "nothing", "unclear"):
            cell = job["days"].setdefault(row["day"], _day_cell())
            cell["results" if row["outcome"] == "result" else "tries"] += row["runs"]
            cell["seen"] += row["seen"] if row["outcome"] == "nothing" else 0
            cell["first"], cell["last"] = min(cell["first"] or row["first_at"], row["first_at"]), max(cell["last"] or 0, row["last_at"])
    return jobs


def judge_jobs(jobs, now):
    """(dry, idle, unclear): jobs with input and no result, jobs that never got to work, jobs that cannot be judged."""
    dry, idle, unclear = {}, {}, {}
    for name, job in jobs.items():
        age, due, runs = now - job["registered_at"], job["facts"].get("due_days") or 0, job["runs"]
        if not job["last_run_at"]:
            if age > max(3 * job["interval"], 86400):
                idle[name] = f"registered {age / 86400:.0f} days ago and never started"
            continue
        if due and age > 2 * due * 86400 and now - job["worked_at"] > 2 * due * 86400:
            idle[name] = f"should work every {due:g} days and only reported that there was nothing to do"
        elif set(runs) == {"not_run"} and runs["not_run"] >= 5 and age > 3 * 86400:
            idle[name] = f"started {runs['not_run']} times and declined every time"
        had_result = any(v["results"] for v in job["days"].values())
        if job["facts"].get("unclear"):
            unclear[name] = job["facts"]["unclear"]
        elif not had_result and runs.get("unclear") and not runs.get("nothing"):
            unclear[name] = "its output does not say how much came in"
        else:
            spell = dry_spell(job["days"], job["interval"])
            if spell:
                dry[name] = spell
    return dry, idle, unclear


def merge_history(stored, fresh, now):
    """Yesterday's file may have been rotated away since: a day keeps the fullest count ever seen of it."""
    oldest = (dt.datetime.fromtimestamp(now, dt.timezone.utc) - dt.timedelta(days=EVIDENCE_DAYS)).date().isoformat()
    merged = {name: {d: v for d, v in days.items() if d >= oldest} for name, days in stored.items()}
    for name, days in fresh.items():
        kept = merged.setdefault(name, {})
        for day, cell in days.items():
            if day >= oldest and (day not in kept or cell["tries"] + cell["results"] >= kept[day]["tries"] + kept[day]["results"]):
                kept[day] = cell
    return {name: days for name, days in merged.items() if days}


def check_effect_evidence(env=None, already=(), state=None, jobs_db=None, registry_path=None, now=None):
    """Steps that run without an error and achieve nothing. One alert for all of them; which ones is in the details.

    v6_jobs sees jobs that fail and never_succeeds sees steps that fail; this sees the ones that say "ok"."""
    now, state, jobs_db = now or time.time(), Path(state or EVIDENCE_STATE), Path(jobs_db or V6_STATE_DB)
    try:
        doc = json.loads(state.read_text(encoding="utf-8"))
    except FileNotFoundError:
        doc = {}
    registry_path = Path(registry_path or EP / "runtime" / "config" / "mechanism-registry.json")
    registry = json.loads(registry_path.read_text(encoding="utf-8"))["mechanisms"] if registry_path.is_file() else []
    # The first run reads what the logs still hold, later ones the last day and a bit.
    since = max(now - 14 * 86400, (doc.get("read_at") or 0) - 26 * 3600)
    mechanisms, fired, first_fire = _mechanism_events(registry, since)
    steps = merge_history(doc.get("steps") or {}, {**_step_events(since, now), **mechanisms}, now)
    write_atomic(state, json.dumps({"schema": "ep.effect-evidence.v1", "read_at": now, "steps": steps}, separators=(",", ":")) + "\n")

    jobs = _job_history(jobs_db) if jobs_db.exists() else {}
    dry, idle, unclear = judge_jobs(jobs, now)
    for name, days in steps.items():
        spell = dry_spell(days, trial_days=MECHANISM_TRIAL_DAYS if name.startswith("mechanism ") else 3)
        # One that stopped trying is history, and one that never_succeeds reports needs no second mention.
        if spell and name not in already and now - max(v["last"] for v in days.values()) < 3 * 86400:
            dry[name] = spell
    if first_fire and now - dt.datetime.fromisoformat(first_fire).timestamp() > STARTED_DAYS * 86400:
        idle.update({f"mechanism {mid}": "switched on in switches.env and never acted" for mid in sorted(_switched_on(registry) - fired - set(steps))})
    coverage = {}
    for name, query in COVERAGE.items() if env else ():
        try:
            row = sql_json(env, query)[0]
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
            blind(f"share of {name}", exc)
            continue
        coverage[name] = [row["made"], row["seen"]]
        if row["seen"] >= COVERAGE_MIN and row["made"] < COVERAGE_SHARE * row["seen"]:
            dry[name] = {"tries": row["seen"], "seen": row["seen"], "covered": row["made"]}
    parts = [f"{n} ({v['covered']} of {v['seen']})" if "covered" in v else f"{n} (0 results in {v['tries']} tries over {v['days']} days)"
             for n, v in sorted(dry.items())] + [f"{n} ({why})" for n, why in sorted(idle.items())]
    alerts = [alert("effect_evidence", "warn", f"{len(parts)} steps run without an error and achieve nothing: "
                    + "; ".join(parts[:4]) + (f"; and {len(parts) - 4} more" if len(parts) > 4 else ""))] if parts else []
    return result(worst(alerts), alerts, no_result=dry, never_ran=idle, cannot_tell=unclear, coverage=coverage,
                  tracked={"jobs": len(jobs), "steps": len(steps)})


KB_FIRST_PLACES_LOST = 3
KB_STALE_DAYS = 3
KB_DEFECT_DAYS = 7


def check_knowledge_base(root=None, now=None):
    """The knowledge base can get worse while every call succeeds; these are the places where that shows. Read-only."""
    root, now = Path(root or EP / "knowledge-plane"), now or time.time()
    if not (root / "config.json").exists():
        return result("ok", [], present=False)

    def age_days(at):
        t = parse_ts(at)
        return (now - t.timestamp()) / 86400 if t else None

    def value(name):
        try:
            return json.loads((root / name).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    alerts, details = [], {}
    golden = root / "golden-results.jsonl"
    runs = [json.loads(line) for line in golden.read_text(encoding="utf-8").splitlines()[-10:] if line.strip()] if golden.exists() else []
    if runs:
        last = runs[-1]
        firsts = [round((r.get("hit_at_1") or 0) * r["cases"]) for r in runs if r.get("cases") == last["cases"]]
        details.update(golden_first=firsts[-1], golden_best_first=max(firsts), golden_age_days=round(age_days(last.get("at")) or 0, 1))
        if max(firsts) - firsts[-1] >= KB_FIRST_PLACES_LOST:
            alerts.append(alert("knowledge_base:golden_fell", "warn", f"{max(firsts) - firsts[-1]} golden questions no longer find "
                                f"their document first ({firsts[-1]} of {last['cases']}, was {max(firsts)})"))
        if details["golden_age_days"] > KB_STALE_DAYS:
            alerts.append(alert("knowledge_base:golden_stale", "warn", f"golden questions last ran {details['golden_age_days']:.0f} "
                                "days ago; the nightly run is not happening"))
    defects = (value("friction-cache.json").get("value") or {}).get("tool_defects") or []
    old = [d for d in defects if (age_days(d.get("at")) or 0) > KB_DEFECT_DAYS]
    details["tool_defects"] = len(defects)
    if old:
        alerts.append(alert("knowledge_base:tool_defects", "warn", f"{len(old)} reproducible tool defects reported over "
                            f"{KB_DEFECT_DAYS} days ago are not fixed: " + ", ".join(str(d.get("id")) for d in old[:5])))
    checked = age_days(value("auto-reflect-state.json").get("last_check_at"))
    if checked is not None and checked > KB_STALE_DAYS:
        alerts.append(alert("knowledge_base:review_stopped", "warn", f"the automatic review last looked {checked:.0f} days ago"))
    return result(worst(alerts), alerts, **details)


SERVICES = {"api": API_URL + "/health",
            "controller": (os.environ.get("EVOLVING_PROFILE_CONTROLLER_URL") or "http://127.0.0.1:12079") + "/health",
            # ratchet: a local address written by the installer, not a switch
            "worker": (os.environ.get("EVOLVING_PROFILE_WORKER_URL") or "http://127.0.0.1:12089") + "/health",
            # ratchet: a local address written by the installer, not a switch
            "scheduler": (os.environ.get("EVOLVING_PROFILE_SCHEDULER_URL") or "http://127.0.0.1:12096") + "/health"}
SERVICE_RUNS = 2                   # one missed answer is a restart or a busy moment


def check_services(previous, services=None, opener=None):
    """Each long-running EP service answers. Without the worker nothing fails, memories just stop arriving."""
    import urllib.request
    open_url = opener or (lambda url: urllib.request.urlopen(url, timeout=8))
    before = ((previous.get("checks") or {}).get("services") or {}).get("details", {}).get("down") or {}
    at = parse_ts(previous.get("generated_at"))
    repeat = bool(at) and (now_utc() - at).total_seconds() < MIN_RUN_SPACING_S
    down, alerts = {}, []
    for name, url in (services or SERVICES).items():
        try:
            with open_url(url) as resp:
                resp.read(1)
            continue
        except Exception as exc:
            runs = before.get(name, 0)
            down[name] = runs if runs and repeat else runs + 1
            if down[name] >= SERVICE_RUNS:
                alerts.append(alert(f"services:down:{name}", "critical", f"EP {name} has not answered for {down[name]} checks "
                                    f"in a row ({type(exc).__name__})"))
    return result(worst(alerts), alerts, down=down)


def check_api_log(log=None, probe=None, now=None):
    """The rerank and event-loop checks read the API log, so a log that stopped makes them pass blindly
    (12-21: a model load left the process writing to /dev/null). The injection probe recalls every few
    minutes, so while the probe reports, a quiet log means a lost one."""
    now = now or time.time()
    log, probe = Path(log or API_LOG), Path(probe or PROBE_STATE)
    if not log.exists() or not probe.exists() or now - probe.stat().st_mtime > API_LOG_SILENT_S:
        return result("ok", [], present=False)
    silent = now - log.stat().st_mtime
    alerts = [alert("api_log:silent", "warn", f"the API answers but has not logged for {silent / 60:.0f} min; restart "
                    "com.evolving-profile.api-shadow")] if silent > API_LOG_SILENT_S else []
    return result(worst(alerts), alerts, silent_minutes=round(silent / 60))


def newest_transcript(home, patterns):
    newest = 0.0
    for pattern in patterns:
        for path in Path(home).glob(pattern):
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                continue
    return newest


def check_host_capture(env, previous, home=None, report=None, latest=None, now=None):
    """Conversations that exist on disk but never reach the event ledger.

    A transcript is always a little newer than the ledger (hourly sync), and after a pause it is newer
    by the whole pause. So a gap only counts once it has been seen for CAPTURE_GAP_S."""
    now = now or time.time()
    alerts, hosts = [], {}
    report = Path(report or HOST_CAPTURE_REPORT)
    if report.exists():
        for row in json.loads(report.read_text(encoding="utf-8")).get("hosts") or []:
            if row.get("status") == "attention":
                found = ", ".join(sorted(row.get("findings") or {})) or "see state/host-capture-check.json"
                alerts.append(alert(f"host_capture:attention:{row.get('host')}", "warn", f"{row.get('host')} is no longer fully "
                                    f"connected to EP: {found}"))
    if latest is None:
        if env is None:
            raise RuntimeError("database unavailable")
        latest = {r["host"]: parse_ts(r["at"]).timestamp() for r in sql_json(
            env, "select host, max(ingested_at) as at from ep_events.events "
                 f"where occurred_at > now()-interval '{CAPTURE_WINDOW_DAYS} days' group by 1")}
    before = ((previous.get("checks") or {}).get("host_capture") or {}).get("details", {}).get("hosts") or {}
    for host, patterns in CAPTURE_SOURCES.items():
        newest = newest_transcript(home or HOME, patterns)
        if now - newest > CAPTURE_WINDOW_DAYS * 86400:
            continue
        ledger = latest.get(host) or now - CAPTURE_WINDOW_DAYS * 86400
        row = {"newest_transcript": int(newest), "ledger_latest": int(ledger)}
        if newest - ledger > CAPTURE_GAP_S:
            row["behind_since"] = (before.get(host) or {}).get("behind_since") or int(now)
            if now - row["behind_since"] >= CAPTURE_GAP_S:
                alerts.append(alert(f"host_capture:behind:{host}", "warn", f"{host} conversations are not reaching the event ledger: "
                                    f"newest file is {(newest - ledger) / 3600:.0f} h newer than the last captured event"))
        hosts[host] = row
    return result(worst(alerts), alerts, hosts=hosts)


# ---------------------------------------------------------------- orchestration
BLIND = []


def blind(what, exc, *, expected=()) -> None:
    """Something this script needs could not be read and it went on with less. Reported at the end of the same run."""
    if not isinstance(exc, expected):
        BLIND.append((what, f"{type(exc).__name__}: {str(exc)[:120]}"))


def check_self():
    seen = dict(BLIND)
    return result("warn" if seen else "ok", [alert(f"health_watch:blind:{what}", "warn", f"the health check could not read the {what} "
                  f"and checked less than usual ({why})") for what, why in sorted(seen.items())])


def check_token_budget(fetch=None):
    """The daily token guard lets calls through when it cannot count, so its blindness has to show up here."""
    try:
        body = fetch() if fetch else json.loads(urllib.request.urlopen(TOKEN_BUDGET_URL, timeout=15).read())
    except (OSError, ValueError) as exc:
        return result("warn", [alert("token_budget:unreadable", "warn", f"the daily token guard does not answer ({type(exc).__name__}), "
                                     "so nothing limits background model calls")])
    alerts = []
    if body.get("incomplete"):
        alerts.append(alert("token_budget:incomplete", "warn", f"today's token count is missing: {', '.join(map(str, body['incomplete']))}; "
                            "the daily limit may be passed unnoticed"))
    return result(worst(alerts), alerts, today_tokens=body.get("today_tokens"), tier=body.get("effective_tier"))


def run_check(name, fn, *args):
    try:
        return fn(*args)
    except Exception as exc:
        msg = f"{type(exc).__name__}: {str(exc)[:160]}"
        return result("warn", [alert(f"{name}:check_error", "warn", f"health check '{name}' itself failed: {msg}")], error=msg)


# What a notification says. Its reader does not read English; the exact message stays in health-alerts.json.
IN_WORDS = {
    "mental_models": "心智模型没有按时刷新", "async_ops": "后台任务有失败", "database_writes": "数据库写入量过大", "stale_adapters": "有程序还在跑旧代码",
    "retention_queue": "对话写入记忆积压", "transcript_fidelity": "有对话没有完整转换", "audit_disk": "运行记录占空间太多",
    "backup": "备份需要留意", "preference_delivery": "有偏好一直没送到", "storage_budget": "存储空间接近上限", "console_assets": "网页打不开或不完整",
    "protected_paths": "EP 依赖的文件缺失", "injection_probe": "自动送记忆的自检没通过", "ops_config": "定时任务或配置有误", "sealed_eval": "封存评测需要留意",
    "v6_jobs": "定时任务连续失败或停了", "memory_pressure": "内存紧张，提问会变慢", "rerank": "相关性排序常被跳过", "host_capture": "有软件的对话没有记录下来",
    "event_loop": "服务出现卡顿", "services": "有服务没有响应", "api_log": "接口日志停止更新", "recall_yield": "自动送记忆有时找到却没送",
    "quiet_failures": "有步骤反复失败被跳过", "never_succeeds": "有功能试了多次从没成功", "effect_evidence": "有步骤在跑但没有结果",
    "knowledge_base": "知识库检索变差或没复查", "token_budget": "用量护栏没有正常工作", "health_watch": "巡检自己有读不到的数据",
}


def in_words(checks, alerts) -> str:
    """The checks behind ``alerts``, worst first, each once and in Chinese."""
    owner = {a["id"]: name for name, check in checks.items() for a in check.get("alerts") or []}
    names = [owner.get(a["id"], a["id"]) for a in sorted(alerts, key=lambda a: -LEVEL[a["level"]])]
    return "；".join(IN_WORDS.get(name, name) for name in dict.fromkeys(names))


def notify(title, message) -> bool:
    """False when macOS did not take the notification; a busy machine must not cost the whole health run."""
    esc = lambda s: s.replace("\\", " ").replace('"', "'")[:230]
    try:
        done = subprocess.run(["osascript", "-e", f'display notification "{esc(message)}" with title "{esc(title)}"'],
                              capture_output=True, timeout=15)
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def rebuild_kit_missing():
    """Stamp of the newest complete backup set that has no rebuild kit although the kit builder was already installed.
    The backup only prints "rebuild kit skipped" and still records success, so nothing else shows it."""
    builder = EP / "bin" / "ep-rebuild-kit.py"
    try:
        root = json.loads((EP / "config" / "backup-settings.json").read_text())["local"]["root"]
        root = Path(str(root).replace("$HOME", str(HOME))).expanduser()
    except Exception as exc:
        blind("backup folder setting", exc, expected=(FileNotFoundError, KeyError))
        root = EP / "backups" / "managed"
    done = max(root.glob("*/evolving-profile-complete-*"), key=lambda p: p.stat().st_mtime, default=None)
    if done is None or not builder.exists() or done.stat().st_mtime < builder.stat().st_mtime:
        return None
    stamp = re.search(r"\d{8}-\d{6}", done.name)
    if not stamp or (done.parent / f"evolving-profile-config-{stamp.group()}.rebuild-kit.enc").exists():
        return None
    return stamp.group()


def unreadable_state(hours=24):
    """State files that existed but could not be parsed in the last day (lib/state_json.py logs them). Writers refuse
    to touch such a file, so what depends on it has stopped being saved until somebody repairs or restores it."""
    names = set()
    try:
        lines = (AUDIT / "state-read-errors.jsonl").read_text(errors="replace").splitlines()[-500:]
    except OSError:
        return []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        at = parse_ts(row.get("at"))
        path = Path(str(row.get("file") or ""))
        if at and (now_utc() - at).total_seconds() < hours * 3600 and path.is_relative_to(EP) and path.exists():
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                names.add(str(path.relative_to(EP)))
    return sorted(names)


def check_backup():
    """The daily local backup (evolving-profile-backup.zsh): its last run must have
    succeeded and a success must be recent. A failed run used to stay silent."""
    receipts = EP / "logs" / "backup-run-receipts.jsonl"
    if not receipts.exists():
        return result("warn", [alert("backup:never_ran", "warn", "no backup run has been recorded")], present=False)
    rows = []
    for line in receipts.read_text(errors="replace").splitlines()[-60:]:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    if not rows:
        return result("warn", [alert("backup:no_receipts", "warn", "backup receipts are unreadable")])
    try:
        interval_days = float(json.loads((EP / "config" / "backup-settings.json").read_text())
                              .get("schedule", {}).get("interval_days") or 1)
    except Exception as exc:
        blind("backup interval setting", exc, expected=(FileNotFoundError,))
        interval_days = 1.0
    last = rows[-1]
    ok = [r for r in rows if r.get("status") == "completed"]
    alerts = []
    if last.get("status") != "completed":
        alerts.append(alert("backup:last_failed", "critical",
                            f"last backup at {last.get('at')} failed: {last.get('code')} (see logs/backup.error.log)"))
    age_h = None
    if ok:
        ts = parse_ts(ok[-1].get("at"))
        age_h = ts and (now_utc() - ts).total_seconds() / 3600
    limit_h = interval_days * 24
    if age_h is None:
        alerts.append(alert("backup:no_success", "critical", "no successful backup in the recorded runs"))
    elif age_h > limit_h * 2.5:
        alerts.append(alert("backup:stale", "critical", f"last successful backup was {round(age_h)} h ago"))
    elif age_h > limit_h * 1.5:
        alerts.append(alert("backup:stale", "warn", f"last successful backup was {round(age_h)} h ago (a run was missed)"))
    try:
        kb = json.loads((EP / "knowledge-plane" / "bundle-status.json").read_text(encoding="utf-8"))
        if kb.get("failed"):
            alerts.append(alert("backup:kb_bundles_failed", "warn",
                                f"knowledge repos not bundled into the last backup: {', '.join(map(str, kb['failed']))[:160]}"))
    except FileNotFoundError:
        pass  # no knowledge repositories mounted
    except (OSError, ValueError) as exc:
        alerts.append(alert("backup:kb_bundles_unknown", "warn", f"bundle status unreadable ({type(exc).__name__})"))
    if last.get("skipped"):
        alerts.append(alert("backup:parts_skipped", "warn", f"the backup at {last.get('at')} finished without: "
                            f"{', '.join(map(str, last['skipped']))[:160]} (see logs/backup.error.log)"))
    missing = []
    try:
        import ep7_state_paths
        missing = ep7_state_paths.uncovered(EP)
    except Exception as exc:
        alerts.append(alert("backup:coverage_unknown", "warn", f"cannot tell which state files the backup misses ({type(exc).__name__})"))
    if missing:
        alerts.append(alert("backup:uncovered", "warn",
                            f"{len(missing)} state files are in no backup list: {', '.join(missing)[:160]}"))
    kit = rebuild_kit_missing()
    if kit:
        alerts.append(alert("backup:rebuild_kit_missing", "warn",
                            f"backup {kit} has no rebuild kit (launchers, env files, host hooks; see logs/backup.error.log)"))
    damaged = unreadable_state()
    if damaged:
        alerts.append(alert("state:unreadable", "critical",
                            f"state files cannot be read, so nothing is saved to them; repair or restore: {', '.join(damaged)[:160]}"))
    second = second_disk_problem()
    if second:
        alerts.append(alert("backup:second_disk_stale", "warn", second))
    drill = restore_drill_problem()
    if drill:
        alerts.append(alert(*drill))
    if cloud_copy_unproven():
        alerts.append(alert("backup:offsite_unproven", "warn",
                            "the cloud mirror is a folder on this disk; nothing shows it was ever uploaded"))
    return result(worst(alerts), alerts, last_status=last.get("status"), last_at=last.get("at"),
                  last_success_age_hours=age_h and round(age_h, 1))


SECOND_DISK_MAX_DAYS = 3


def second_disk_problem(now=None):
    """Why the copy on the second disk cannot be relied on; None when it is recent or not configured."""
    try:
        if not json.loads((EP / "config" / "backup-second-disk.json").read_text()).get("enabled"):
            return None
    except FileNotFoundError:
        return None
    try:
        row = json.loads((EP / "control-plane" / "backup-second-disk.json").read_text())
    except (OSError, ValueError):
        return "the second-disk copy has never run"
    age = ((now or time.time()) - (row.get("last_success_at") or 0)) / 86400
    if age <= SECOND_DISK_MAX_DAYS:
        return None
    since = f"{age:.0f} days ago" if row.get("last_success_at") else "never"
    return f"last good copy on the second disk: {since} ({row.get('status')}: {str(row.get('detail') or '')[:100]})"


RESTORE_DRILL_MAX_DAYS = 40


def restore_drill_problem(now=None):
    """(id, level, message) when nothing recent shows that a backup can be restored; None when it does or the drill
    is not installed. See ep-restore-drill.py; the v6 daemon runs it once a month."""
    # ratchet: set by v6/services.py, whose own daily backup is read back instead of drilled
    if os.environ.get("EP_SUPERVISED") == "1" or not (EP / "bin" / "ep-restore-drill.py").is_file():
        return None
    row = {}
    try:
        row = json.loads((EP / "control-plane" / "restore-drill.json").read_text())
    except FileNotFoundError:
        pass  # never run, reported below
    except (OSError, ValueError):
        return "backup:restore_drill_unknown", "warn", "the report of the last restore drill cannot be read"
    if row.get("status") == "failed":
        return ("backup:restore_drill_failed", "critical", f"the restore drill at {row.get('at')} of backup "
                f"{(row.get('backup') or {}).get('stamp')} failed: {str(row.get('detail') or '')[:140]}")
    postponed = row.get("postponed") or {}
    why = f"; postponed: {postponed['reason']}" if postponed.get("reason") else ""
    if not row.get("last_success_at"):
        return ("backup:restore_drill_never", "warn", "no backup has been restored as a test yet; it happens by itself "
                f"when the machine is quiet, or run bin/ep-restore-drill.py{why}")
    age = ((now or time.time()) - row["last_success_at"]) / 86400
    if age <= RESTORE_DRILL_MAX_DAYS:
        return None
    return "backup:restore_drill_stale", "warn", f"the last successful restore drill was {age:.0f} days ago{why}"


def cloud_copy_unproven() -> bool:
    """The newest cloud receipt verifies a local folder; True when it says itself that no upload was observed."""
    try:
        row = json.loads((EP / "runtime" / "wps-cloud-upload-receipt.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False  # no cloud mirror configured
    return row.get("automaticUploadProven") is False


def check_preference_delivery(registry=None):
    """Selection only accepts audited preferences, so an active one without an audit is never delivered."""
    path = Path(registry) if registry else EP / "guidance-v1" / "guidance.sqlite3"
    if not path.exists():
        return result("ok", [], present=False)
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5) as db:
        count = db.execute("SELECT count(*) FROM unit_revisions u LEFT JOIN unit_audits a "
                           "ON a.unit_id=u.unit_id AND a.revision=u.revision "
                           "WHERE u.active=1 AND a.unit_id IS NULL").fetchone()[0]
    alerts = [alert("preferences:unaudited", "warn", f"{count} active preferences have no audit and are never delivered")] if count else []
    return result(worst(alerts), alerts, unaudited=count)


def check_ops_config():
    """Scheduled jobs pointing at missing or dated paths, env files that set a key twice, a model address that is a
    web page, documentation keys nothing reads: ops-config-check.py (installed next to this script). Warn only."""
    import importlib.util
    script = Path(__file__).with_name("ops-config-check.py")
    if not script.is_file():
        return result("ok", [], present=False)
    spec = importlib.util.spec_from_file_location("ops_config_check", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    report = mod.run(EP, Path(__file__).resolve().parents[1], HOME / "Library" / "LaunchAgents")
    alerts = [alert("ops_config:" + f["id"], "warn", f["message"][:240])
              for f in report["findings"] if f["level"] in ("warn", "critical") and not f["id"].startswith("doc-keys:")]
    return result(worst(alerts), alerts, findings=len(report["findings"]))


def notification_view(alerts):
    """(alerts that may notify, their worst level, fingerprint of that set).

    Growth trends hover around their limit and enter and leave the set all day: they caused most of
    the 136 notifications of 12-15..12-21. They stay in health-alerts.json for the console. Steps without
    effect are nothing to act on within hours either: evidence_news() mentions each of them once."""
    notifiable = [a for a in alerts if not a["id"].endswith(":fast_growth") and a["id"] != "effect_evidence"]
    key = "|".join(sorted({f"{a['id']}:{a['level']}" for a in notifiable}))
    return notifiable, worst(notifiable), hashlib.sha1(key.encode()).hexdigest()[:12]


def evidence_news(check, told, now):
    """(message or None, {step: when it was mentioned}): steps not mentioned in the last 30 days, at most one message a day."""
    details = check.get("details") or {}
    names = {*(details.get("no_result") or {}), *(details.get("never_ran") or {})}
    told = {n: t for n, t in told.items() if now - t < 30 * 86400}
    new = sorted(names - set(told))
    if not new or now - max(told.values(), default=0) < 86400:
        return None, told
    more = f" 等 {len(new)} 项" if len(new) > 3 else ""
    return f"在跑但一直没有结果：{'、'.join(new[:3])}{more}。可以让 AI 查看巡检明细。", {**told, **dict.fromkeys(new, now)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--no-notify", action="store_true")
    ap.add_argument("--print", action="store_true")
    args = ap.parse_args()

    previous = {}
    try:
        previous = json.loads(OUT.read_text())
    except Exception as exc:
        blind("result of the previous run", exc, expected=(FileNotFoundError,))

    checks = {"mcp_tools": run_check("mcp_tools", check_mcp_tools)}
    env = None
    try:
        env = db_env()
        checks["mental_models"] = run_check("mental_models", check_mental_models, env)
        checks["async_ops"] = run_check("async_ops", check_async_ops, env)
        checks["database_writes"] = run_check("database_writes", check_database_writes, env, previous)
    except Exception as exc:
        err = f"{type(exc).__name__}: {str(exc)[:160]}"
        for n in ("mental_models", "async_ops", "database_writes"):
            checks[n] = result("warn", [alert(f"{n}:db_unavailable", "warn", f"database check skipped: {err}")], error=err)
    checks["stale_adapters"] = run_check("stale_adapters", check_stale_adapters)
    checks["retention_queue"] = run_check("retention_queue", check_retention_queue)
    checks["transcript_fidelity"] = run_check("transcript_fidelity", check_transcript_fidelity)
    checks["audit_disk"] = run_check("audit_disk", check_audit_disk)
    checks["backup"] = run_check("backup", check_backup)
    checks["preference_delivery"] = run_check("preference_delivery", check_preference_delivery)
    checks["storage_budget"] = run_check("storage_budget", check_storage_budget, env)
    checks["console_assets"] = run_check("console_assets", check_console_assets)
    checks["protected_paths"] = run_check("protected_paths", check_protected_paths)
    checks["injection_probe"] = run_check("injection_probe", check_injection_probe)
    checks["ops_config"] = run_check("ops_config", check_ops_config)
    checks["sealed_eval"] = run_check("sealed_eval", check_sealed_eval)
    checks["v6_jobs"] = run_check("v6_jobs", check_v6_jobs)
    checks["memory_pressure"] = run_check("memory_pressure", check_memory_pressure, previous)
    checks["rerank"] = run_check("rerank", check_rerank, previous)
    checks["host_capture"] = run_check("host_capture", check_host_capture, env, previous)
    checks["event_loop"] = run_check("event_loop", check_event_loop)
    checks["services"] = run_check("services", check_services, previous)
    checks["api_log"] = run_check("api_log", check_api_log)
    checks["recall_yield"] = run_check("recall_yield", check_recall_yield)
    checks["quiet_failures"] = run_check("quiet_failures", check_quiet_failures)
    checks["never_succeeds"] = run_check("never_succeeds", check_never_succeeds)
    failing = {a["id"].partition(":")[2] for a in checks["never_succeeds"]["alerts"]}
    checks["effect_evidence"] = run_check("effect_evidence", check_effect_evidence, env, failing)
    checks["knowledge_base"] = run_check("knowledge_base", check_knowledge_base)

    checks["token_budget"] = run_check("token_budget", check_token_budget)
    checks["health_watch"] = run_check("health_watch", check_self)  # last: it reports what the others could not read

    alerts = [a for c in checks.values() for a in c["alerts"]]
    for c in checks.values():
        c["status"] = worst(c["alerts"])
    notifiable, notify_status, fingerprint = notification_view(alerts)
    # Trends alone do not make the whole system "warn": it had not been ok once in 680 runs, so the word meant nothing.
    status = notify_status

    prev = previous.get("notification") or {}
    now = time.time()
    changed = prev.get("fingerprint") != fingerprint
    due = notify_status != "ok" and now - prev.get("last_notified_ts", 0) >= RENOTIFY_SECONDS
    notified = False
    if (changed and (notify_status != "ok" or prev.get("status", "ok") != "ok")) or due:
        if not args.no_notify:
            if notify_status == "ok":
                notified = notify("EP 巡检：已恢复正常", "所有检查都正常了。") is not False
            else:
                title = "EP 巡检：有故障" if notify_status == "critical" else "EP 巡检：需要留意"
                notified = notify(f"{title}（{len(notifiable)} 条）", in_words(checks, notifiable)) is not False
        if not notified and not args.no_notify:
            fingerprint = prev.get("fingerprint")   # not shown: try again next run
    told = prev.get("evidence_told") or {}
    news, told_now = evidence_news(checks["effect_evidence"], told, now)
    if news and not args.no_notify and notify("EP 巡检：有步骤没有效果", news) is not False:
        told = told_now
    notification = {"evidence_told": told, "status": notify_status, "fingerprint": fingerprint,
                    "last_notified_ts": now if notified else prev.get("last_notified_ts", 0),
                    "last_notified_at": dt.datetime.fromtimestamp(now if notified else prev.get("last_notified_ts", 0), dt.timezone.utc).isoformat() if (notified or prev.get("last_notified_ts")) else None,
                    "notified_this_run": notified, "renotify_after_hours": RENOTIFY_SECONDS // 3600}

    doc = {"schema": "ep.health-alerts.v1", "generated_at": now_utc().isoformat(timespec="seconds"), "status": status,
           "trend_count": sum(a["id"].endswith(":fast_growth") for a in alerts),
           "alert_count": len(alerts), "alerts": alerts, "checks": checks, "notification": notification}
    write_atomic(OUT, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": doc["generated_at"], "status": status, "alerts": [a["id"] for a in alerts],
                             "per_check": {k: v["status"] for k, v in checks.items()}, "notified": notified},
                            ensure_ascii=False) + "\n")
    if args.print:
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
