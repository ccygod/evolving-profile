"""One-off repair: give the guidance worker back the baseline it lost.

The worker compares current observation fingerprints with the baseline of its last finished run. That
baseline was lost on 2026-12-11, so every run since has treated all ~9,600 observations as changed. This
script rebuilds a baseline from work that is already done:

* only observations whose result is in ``observation-result-cache.json`` *and whose cache key still
  matches their current content and sources* (exactly the test ``observation_rebuild`` uses to reuse a
  result without a model call) are put in the baseline;
* observations outside the cache, with a stale key, or with a provider failure stay "changed" and are
  processed by the next run;
* guidance candidates whose source review has not finished (no usable entry in
  ``publication-review-cache.json``) are left out by default, so the next runs review them once instead of
  treating them as handled. ``--include-unreviewed-candidates`` puts them in the baseline as well.

Default is a dry run: everything is read (the observation list and source memories over the local API,
the cache files) and a summary is printed; nothing is written. ``--apply`` holds ``worker.lock``, refuses
to run while a worker process is alive, backs up ``worker-state.json`` / ``worker-baseline.json`` next to
themselves with a timestamp, then writes the baseline. No model is ever called.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ep_platform_lock as platform_lock  # noqa: E402
import observation_rebuild as rebuild  # noqa: E402
from publish_observation_guidance import RETRY_UNRECOVERABLE_RUNS as REVIEW_RETRIES, load_review_cache  # noqa: E402

STATE_ROOT = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT", str(Path.home() / ".evolving-profile")))
WORKER_SCRIPTS = ("guidance_worker.py", "observation_rebuild.py", "publish_observation_guidance.py")
BASELINE_KEYS = ("seen_observation_fingerprints", "seen_observation_ids", "last_successful_run", "last_completed")


def running_worker_processes(ps_output: str | None = None) -> list[str]:
    if ps_output is None:
        try:
            ps_output = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, check=True).stdout
        except (OSError, subprocess.SubprocessError):
            return ["unknown:ps_failed"]
    own = str(os.getpid())
    hits = []
    for line in ps_output.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid != own and any(script in command for script in WORKER_SCRIPTS) and "seed_worker_baseline" not in command:
            hits.append(pid)
    return hits


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _review_finished(entries: dict, identifier: str) -> bool:
    entry = entries.get(identifier)
    if not isinstance(entry, dict) or not isinstance(entry.get("review"), dict):
        return False
    unrecoverable = str(entry["review"].get("reason") or "").startswith("provider_output_unrecoverable")
    return not unrecoverable or int(entry.get("attempts") or 1) >= REVIEW_RETRIES


def plan(observations: list[dict], sources: dict | None, result_cache: dict, review_entries: dict, previous_baseline: dict,
         *, include_unreviewed_candidates: bool = False) -> dict:
    """Decide which observations go into the baseline. Pure: reads its arguments only.

    ``sources`` is the source-memory map; ``None`` skips the cache-key check (then only presence in the
    cache is required, which is weaker)."""
    current = {str(row["id"]): rebuild.observation_fingerprint(row) for row in observations}
    entries = result_cache.get("entries") or {}
    keys = {}
    if sources is not None:
        signature = rebuild.review_signature()
        keys = {str(item["id"]): rebuild.item_cache_key(item, signature) for item in rebuild.build_items(observations, sources)}
    seed, left = {}, {"not_in_cache": [], "cache_key_stale": [], "provider_unrecoverable": [], "unreviewed_candidates": []}
    for identifier, fingerprint in current.items():
        entry = entries.get(identifier)
        if not isinstance(entry, dict) or not isinstance(entry.get("row"), dict):
            left["not_in_cache"].append(identifier); continue
        if sources is not None and entry.get("key") != keys.get(identifier):
            left["cache_key_stale"].append(identifier); continue
        if rebuild.is_unrecoverable(entry["row"]) and int(entry.get("attempts") or 1) < rebuild.RETRY_UNRECOVERABLE_RUNS:
            left["provider_unrecoverable"].append(identifier); continue
        if (entry["row"].get("disposition") == "guidance_candidate" and not include_unreviewed_candidates
                and not _review_finished(review_entries, identifier)):
            left["unreviewed_candidates"].append(identifier); continue
        seed[identifier] = fingerprint
    # An older baseline entry is kept only where it still matches the current content and was not excluded above.
    excluded = {i for ids in left.values() for i in ids}
    for identifier, fingerprint in (previous_baseline.get("seen_observation_fingerprints") or {}).items():
        if current.get(identifier) == fingerprint and identifier not in excluded:
            seed.setdefault(identifier, fingerprint)
    return {"current": current, "seed": seed, "left": left}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="print what would be written (default)")
    mode.add_argument("--apply", action="store_true", help="write the baseline (backs up the old files first)")
    parser.add_argument("--include-unreviewed-candidates", action="store_true",
                        help="also put guidance candidates without a finished source review in the baseline")
    parser.add_argument("--skip-key-check", action="store_true",
                        help="do not read source memories; trust presence in the result cache (weaker)")
    parser.add_argument("--root", default=str(STATE_ROOT / "guidance-v1"), help="guidance state directory")
    args = parser.parse_args(argv)
    root = Path(args.root)
    lock_path, state_path, baseline_path = root / "worker.lock", root / "worker-state.json", root / "worker-baseline.json"
    result_cache_path = Path(os.environ.get("EVOLVING_PROFILE_OBSERVATION_RESULT_CACHE", str(root / "observation-result-cache.json")))
    review_cache_path = root / "publication-review-cache.json"
    if not os.environ.get("EVOLVING_PROFILE_BANK_ID"):
        # The scheduler passes the bank in the environment; by hand, take it from the guidance config.
        bank = _read_json(root / "guidance-v1.json").get("bank_id")
        if bank:
            rebuild.BANK = str(bank)

    busy = running_worker_processes()
    if busy and args.apply:
        print(json.dumps({"status": "refused", "reason": "worker_process_running", "pids": busy}), flush=True)
        return 2
    # --apply holds the lock until it has written. A dry run only probes it (opened read-only, never created,
    # released at once) so it can never make a scheduled worker run skip.
    lock_handle = None
    lock_status = "not_taken"
    try:
        if args.apply:
            lock_handle = lock_path.open("a+")
        elif lock_path.exists():
            lock_handle = lock_path.open("r")
        if lock_handle is not None:
            try:
                platform_lock.flock(lock_handle.fileno(), platform_lock.LOCK_EX | platform_lock.LOCK_NB)
                lock_status = "held"
                if not args.apply:
                    lock_handle.close(); lock_handle = None; lock_status = "free"
            except BlockingIOError:
                lock_status = "busy"
                if args.apply:
                    print(json.dumps({"status": "refused", "reason": "worker_lock_busy"}), flush=True)
                    return 2
        state = _read_json(state_path)
        stored = _read_json(baseline_path)
        previous_baseline = stored if isinstance(stored.get("seen_observation_fingerprints"), dict) else \
            {key: state[key] for key in BASELINE_KEYS if key in state}
        observations = rebuild.fetch_inputs()
        if not observations:
            print(json.dumps({"status": "refused", "reason": "no_observations_read", "bank_hint": "set EVOLVING_PROFILE_BANK_ID"}), flush=True)
            return 3
        sources = None
        if not args.skip_key_check:
            ids = sorted({str(mid) for row in observations for mid in (row.get("source_memory_ids") or []) if mid})
            sources = rebuild.fetch_source_rows(ids)
        decided = plan(observations, sources, rebuild.load_result_cache(result_cache_path), load_review_cache(review_cache_path),
                       previous_baseline, include_unreviewed_candidates=args.include_unreviewed_candidates)
        seed, left, current = decided["seed"], decided["left"], decided["current"]
        stamp = dt.datetime.now(dt.timezone.utc)
        summary = {
            "mode": "apply" if args.apply else "dry_run",
            "lock": lock_status, "worker_processes": busy,
            "bank_source": "env" if os.environ.get("EVOLVING_PROFILE_BANK_ID") else "guidance-v1.json",
            "observations_now": len(current),
            "result_cache_entries": len((rebuild.load_result_cache(result_cache_path).get("entries") or {})),
            "key_check": "skipped" if sources is None else "source_memories_read:%d" % len(sources),
            "previous_baseline_entries": len(previous_baseline.get("seen_observation_fingerprints") or {}),
            "baseline_entries_to_write": len(seed),
            "left_as_changed": {reason: len(ids) for reason, ids in left.items()},
            "left_as_changed_total": len(current) - len(seed),
            "unreviewed_candidates_included": bool(args.include_unreviewed_candidates),
            "would_write" if not args.apply else "writes": [str(baseline_path), str(state_path)],
        }
        if not args.apply:
            summary["sample_left_as_changed"] = {reason: ids[:3] for reason, ids in left.items()}
            print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
            return 0
        suffix = stamp.strftime("%Y%m%dT%H%M%SZ")
        backups = []
        for path in (state_path, baseline_path):
            if path.exists():
                target = path.with_name(path.name + ".bak-seed-" + suffix)
                shutil.copy2(path, target); backups.append(str(target))
        baseline = {"schema": "guidance.worker-baseline.v1", "seen_observation_fingerprints": seed,
                    "seen_observation_ids": sorted(seed), "last_successful_run": previous_baseline.get("last_successful_run"),
                    "last_completed": previous_baseline.get("last_completed"), "seeded_at": stamp.isoformat(),
                    "seeded_by": "seed_worker_baseline.py"}
        rebuild.atomic(baseline_path, baseline, compact=True)
        new_state = {**state, **{key: baseline[key] for key in BASELINE_KEYS}, "status": "seeded_baseline", "at": stamp.isoformat()}
        for key in ("changed_observation_ids", "pending", "paused_step"):
            new_state.pop(key, None)
        rebuild.atomic(state_path, new_state)
        summary["backups"] = backups
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
        return 0
    finally:
        if lock_handle is not None:
            lock_handle.close()


if __name__ == "__main__":
    raise SystemExit(main())
