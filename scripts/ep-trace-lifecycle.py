#!/usr/bin/env python3
"""EP debug/audit trace lifecycle (TTL, archive, slim migration).

Rules (all age by file mtime):
  codex/state/last_recall-<sid>.json (+ .trace-N.json.gz)   > 7 days  -> delete (per-session caches)
  codex/state/last_recall-<sid>.json  <= 7 days, large      -> rewritten in slim form (--no-slim to skip)
  process-memory/workspaces/<id>.json > 14 days             -> slim + gzip to workspaces/archive/<id>.json.gz, original removed
                                                              (the MCP adapter reads archive/ as fallback, so paging by workspace_id still works)
  process-memory/workspaces/<id>.json <= 14 days, large     -> relevance_audit slimmed in place (under the adapter's flock)
  workspaces/archive/*.json.gz        > 90 days             -> delete
  audit/{guidance-entry,memory-route}-receipts/*.json and audit/hook-output-receipts/{production,diagnostic}/*.json > 30 days            -> tar.gz per day in _archive/ (console reads *.json only, non-recursive)
  guidance-v1/worker-runs/<run>/      > 6 hours             -> tar.gz in _archive/, except the newest 3 runs and the run holding the
                                                              newest publication-report (guidance_worker.last_completed_summary reads it)
                                                              (model-rebuild/ is a subdirectory of each run and is archived with it)

EP 7.0 additions (all configurable in <root>/config/trace-retention.json, see DEFAULT_POLICY; defaults below):
  audit/turn-traces/YYYY-MM-DD.jsonl  > 180 days            -> gzip into audit/turn-traces/archive/YYYY-MM-DD.jsonl.gz, original removed only
                                                              after the archive reads back byte-identical. Compressed, never deleted.
  audit/mechanism-fires/YYYY-MM-DD.jsonl > 90 days        -> same as turn-traces (gzip into its archive/, never deleted); J10 trigger log
  eval/memory-golden/results/         kept in full          -> reported only (keep_days null); set eval_results.compress_after_days to compress old ones
  guidance-v1/worker-runs/_archive/*.tar.gz > 90 days       -> candidates are LISTED (written to state/retention-candidates.json); deleted only when
                                                              worker_run_archive.delete_enabled is true (or --enable-delete). Paths listed in
                                                              state/protected-paths.json are never deleted. An optional total-size cap
                                                              (worker_run_archive.max_total_gb) adds oldest-first candidates the same way.

Usage: ep-trace-lifecycle.py [--dry-run] [--no-slim] [--root ~/.evolving-profile] [--json] [--enable-delete] [--policy FILE]
"""
from __future__ import annotations

import argparse, calendar, fcntl, gzip, hashlib, io, json, os, re, shutil, sys, tarfile, time
from datetime import datetime, timezone
from pathlib import Path

DAY = 86400
LAST_RECALL_TTL_DAYS = 7
WORKSPACE_TTL_DAYS = 14
WORKSPACE_ARCHIVE_TTL_DAYS = 90
ARCHIVE_TTL_DAYS = 30           # guidance-entry-receipts
WORKER_RUN_TTL_DAYS = 0.25      # worker-runs: 6 hours. Each run rewrites ~48 MB of near-identical JSON and there are 100-260 runs a day (about 12 GB/day uncompressed); the tar.gz is a few hundred KB (WP-702)
SLIM_MIN_BYTES = 512 * 1024      # only rewrite files larger than this
RECENT_SETTLE_SECONDS = 120      # never touch a file written in the last 2 minutes
KEEP_NEWEST_WORKER_RUNS = 3

# Installed under <state>/bin: host-adapter lives in <state>/runtime. In a source checkout: <repo>/host-adapter.
for _candidate in (Path(__file__).resolve().parents[1] / "runtime" / "host-adapter", Path(__file__).resolve().parents[1] / "host-adapter"):
    if (_candidate / "lib" / "trace_slim.py").is_file():
        sys.path.insert(0, str(_candidate))
        break
from lib import trace_slim  # noqa: E402

# EP 7.0 retention policy. Deletion defaults off; everything else only compresses or reports.
DEFAULT_POLICY = {
    "turn_traces": {"compress_after_days": 180},
    "mechanism_fires": {"compress_after_days": 90},
    "eval_results": {"keep_days": None, "compress_after_days": None},
    "worker_run_archive": {"delete_after_days": 90, "delete_enabled": False, "max_total_gb": None, "keep_newest": 20},
}


def _size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0


def _dir_bytes(p: Path) -> int:
    total = 0
    for dp, _, fs in os.walk(p):
        for f in fs:
            try:
                total += os.lstat(os.path.join(dp, f)).st_size
            except OSError:
                pass
    return total


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def last_recall(root: Path, now: float, dry: bool, slim: bool, stats: dict) -> None:
    state = root / "codex" / "state"
    for p in sorted(state.glob("last_recall-*")):
        age = now - p.stat().st_mtime
        if p.name.endswith(".tmp"):
            continue
        if age > LAST_RECALL_TTL_DAYS * DAY:
            stats["last_recall_deleted"] += 1
            stats["last_recall_deleted_bytes"] += _size(p)
            if not dry:
                p.unlink(missing_ok=True)
        elif slim and p.suffix == ".json" and _size(p) > SLIM_MIN_BYTES and age > RECENT_SETTLE_SECONDS:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or (data.get("trace_detail") or {}).get("schema") == trace_slim.SLIM_SCHEMA:
                continue
            if trace_slim.is_degraded(data):
                continue
            before = _size(p)
            new = trace_slim.slim_recall_state(data)
            new["trace_detail"] = {"schema": trace_slim.SLIM_SCHEMA, "mode": "slim_migrated", "recover_texts_by": "read_source(id)"}
            blob = json.dumps(new, ensure_ascii=False).encode("utf-8")
            stats["last_recall_slimmed"] += 1
            stats["last_recall_slimmed_saved"] += before - len(blob)
            if not dry:
                _atomic_write(p, blob)


def _slim_workspace(data: dict) -> dict:
    data = dict(data)
    data["relevance_audit"] = trace_slim.slim_relevance_audit(data.get("relevance_audit"))
    return data


def _workspace_time(data: dict, mtime: float) -> float:
    """When the workspace last changed: its own ``updated_at`` if earlier than the file time.
    Until 12-22 every nightly run rewrote every large workspace (712 MB), changed or not, so the file
    time was always last night, the 14-day limit never came and nothing was archived."""
    try:
        return min(mtime, datetime.fromisoformat(str(data.get("updated_at")).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return mtime


def workspaces(root: Path, now: float, dry: bool, slim: bool, stats: dict) -> None:
    wdir = root / "process-memory" / "workspaces"
    adir = wdir / "archive"
    for p in sorted(wdir.glob("*.json")):
        age = now - p.stat().st_mtime
        if age < RECENT_SETTLE_SECONDS:
            continue
        if age <= WORKSPACE_TTL_DAYS * DAY and not (slim and _size(p) > SLIM_MIN_BYTES):
            continue
        lock_path = p.with_suffix(".lock")
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not p.exists() or time.time() - p.stat().st_mtime < RECENT_SETTLE_SECONDS:
                continue
            stat = p.stat()
            try:
                raw = p.read_bytes()
                data = json.loads(raw)
                changed_at = _workspace_time(data, stat.st_mtime)
                data = _slim_workspace(data)
            except (OSError, ValueError, AttributeError):
                continue
            before, old = len(raw), now - changed_at > WORKSPACE_TTL_DAYS * DAY
            blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if old:
                gz = gzip.compress(blob, 6)
                stats["workspaces_archived"] += 1
                stats["workspaces_archived_saved"] += before - len(gz)
                if not dry:
                    adir.mkdir(exist_ok=True)
                    _atomic_write(adir / f"{p.stem}.json.gz", gz)
                    os.utime(adir / f"{p.stem}.json.gz", (stat.st_atime, changed_at))
                    p.unlink()
            elif blob != raw:
                stats["workspaces_slimmed"] += 1
                stats["workspaces_slimmed_saved"] += before - len(blob)
                if not dry:
                    _atomic_write(p, blob)
                    os.utime(p, (stat.st_atime, stat.st_mtime))  # slimming is not a use: keep the age
        if old and not dry:
            lock_path.unlink(missing_ok=True)
    if adir.is_dir():
        for p in adir.glob("*.json.gz"):
            if now - p.stat().st_mtime > WORKSPACE_ARCHIVE_TTL_DAYS * DAY:
                stats["workspace_archives_deleted"] += 1
                stats["workspace_archives_deleted_bytes"] += _size(p)
                if not dry:
                    p.unlink(missing_ok=True)


def _verify_tar(path: Path, expected: int) -> bool:
    try:
        with tarfile.open(path, "r:gz") as t:
            return len(t.getnames()) == expected
    except (OSError, tarfile.TarError):
        return False


def receipts(rdir: Path, now: float, dry: bool, stats: dict) -> None:
    cutoff = now - ARCHIVE_TTL_DAYS * DAY
    by_day: dict[str, list[Path]] = {}
    for p in rdir.glob("*.json"):
        try:
            m = p.stat().st_mtime
        except OSError:
            continue
        if m < cutoff:
            by_day.setdefault(time.strftime("%Y%m%d", time.localtime(m)), []).append(p)
    adir = rdir / "_archive"
    for day, files in sorted(by_day.items()):
        stats["receipts_archived"] += len(files)
        stats["receipts_archived_bytes"] += sum(_size(f) for f in files)
        if dry:
            continue
        adir.mkdir(exist_ok=True)
        target = adir / f"receipts-{day}.tar.gz"
        n = 1
        while target.exists():
            n += 1
            target = adir / f"receipts-{day}-{n}.tar.gz"
        tmp = target.with_name(target.name + ".tmp")
        with tarfile.open(tmp, "w:gz", compresslevel=6) as t:
            for f in files:
                t.add(f, arcname=f.name)
        os.replace(tmp, target)
        if _verify_tar(target, len(files)):
            for f in files:
                f.unlink(missing_ok=True)
        else:
            target.unlink(missing_ok=True)
            stats["errors"].append(f"receipts verify failed {day}")


def RECEIPT_DIRS(root: Path) -> list[Path]:
    """Flat *.json receipt dirs (readers glob top-level *.json only; _archive/ is invisible to them)."""
    a = root / "audit"
    return [a / "guidance-entry-receipts", a / "memory-route-receipts",
            a / "hook-output-receipts" / "production", a / "hook-output-receipts" / "diagnostic"]


def worker_runs(root: Path, now: float, dry: bool, stats: dict) -> None:
    rdir = root / "guidance-v1" / "worker-runs"
    runs = sorted((d for d in rdir.iterdir() if d.is_dir() and not d.name.startswith("_")), key=lambda d: d.name, reverse=True) if rdir.is_dir() else []
    protect = {d.name for d in runs[:KEEP_NEWEST_WORKER_RUNS]}
    reports = sorted(rdir.glob("*/observation-publication/publication-report.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if reports:
        protect.add(reports[0].parents[1].name)
    adir = rdir / "_archive"
    for d in runs:
        if d.name in protect:
            continue
        newest = max((os.lstat(os.path.join(dp, f)).st_mtime for dp, _, fs in os.walk(d) for f in fs), default=d.stat().st_mtime)
        if newest >= now - WORKER_RUN_TTL_DAYS * DAY:
            continue
        size = _dir_bytes(d)
        stats["worker_runs_archived"] += 1
        stats["worker_runs_archived_bytes"] += size
        if dry:
            continue
        adir.mkdir(exist_ok=True)
        target = adir / f"{d.name}.tar.gz"
        tmp = target.with_name(target.name + ".tmp")
        with tarfile.open(tmp, "w:gz", compresslevel=6) as t:
            t.add(d, arcname=d.name)
        os.replace(tmp, target)
        import shutil
        shutil.rmtree(d)


def load_policy(root: Path, explicit: str | None = None) -> dict:
    """Defaults, overridden key by key by <root>/config/trace-retention.json (or --policy)."""
    policy = json.loads(json.dumps(DEFAULT_POLICY))
    path = Path(explicit) if explicit else root / "config" / "trace-retention.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return policy
    for section, values in (data or {}).items():
        if isinstance(values, dict) and isinstance(policy.get(section), dict):
            policy[section].update({k: v for k, v in values.items() if k in policy[section]})
    return policy


def _protected(root: Path) -> set[str]:
    try:
        return set((json.loads((root / "state" / "protected-paths.json").read_text(encoding="utf-8")).get("paths") or {}))
    except (OSError, ValueError):
        return set()


def turn_traces(root: Path, now: float, dry: bool, policy: dict, stats: dict, *, section: str = "turn_traces",
                subdir: str = "turn-traces", stat_prefix: str = "turn_traces") -> None:
    """Append-only daily trace files: past the window they are gzipped into archive/, never deleted.
    Also used for audit/mechanism-fires (section/subdir/stat_prefix select the policy key, folder and counters)."""
    days = (policy.get(section) or {}).get("compress_after_days")
    tdir = root / "audit" / subdir
    if not days or not tdir.is_dir():
        return
    cutoff_name = time.strftime("%Y-%m-%d", time.gmtime(now - float(days) * DAY))
    for p in sorted(tdir.glob("*.jsonl")):
        if not re.fullmatch(r"\d{4}-\d\d-\d\d\.jsonl", p.name) or p.stem >= cutoff_name:
            continue
        if now - p.stat().st_mtime < RECENT_SETTLE_SECONDS:
            continue
        stats[f"{stat_prefix}_compressed"] += 1
        stats[f"{stat_prefix}_bytes"] += _size(p)
        if dry:
            continue
        adir = tdir / "archive"
        adir.mkdir(exist_ok=True)
        target = adir / f"{p.name}.gz"
        tmp = target.with_name(target.name + ".tmp")
        raw = p.read_bytes()
        tmp.write_bytes(gzip.compress(raw, 6))
        if hashlib.sha256(gzip.decompress(tmp.read_bytes())).digest() != hashlib.sha256(raw).digest() or p.read_bytes() != raw:
            tmp.unlink(missing_ok=True)
            stats["errors"].append(f"{subdir} archive verify failed {p.name}")
            continue
        os.replace(tmp, target)
        os.utime(target, (p.stat().st_atime, p.stat().st_mtime))
        p.unlink()


def eval_results(root: Path, now: float, dry: bool, policy: dict, stats: dict) -> None:
    """Evaluation results are the evidence for every later comparison: kept in full unless explicitly configured."""
    rdir = root / "eval" / "memory-golden" / "results"
    if not rdir.is_dir():
        return
    files = [p for p in rdir.glob("*.json")]
    stats["eval_results_kept"] = len(files)
    stats["eval_results_kept_bytes"] = sum(_size(p) for p in files)
    days = (policy.get("eval_results") or {}).get("compress_after_days")
    if not days:
        return
    for p in sorted(files):
        if now - p.stat().st_mtime <= float(days) * DAY:
            continue
        stats["eval_results_compressed"] += 1
        if dry:
            continue
        raw = p.read_bytes()
        target = p.with_name(p.name + ".gz")
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(gzip.compress(raw, 6))
        if gzip.decompress(tmp.read_bytes()) != raw:
            tmp.unlink(missing_ok=True)
            stats["errors"].append(f"eval result archive verify failed {p.name}")
            continue
        os.replace(tmp, target)
        p.unlink()


def _archive_time(p: Path) -> float:
    """归档的年龄以文件名里的打包时间（如 20261007T144519Z.tar.gz）为准，取它与修改时间中较早的一个。
    2026-11-24 一次迁移把 2606 个归档的修改时间统一刷新成当天，按修改时间算，30 天删除被推迟了一个月。"""
    mtime = p.stat().st_mtime
    match = re.match(r"(\d{8}T\d{6}Z)", p.name)
    if match:
        try:
            named = calendar.timegm(time.strptime(match.group(1), "%Y%m%dT%H%M%SZ"))
            return min(mtime, float(named))
        except ValueError:
            pass
    return mtime


def worker_run_archive(root: Path, now: float, dry: bool, policy: dict, stats: dict, enable_delete: bool = False) -> None:
    """Age/size based expiry of guidance-v1/worker-runs/_archive. Lists candidates; deletes only when switched on."""
    cfg = policy.get("worker_run_archive") or {}
    adir = root / "guidance-v1" / "worker-runs" / "_archive"
    if not adir.is_dir():
        return
    items = sorted(((_archive_time(p), p) for p in adir.glob("*.tar.gz") if p.is_file()), key=lambda t: t[0])
    keep_newest = int(cfg.get("keep_newest") or 0)
    eligible = items[:-keep_newest] if keep_newest else items
    candidates: dict[str, str] = {}
    days = cfg.get("delete_after_days")
    if days:
        for mtime, p in eligible:
            if now - mtime > float(days) * DAY:
                candidates[str(p)] = f"older than {days} days"
    cap = cfg.get("max_total_gb")
    if cap:
        total = sum(_size(p) for _, p in items)
        for mtime, p in eligible:
            if total <= float(cap) * 1024 ** 3:
                break
            if str(p) not in candidates:
                candidates[str(p)] = f"archive total above {cap} GB"
            total -= _size(p)
    guarded = _protected(root)
    candidates = {k: v for k, v in candidates.items() if k not in guarded and str(Path(k).parent) not in guarded}
    stats["worker_run_archive_total_bytes"] = sum(_size(p) for _, p in items)
    stats["worker_run_archive_candidates"] = len(candidates)
    stats["worker_run_archive_candidate_bytes"] = sum(_size(Path(k)) for k in candidates)
    deleting = bool(cfg.get("delete_enabled") or enable_delete) and not dry
    stats["worker_run_archive_deletion"] = "enabled" if (cfg.get("delete_enabled") or enable_delete) else "off (list only)"
    if candidates and not dry:
        out = root / "state" / "retention-candidates.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        doc = {"schema": "ep.retention-candidates.v1", "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "area": "guidance-v1/worker-runs/_archive", "deletion": stats["worker_run_archive_deletion"],
               "candidates": [{"path": k, "reason": v, "bytes": _size(Path(k))} for k, v in sorted(candidates.items())]}
        _atomic_write(out, json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8"))
    if deleting:
        for k in candidates:
            Path(k).unlink(missing_ok=True)
            stats["worker_run_archive_deleted"] += 1



def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-slim", action="store_true", help="skip in-place slim migration of recent large files")
    ap.add_argument("--root", default=os.path.expanduser("~/.evolving-profile"))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--enable-delete", action="store_true", help="allow deleting expired worker-run archives for this run (config switch is off by default)")
    ap.add_argument("--policy", help="retention policy JSON (default <root>/config/trace-retention.json)")
    a = ap.parse_args()
    root, now = Path(a.root), time.time()
    policy = load_policy(root, a.policy)
    keys = ["last_recall_deleted", "last_recall_deleted_bytes", "last_recall_slimmed", "last_recall_slimmed_saved",
            "workspaces_archived", "workspaces_archived_saved", "workspaces_slimmed", "workspaces_slimmed_saved",
            "workspace_archives_deleted", "workspace_archives_deleted_bytes", "receipts_archived", "receipts_archived_bytes",
            "worker_runs_archived", "worker_runs_archived_bytes",
            "turn_traces_compressed", "turn_traces_bytes", "mechanism_fires_compressed", "mechanism_fires_bytes",
            "eval_results_compressed", "worker_run_archive_deleted"]
    stats: dict = {k: 0 for k in keys}
    stats["errors"] = []
    dirs = {"audit/memory-route-receipts": root / "audit/memory-route-receipts", "audit/hook-output-receipts": root / "audit/hook-output-receipts", "codex/state": root / "codex/state", "process-memory/workspaces": root / "process-memory/workspaces",
            "audit/guidance-entry-receipts": root / "audit/guidance-entry-receipts", "guidance-v1/worker-runs": root / "guidance-v1/worker-runs",
            "audit/turn-traces": root / "audit/turn-traces", "audit/mechanism-fires": root / "audit/mechanism-fires", "eval/memory-golden/results": root / "eval/memory-golden/results"}
    before = {k: _dir_bytes(v) for k, v in dirs.items()}
    for name, fn in (("last_recall", lambda: last_recall(root, now, a.dry_run, not a.no_slim, stats)),
                     ("workspaces", lambda: workspaces(root, now, a.dry_run, not a.no_slim, stats)),
                     *[(f"receipts:{d.relative_to(root)}", (lambda d=d: receipts(d, now, a.dry_run, stats))) for d in RECEIPT_DIRS(root)],
                     ("worker_runs", lambda: worker_runs(root, now, a.dry_run, stats)),
                     ("turn_traces", lambda: turn_traces(root, now, a.dry_run, policy, stats)),
                     ("mechanism_fires", lambda: turn_traces(root, now, a.dry_run, policy, stats, section="mechanism_fires",
                                                            subdir="mechanism-fires", stat_prefix="mechanism_fires")),
                     ("eval_results", lambda: eval_results(root, now, a.dry_run, policy, stats)),
                     ("worker_run_archive", lambda: worker_run_archive(root, now, a.dry_run, policy, stats, a.enable_delete))):
        try:
            fn()
        except Exception as exc:  # one failing lane must not stop the others
            stats["errors"].append(f"{name}: {exc!r}")
    after = {k: _dir_bytes(v) for k, v in dirs.items()} if not a.dry_run else None
    out = {"dry_run": a.dry_run, "policy": policy, "stats": stats, "bytes_before": before, "bytes_after": after}
    print(json.dumps(out, indent=2) if a.json or True else out)
    return 1 if stats["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
