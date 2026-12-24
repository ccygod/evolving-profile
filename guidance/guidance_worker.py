"""Incrementally review changed observations with the live Evolving Profile runtime."""
from __future__ import annotations

import datetime as dt
import ep_platform_lock as fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from mcp_runtime import load_repository
from observation_rebuild import atomic, fetch_inputs, observation_fingerprint
from llm_budget_guard import EX_TEMPFAIL
from consolidate_units import consolidate_if_changed
import evidence_gate


STATE_ROOT = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT", str(Path.home() / ".evolving-profile")))
ROOT = STATE_ROOT / "guidance-v1"
LOCK = ROOT / "worker.lock"
STATE = ROOT / "worker-state.json"
# What earlier runs finished, kept apart from the status file. worker-state.json is rewritten on every run
# and by every exit path; on 2026-12-11 one such rewrite dropped the fingerprints and every later run saw
# all ~9,600 observations as changed. This file is written only after a run completed or found nothing to do.
BASELINE = ROOT / "worker-baseline.json"
BASELINE_KEYS = ("seen_observation_fingerprints", "seen_observation_ids", "last_successful_run", "last_completed")
CONFIG = ROOT / "guidance-v1.json"
SOURCE_ROOT = Path(__file__).resolve().parent
RUNS = ROOT / "worker-runs"
REVIEW_CACHE = ROOT / "publication-review-cache.json"
SOURCE_CACHE = ROOT / "source-memory-cache.json"
# The scheduler kills a run after 600 s. The worker hands the publication step only what is left of this;
# the margin covers review batches still in flight when the budget runs out (about 20 s each, two at a time).
RUN_SECONDS = float(os.environ.get("EVOLVING_PROFILE_GUIDANCE_RUN_SECONDS", "500"))
PUBLISH_SECONDS = float(os.environ.get("EVOLVING_PROFILE_PUBLISH_RUN_SECONDS", "240"))
MIN_PUBLISH_SECONDS = 30.0
# Large per-run working files. Nothing reads them after the run (progress lives in the caches above), so
# they are removed when the run ends; set EVOLVING_PROFILE_GUIDANCE_KEEP_RUN_FILES=1 to keep them for debugging.
RUN_SCRATCH = ("observation-rebuild/source-map.json", "observation-rebuild/state.json",
               "observation-rebuild/observation-dispositions.json", "observation-publication/state.json")


def load_baseline(state: dict) -> dict:
    """The last confirmed baseline: the separate file, or the keys an older worker kept in the state file."""
    try:
        stored = json.loads(BASELINE.read_text(encoding="utf-8")) if BASELINE.exists() else None
    except (OSError, ValueError):
        stored = None
    if isinstance(stored, dict) and isinstance(stored.get("seen_observation_fingerprints"), dict):
        return {key: stored[key] for key in BASELINE_KEYS if key in stored}
    return {key: state[key] for key in BASELINE_KEYS if key in state}


def write_baseline(values: dict) -> None:
    value = {"schema": "guidance.worker-baseline.v1", **{key: values.get(key) for key in BASELINE_KEYS}}
    try:
        if BASELINE.exists() and json.loads(BASELINE.read_text(encoding="utf-8")) == value:
            return  # an idle run confirms what is already there; no rewrite
    except (OSError, ValueError):
        pass
    atomic(BASELINE, value, compact=True)


def cleanup_run_dir(run_dir: Path) -> None:
    if os.environ.get("EVOLVING_PROFILE_GUIDANCE_KEEP_RUN_FILES") == "1":
        return
    for relative in RUN_SCRATCH:
        try:
            (run_dir / relative).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def changed_observation_ids(current: dict[str, str], state: dict) -> list[str]:
    """Return IDs unseen or changed since the last successful fingerprint run.

    A legacy state only contains IDs. It forms a one-time baseline: only IDs
    absent from that baseline are processed, then every current ID receives a
    content fingerprint after a successful run.
    """
    fingerprints = state.get("seen_observation_fingerprints")
    if isinstance(fingerprints, dict) and fingerprints:
        return sorted(identifier for identifier, fingerprint in current.items() if fingerprints.get(identifier) != fingerprint)
    seen = {str(value) for value in state.get("seen_observation_ids") or []}
    return sorted(identifier for identifier in current if identifier not in seen)


EX_PARTIAL = 79  # observation_rebuild stopped at its time budget; progress is cached, the next run continues


class PartialProgress(RuntimeError):
    pass


class PausedForBudget(RuntimeError):
    """A step stopped because the daily token budget is spent; the next run resumes it."""


def _run(script: str, *args: str, env: dict[str, str]) -> None:
    done = subprocess.run([sys.executable, str(SOURCE_ROOT / script), *args], env=env)
    if done.returncode == EX_TEMPFAIL:
        raise PausedForBudget(script)
    if done.returncode == EX_PARTIAL:
        raise PartialProgress(script)
    if done.returncode:
        raise subprocess.CalledProcessError(done.returncode, done.args)


def last_completed_summary(previous: dict) -> dict | None:
    if isinstance(previous.get("last_completed"), dict):
        return previous["last_completed"]
    reports = sorted(RUNS.glob("*/observation-publication/publication-report.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not reports:
        return None
    try:
        report = json.loads(reports[0].read_text())
        run_dir = reports[0].parents[1]
        ids = json.loads((run_dir / "observation-ids.json").read_text())
        return {"run_dir": str(run_dir), "processed": len(ids),
                "publication": {key: report.get(key) for key in ("candidate_count", "active_published", "held_count", "failed")},
                "active_guidance": previous.get("active_guidance"), "active_models": previous.get("active_models"),
                "completed_at": report.get("completed_at")}
    except (OSError, ValueError, TypeError):
        return None


def prewarm_semantic_cache(env: dict[str, str]) -> dict:
    """Best-effort derived-vector refresh; it cannot block preference publication."""
    try:
        completed=subprocess.run([sys.executable,str(SOURCE_ROOT/'prewarm_semantic_cache.py')],check=True,env=env,capture_output=True,text=True,timeout=45)
        return json.loads(completed.stdout)
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError) as exc:
        return {'status':'degraded','reason':type(exc).__name__}


def main():
    started = time.monotonic()
    ROOT.mkdir(parents=True, exist_ok=True)
    with LOCK.open("a+") as lock:
        try: fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Another run holds the lock. Say so without erasing what earlier runs recorded: replacing the whole
            # file here is how the fingerprints of already-reviewed observations were lost.
            held = json.loads(STATE.read_text()) if STATE.exists() else {}
            atomic(STATE, {**held, "status": "already_running", "at": dt.datetime.now(dt.timezone.utc).isoformat(), "llm_calls": 0}); return
        current_rows = fetch_inputs()
        current = {str(row["id"]): observation_fingerprint(row) for row in current_rows}
        previous = json.loads(STATE.read_text()) if STATE.exists() else {}
        baseline = load_baseline(previous)
        changed = changed_observation_ids(current, baseline)
        # Candidates no model could judge last time (budget spent, gateway down). The baseline already counts
        # them as seen, so without this they would wait for an edit that never comes.
        pending_path = ROOT / "preference-evidence-pending.json"
        gone = {identifier for identifier in evidence_gate.load_pending(pending_path) if identifier not in current}
        if gone:  # the observation itself was deleted: there is nothing left to publish
            evidence_gate.save_pending(pending_path, {}, gone, now=time.time())
        waiting = evidence_gate.due(pending_path, time.time())
        changed = sorted({*changed, *waiting})
        now = dt.datetime.now(dt.timezone.utc)
        env = dict(os.environ, PYTHONPATH=str(SOURCE_ROOT), EVOLVING_PROFILE_STATE_ROOT=str(STATE_ROOT))
        env.setdefault("EVOLVING_PROFILE_SOURCE_MAP_CACHE", str(SOURCE_CACHE))
        if not changed:
            last_completed = last_completed_summary({**previous, **baseline})
            semantic_cache = prewarm_semantic_cache(env)
            consolidation = consolidate_if_changed()  # units approved since the last run
            confirmed = {"seen_observation_fingerprints": current, "seen_observation_ids": sorted(current),
                         "last_successful_run": baseline.get("last_successful_run"), "last_completed": last_completed}
            write_baseline(confirmed)
            atomic(STATE, {"status": "idle_up_to_date", "at": now.isoformat(), "consolidation": consolidation, **confirmed,
                           "pending": 0, "llm_calls": 0, "source_total": len(current), "semantic_cache": semantic_cache}); return
        run_dir = RUNS / now.strftime("%Y%m%dT%H%M%SZ")
        observation_dir, publication_dir, model_dir = run_dir / "observation-rebuild", run_dir / "observation-publication", run_dir / "model-rebuild"
        run_dir.mkdir(parents=True, exist_ok=True)
        try:
            ids_path = run_dir / "observation-ids.json"; ids_path.write_text(json.dumps(changed), encoding="utf-8")
            # Keep what earlier runs learned in the status file too (other readers look there); the baseline
            # file itself is not touched until this run completes.
            atomic(STATE, {**baseline, "status": "rebuilding", "at": now.isoformat(), "pending": len(changed), "source_total": len(current),
                           "changed_observation_ids": changed, "run_dir": str(run_dir), "llm_calls": "bounded_to_changed_observations"})
            _run("observation_rebuild.py", str(observation_dir), "--ids-json", str(ids_path), env=env)
            remaining = RUN_SECONDS - (time.monotonic() - started)
            if remaining < MIN_PUBLISH_SECONDS:
                raise PartialProgress("publish_observation_guidance.py:no_time_left")
            _run("publish_observation_guidance.py", str(observation_dir / "observation-dispositions.json"), str(observation_dir / "source-map.json"),
                 str(CONFIG), str(publication_dir), "--review-cache", str(REVIEW_CACHE), "--evidence-pending", str(pending_path),
                 "--run-seconds", str(round(min(PUBLISH_SECONDS, remaining), 1)), env=env)
            publication = json.loads((publication_dir / "publication-report.json").read_text())
            if publication.get("active_published"):
                _run("rebuild_models.py", str(CONFIG), str(model_dir), env=env)
            repo = load_repository(CONFIG)
            semantic_cache = prewarm_semantic_cache(env)
            consolidation = consolidate_if_changed()
            repo = load_repository(CONFIG)
            completed = {"run_dir": str(run_dir), "processed": len(changed), "consolidation": consolidation,
                         "publication": {key: publication.get(key) for key in ("candidate_count", "active_published", "held_count", "failed")},
                         "active_guidance": len(repo.active_units()), "active_models": len(repo.active_models()),
                         "completed_at": dt.datetime.now(dt.timezone.utc).isoformat()}
            confirmed = {"seen_observation_fingerprints": current, "seen_observation_ids": sorted(current),
                         "last_successful_run": now.isoformat(), "last_completed": completed}
            write_baseline(confirmed)
            atomic(STATE, {"status": "completed", "at": completed["completed_at"], **confirmed,
                           "pending": 0, "source_total": len(current), "processed": len(changed),
                           "run_dir": str(run_dir), "publication": completed["publication"],
                           "active_guidance": completed["active_guidance"], "active_models": completed["active_models"],
                           "semantic_cache": semantic_cache, "llm_calls": "recorded_in_run_reports"})
        finally:
            cleanup_run_dir(run_dir)


if __name__ == "__main__":
    try:
        main()
    except PausedForBudget as paused:
        previous = json.loads(STATE.read_text()) if STATE.exists() else {}
        atomic(STATE, {**previous, "status": "paused_budget", "paused_step": str(paused), "at": dt.datetime.now(dt.timezone.utc).isoformat()})
    except PartialProgress as partial:
        previous = json.loads(STATE.read_text()) if STATE.exists() else {}
        atomic(STATE, {**previous, "status": "partial_progress", "paused_step": str(partial), "at": dt.datetime.now(dt.timezone.utc).isoformat()})
    except subprocess.CalledProcessError as failed:
        previous = json.loads(STATE.read_text()) if STATE.exists() else {}
        atomic(STATE, {**previous, "status": "step_failed", "failed_step": Path(str(failed.cmd[1])).name if len(failed.cmd) > 1 else "",
                       "returncode": failed.returncode, "at": dt.datetime.now(dt.timezone.utc).isoformat()})
        raise
