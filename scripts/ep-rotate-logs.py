#!/usr/bin/env python3
"""Keep EP's log directory bounded without disturbing the services that write to it.

The services append to their log files for as long as they run, so a log cannot be
renamed away from under them. A log over the size limit is copied (gzip) into
logs/archive/ and then truncated in place; the writer, which opens the file in
append mode, carries on at the new end. A log nothing has written to for a while is
simply compressed where it lies. Only the newest few archives of each log are kept.

    ep-rotate-logs.py [--dry-run]
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import shutil
import sys
import time
from pathlib import Path

LOG_DIR = Path.home() / ".evolving-profile" / "logs"
MAX_BYTES = 16 * 1024 * 1024     # rotate an active log past this size (a few busy logs must fit the logs budget)
IDLE_SECONDS = 3 * 24 * 3600     # compress a log nobody has written to for this long
IDLE_MIN_BYTES = 1024 * 1024
KEEP_ARCHIVES = 5


def plan(directory: Path, now: float) -> list[tuple[str, Path]]:
    actions = []
    for path in sorted(directory.glob("*.log")):
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_size > MAX_BYTES:
            actions.append(("rotate", path))
        elif now - stat.st_mtime > IDLE_SECONDS and stat.st_size > IDLE_MIN_BYTES:
            actions.append(("compress", path))
    return actions


def gzip_copy(source: Path, target: Path) -> None:
    temporary = target.with_suffix(target.suffix + ".tmp")
    with source.open("rb") as raw, gzip.open(temporary, "wb", compresslevel=6) as packed:
        shutil.copyfileobj(raw, packed)
    temporary.replace(target)


def prune(archive: Path, stem: str) -> int:
    old = sorted(archive.glob(stem + ".*.gz"), key=lambda p: p.stat().st_mtime, reverse=True)[KEEP_ARCHIVES:]
    for path in old:
        path.unlink()
    return len(old)


def run(directory: Path = LOG_DIR, *, now: float | None = None, dry_run: bool = False) -> dict:
    now = time.time() if now is None else now
    archive = directory / "archive"
    stamp = dt.datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M%S")
    report = {"rotated": [], "compressed": [], "freed_bytes": 0, "pruned": 0}
    for action, path in plan(directory, now):
        size = path.stat().st_size
        if dry_run:
            report["rotated" if action == "rotate" else "compressed"].append(path.name)
            continue
        archive.mkdir(exist_ok=True)
        target = archive / f"{path.stem}.{stamp}.gz"
        gzip_copy(path, target)
        if action == "rotate":
            # Truncate in place: the writer keeps its descriptor and appends at the new end.
            with path.open("r+b") as stream:
                stream.truncate(0)
            report["rotated"].append(path.name)
            report["freed_bytes"] += size
        else:
            path.unlink()
            report["compressed"].append(path.name)
            report["freed_bytes"] += size - target.stat().st_size
        report["pruned"] += prune(archive, path.stem)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    report = run(dry_run=args.dry_run)
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("ep_prune_db", Path(__file__).with_name("ep-prune-db.py"))
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            report["db_prune"] = mod.run(days=14, dry_run=args.dry_run, vacuum=True)
    except Exception as exc:
        report["db_prune_error"] = type(exc).__name__
    try:
        import importlib.util
        gspec = importlib.util.spec_from_file_location("ep_prune_graph", Path(__file__).with_name("ep-prune-graph.py"))
        if gspec and gspec.loader:
            gmod = importlib.util.module_from_spec(gspec)
            gspec.loader.exec_module(gmod)
            report["graph_prune"] = gmod.run(top_k_semantic=10, min_temporal_weight=0.75, dry_run=args.dry_run, vacuum=True)
    except Exception as exc:
        report["graph_prune_error"] = type(exc).__name__
    try:
        receipts_dir = Path.home() / ".evolving-profile" / "guidance-v1" / "instruction-receipts"
        if receipts_dir.is_dir():
            cutoff = time.time() - 7 * 24 * 3600
            old_receipts = [p for p in receipts_dir.iterdir() if p.is_file() and p.stat().st_mtime < cutoff]
            if not args.dry_run:
                for p in old_receipts:
                    p.unlink(missing_ok=True)
            report["pruned_instruction_receipts"] = len(old_receipts)
    except OSError:
        pass
    try:
        import importlib.util
        aspec = importlib.util.spec_from_file_location("ep_rotate_audit", Path(__file__).with_name("ep-rotate-audit.py"))
        if aspec and aspec.loader:
            amod = importlib.util.module_from_spec(aspec)
            aspec.loader.exec_module(amod)
            report["audit_rotate"] = amod.run(dry_run=args.dry_run)
    except Exception as exc:
        report["audit_rotate_error"] = type(exc).__name__
    try:
        # Retention registry (config/retention-registry.json); a failure here must never stop rotation.
        import importlib.util
        rspec = importlib.util.spec_from_file_location("ep_retention", Path(__file__).with_name("ep-retention.py"))
        if rspec and rspec.loader:
            rmod = importlib.util.module_from_spec(rspec)
            rspec.loader.exec_module(rmod)
            rr = rmod.run(dry_run=args.dry_run)
            report["retention"] = rr.get("totals") or rr
    except Exception as exc:
        report["retention_error"] = type(exc).__name__
    try:
        # Decompressed-rollout cache: bounded on every insert, but nothing shrinks it when the
        # disk fills up between decodes. Apply the bound here as well.
        import importlib.util
        cspec = importlib.util.spec_from_file_location(
            "ep_session_paths", Path.home() / ".evolving-profile" / "runtime" / "host-adapter" / "lib" / "session_paths.py")
        if cspec and cspec.loader and not args.dry_run:
            cmod = importlib.util.module_from_spec(cspec)
            cspec.loader.exec_module(cmod)
            report["source_cache"] = cmod.trim_source_cache()
    except Exception as exc:
        report["source_cache_error"] = type(exc).__name__
    print(("would act on" if args.dry_run else "done:"), report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
