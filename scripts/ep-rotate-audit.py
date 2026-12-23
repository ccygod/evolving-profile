#!/usr/bin/env python3
"""Keep ~/.evolving-profile/audit/*.jsonl bounded without breaking their readers or writers.

Writers (controller, MCP adapter, recall hook) open the file in append mode for every
write, so a rename is safe: the next write recreates the file. Readers only tail the files
(controller: last 1 MB; status server: last 2000-4000 lines; console: last 5000 lines),
except two that read a time window:
  * console tool-stats route reads all of mcp-tool-activity.jsonl for up to 30 days
  * status server's recall-semantic view reads the whole file for today/week/month
So a rotated file is re-seeded with its recent history (a byte tail, or the last N days)
and only the older part leaves the live file. The complete pre-rotation file is always
gzip-archived first (and verified) in audit/archive/<stem>/.

Steps for one file over its limit:
  1. snapshot size S; build the seed (recent rows of the first S bytes) in a temp file
  2. rename live -> <name>.rotating (appenders recreate live on their next write)
  3. link temp -> live (if a writer already recreated live, append the seed to it instead)
  4. settle 2 s, copy anything written to the renamed file after S onto the live file
  5. gzip the renamed file into archive/, verify the gzip reads back, then remove it
Archives older than ARCHIVE_MAX_AGE_DAYS beyond the newest KEEP_ARCHIVES are pruned.

    ep-rotate-audit.py [--dry-run] [--force NAME ...]
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

AUDIT = Path.home() / ".evolving-profile" / "audit"
MB = 1024 * 1024
KEEP_ARCHIVES = 8
ARCHIVE_MAX_AGE_DAYS = 365

# name -> (rotate_over_bytes, seed_bytes or None, seed_days or None)
POLICY = {
    "query-controller.jsonl": (200 * MB, 16 * MB, None),
    "memory-effectiveness.jsonl": (200 * MB, 16 * MB, None),
    "mcp-tool-activity.jsonl": (100 * MB, None, 35),   # console tool-stats reads up to 30 days
    "recall-semantic.jsonl": (50 * MB, None, 35),      # status server reads today/week/month
}
DEFAULT_POLICY = (50 * MB, None, 35)


def parse_at(raw: bytes):
    """Cheap timestamp pull from a row; returns epoch seconds or None."""
    try:
        row = json.loads(raw)
        stamp = row.get("at") or row.get("recorded_at") or row.get("timestamp")
        when = dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt.timezone.utc)
        return when.timestamp()
    except (ValueError, AttributeError, OverflowError):  # not JSON, not an object, no readable stamp
        return None


def build_seed(path: Path, snapshot: int, seed_bytes, seed_days, tmp: Path) -> int:
    written = 0
    with path.open("rb") as src, tmp.open("wb") as out:
        if seed_days is not None:
            cutoff = time.time() - seed_days * 86400
            keep = False
            for i, line in enumerate(src):
                if src.tell() > snapshot:
                    break
                if not line.endswith(b"\n"):
                    continue
                at = parse_at(line)
                if at is not None:
                    keep = at >= cutoff
                if keep:                      # rows with no timestamp follow their predecessor
                    out.write(line)
                    written += len(line)
        else:
            start = max(0, snapshot - (seed_bytes or 0))
            src.seek(start)
            data = src.read(snapshot - start)
            if start > 0:
                nl = data.find(b"\n")
                data = data[nl + 1:] if nl >= 0 else b""
            cut = data.rfind(b"\n")
            data = data[:cut + 1] if cut >= 0 else b""
            out.write(data)
            written = len(data)
    os.chmod(tmp, 0o600)
    return written


def gzip_verified(source: Path, target: Path) -> int:
    part = target.with_name(target.name + ".tmp")
    with source.open("rb") as raw, gzip.open(part, "wb", compresslevel=6) as packed:
        shutil.copyfileobj(raw, packed, 1024 * 1024)
    total = 0                                  # read back: gzip CRC + length must match
    with gzip.open(part, "rb") as check:
        while chunk := check.read(1024 * 1024):
            total += len(chunk)
    if total != source.stat().st_size:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"verification failed for {source.name}: {total} != {source.stat().st_size}")
    os.chmod(part, 0o600)
    part.replace(target)
    return target.stat().st_size


def finish_interrupted(path: Path, policy, stamp: str) -> dict:
    """An earlier run died (kill, power cut, full disk) after moving the file aside. The moved file is complete: give
    the live file the recent rows it is still missing, then archive the moved one as usual."""
    _, seed_bytes, seed_days = policy
    rotating = path.with_name(path.name + ".rotating")
    seed_tmp = path.with_name(path.name + ".seed")
    seed_size = build_seed(rotating, rotating.stat().st_size, seed_bytes, seed_days, seed_tmp)
    present = set()
    torn = False
    if path.exists():
        with path.open("rb") as live:
            for line in live:
                present.add(hashlib.sha256(line).digest())
                torn = not line.endswith(b"\n")   # the copy stopped inside a row
    added = 0
    with seed_tmp.open("rb") as seed, path.open("ab") as live:
        for line in seed:
            if hashlib.sha256(line).digest() not in present:
                live.write((b"\n" if torn else b"") + line)
                torn = False
                added += len(line)
    os.chmod(path, 0o600)
    seed_tmp.unlink(missing_ok=True)
    archive_dir = AUDIT / "archive" / path.stem
    archive_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(archive_dir, 0o700)
    for part in archive_dir.glob("*.gz.tmp"):
        part.unlink()
    size = rotating.stat().st_size
    target = archive_dir / f"{path.stem}.{stamp}-resumed.jsonl.gz"
    packed = gzip_verified(rotating, target)
    rotating.unlink()
    return {"file": path.name, "resumed": True, "archived_bytes": size, "archive": str(target),
            "archive_gz_bytes": packed, "seed_bytes": seed_size, "restored_bytes": added}


def rotate_one(path: Path, policy, stamp: str) -> dict:
    _, seed_bytes, seed_days = policy
    snapshot = path.stat().st_size
    archive_dir = AUDIT / "archive" / path.stem
    archive_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(archive_dir, 0o700)
    seed_tmp = path.with_name(path.name + ".seed")
    rotating = path.with_name(path.name + ".rotating")
    seed_size = build_seed(path, snapshot, seed_bytes, seed_days, seed_tmp)
    os.rename(path, rotating)
    try:
        os.link(seed_tmp, path)
        seeded = "linked"
    except FileExistsError:                    # a writer recreated the file in the gap
        with path.open("ab") as live, seed_tmp.open("rb") as seed:
            shutil.copyfileobj(seed, live)
        seeded = "appended"
    seed_tmp.unlink(missing_ok=True)
    time.sleep(2)                              # let any writer holding the old inode finish
    late = 0
    with rotating.open("rb") as old:
        old.seek(snapshot)
        tail = old.read()
    if tail:
        with path.open("ab") as live:
            live.write(tail)
        late = len(tail)
    target = archive_dir / f"{path.stem}.{stamp}.jsonl.gz"
    packed = gzip_verified(rotating, target)
    rotating.unlink()
    return {"file": path.name, "archived_bytes": snapshot + late, "archive": str(target),
            "archive_gz_bytes": packed, "seed_bytes": seed_size, "late_bytes": late, "seed_mode": seeded}


def prune() -> list[str]:
    removed = []
    base = AUDIT / "archive"
    if not base.is_dir():
        return removed
    cutoff = time.time() - ARCHIVE_MAX_AGE_DAYS * 86400
    for sub in base.iterdir():
        files = sorted(sub.glob("*.jsonl.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[KEEP_ARCHIVES:]:
            if old.stat().st_mtime < cutoff:
                old.unlink()
                removed.append(old.name)
    return removed


def run(*, dry_run: bool = False, force=()) -> dict:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    report = {"rotated": [], "skipped_small": 0, "pruned": [], "errors": []}
    for left in sorted(AUDIT.glob("*.jsonl.rotating")):   # first, so that a file without a live copy is seen too
        path = left.with_name(left.name[:-len(".rotating")])
        if dry_run:
            report["rotated"].append({"file": path.name, "resumed": True, "dry_run": True})
            continue
        try:
            report["rotated"].append(finish_interrupted(path, POLICY.get(path.name, DEFAULT_POLICY), stamp))
        except Exception as exc:
            report["errors"].append(f"{path.name}: {type(exc).__name__}: {exc}")
    for path in sorted(AUDIT.glob("*.jsonl")):
        if path.with_name(path.name + ".rotating").exists():
            continue                           # could not be finished above: already in errors
        policy = POLICY.get(path.name, DEFAULT_POLICY)
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size <= policy[0] and path.name not in force:
            report["skipped_small"] += 1
            continue
        if dry_run:
            report["rotated"].append({"file": path.name, "bytes": size, "dry_run": True})
            continue
        try:
            report["rotated"].append(rotate_one(path, policy, stamp))
        except Exception as exc:               # never leave the live file missing
            report["errors"].append(f"{path.name}: {type(exc).__name__}: {exc}")
    if not dry_run:
        report["pruned"] = prune()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", nargs="*", default=[])
    args = parser.parse_args()
    report = run(dry_run=args.dry_run, force=set(args.force))
    print(json.dumps({"audit_rotate": report}, ensure_ascii=False))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
