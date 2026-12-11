#!/usr/bin/env python3
"""Prune complete EP backup sets while retaining recent successful sets."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from pathlib import Path
import re

STAMP = re.compile(r"(?:evolving-profile-(?:db|config|capture|complete)-|SHA256SUMS-)(\d{8}-\d{6})")


def backup_sets(directory: Path) -> list[tuple[datetime, list[Path]]]:
    groups: dict[str, list[Path]] = {}
    for file in directory.iterdir():
        if not file.is_file():
            continue
        match = STAMP.match(file.name)
        if match:
            groups.setdefault(match.group(1), []).append(file)
    result = []
    for stamp, files in groups.items():
        try:
            when = datetime.strptime(stamp, "%Y%m%d-%H%M%S")
        except ValueError:
            continue
        # New sets have an explicit completion marker. Legacy sets use the
        # checksum manifest as their completion record.
        if any(file.name.endswith(".partial") or ".partial." in file.name for file in files):
            continue
        complete = any(file.name.startswith("evolving-profile-complete-") or file.name.startswith("SHA256SUMS-") for file in files)
        has_artifact = any(file.name.startswith(("evolving-profile-db-", "evolving-profile-config-", "evolving-profile-capture-")) for file in files)
        if complete and has_artifact:
            result.append((when, files))
    return sorted(result, reverse=True)


def prune(directory: Path, days: int, maximum: int, minimum: int, dry_run: bool) -> list[Path]:
    sets = backup_sets(directory)
    protected = sets[:minimum]
    candidates = sets[minimum:]
    cutoff = datetime.now() - timedelta(days=days)
    removable = [(when, files) for index, (when, files) in enumerate(candidates, start=minimum) if when < cutoff or index >= maximum]
    targets = [file for _, files in removable for file in files]
    if not dry_run:
        for file in targets:
            file.unlink()
    return targets


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--days", type=int, required=True)
    parser.add_argument("--max-sets", type=int, required=True)
    parser.add_argument("--min-successful", type=int, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.days < 1 or args.max_sets < 1 or not 1 <= args.min_successful <= args.max_sets:
        parser.error("invalid retention limits")
    if not args.directory.is_dir() or args.directory.is_symlink():
        parser.error("backup directory must be a real directory")
    for file in prune(args.directory, args.days, args.max_sets, args.min_successful, args.dry_run):
        print(file)


if __name__ == "__main__":
    main()
