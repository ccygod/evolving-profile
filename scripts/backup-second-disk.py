#!/usr/bin/env python3
"""Copy every complete backup set to a second physical disk and prove the copy by reading it back.

Runs at the end of evolving-profile-backup.zsh. Copies only: the backup set itself is never changed, and a
missing disk never fails the backup. Configuration, ``config/backup-second-disk.json``:

    {"enabled": true, "volume_uuid": "...", "directory": "EP-Backups", "keep_sets": 14}

The disk is found by its volume UUID, so a renamed disk still works and another disk with the same name
(or an empty mount point on the internal disk) is never written to.

exit codes: 0 done or not configured, 3 disk not connected, 1 failed.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import plistlib
import re
import subprocess
import sys
import time
from pathlib import Path

SET_FILE = re.compile(r"^(?:evolving-profile-(?:db|config|capture|complete)-|SHA256SUMS-)(\d{8}-\d{6})(?:\.|$)")
MARKER = "evolving-profile-complete-{}.ok"
F_NOCACHE = getattr(fcntl, "F_NOCACHE", 48)
RECEIPT = "backup-second-disk.json"


class Missing(Exception):
    """The second disk is not connected."""


def volume_mount(uuid: str) -> Path:
    done = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", uuid], capture_output=True, timeout=60)
    info = plistlib.loads(done.stdout) if done.returncode == 0 and done.stdout else {}
    mount = info.get("MountPoint")
    if info.get("VolumeUUID", "").upper() != uuid.upper() or not mount or not os.path.ismount(mount):
        raise Missing(f"volume {uuid} is not mounted")
    return Path(mount)


def digest(path: Path, *, uncached: bool = False) -> str:
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as f:
        if uncached:  # read back from the disk itself, not from the memory the copy just went through
            fcntl.fcntl(f.fileno(), F_NOCACHE, 1)
        while block := f.read(1 << 22):
            h.update(block)
    return h.hexdigest()


def copy_verified(src: Path, dst: Path) -> str:
    """Copy through a temporary name, flush, read back, then rename: a pulled cable never leaves a file
    that looks complete. Returns the SHA-256 of the source."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp")
    h = hashlib.sha256()
    with open(src, "rb") as r, open(tmp, "wb") as w:
        while block := r.read(1 << 22):
            h.update(block)
            w.write(block)
        w.flush()
        os.fsync(w.fileno())
    if digest(tmp, uncached=True) != h.hexdigest():
        tmp.unlink()
        raise OSError(f"read-back mismatch: {dst.name}")
    os.replace(tmp, dst)
    return h.hexdigest()


def complete_sets(directory: Path) -> dict[str, list[Path]]:
    groups: dict[str, list[Path]] = {}
    if directory.is_dir():
        for f in directory.iterdir():
            match = SET_FILE.match(f.name)
            if match and f.is_file() and ".partial" not in f.name:
                groups.setdefault(match.group(1), []).append(f)
    return {s: files for s, files in sorted(groups.items()) if any(f.name == MARKER.format(s) for f in files)}


def expected_sums(files: list[Path]) -> dict[str, str]:
    for f in files:
        if f.name.startswith("SHA256SUMS-"):
            rows = (line.split(None, 1) for line in f.read_text().splitlines() if line.strip())
            return {name.strip().lstrip("*"): value for value, name in rows}
    return {}


def copy_objects(source: Path, target: Path) -> dict:
    """Content-addressed chunks: same name means same content, so only missing ones are copied."""
    new = size = 0
    for d in sorted((source / "objects").iterdir()):
        if not d.is_dir():
            continue
        have = {f.name: f.stat().st_size for f in (target / "objects" / d.name).iterdir()} \
            if (target / "objects" / d.name).is_dir() else {}
        for f in d.iterdir():
            if f.name.startswith(".") or have.get(f.name) == f.stat().st_size:
                continue
            copy_verified(f, target / "objects" / d.name / f.name)
            new += 1
            size += f.stat().st_size
    copy_verified(source / "store.json", target / "store.json")
    return {"new_objects": new, "new_object_bytes": size}


def run(state_root: Path, mount: Path, directory: str, keep: int) -> dict:
    source = state_root / "backups" / "managed"
    if os.stat(mount).st_dev == os.stat(source).st_dev:
        raise ValueError("the second copy would land on the same disk")
    if not directory or Path(directory).is_absolute() or ".." in Path(directory).parts:
        raise ValueError("directory must be a relative path inside the volume")
    target = mount / directory
    sets, there = complete_sets(source / "daily"), complete_sets(target / "daily")
    if not sets:
        raise ValueError("no complete local backup set")
    # Chunks first: a set on the second disk always has every chunk it needs.
    out = copy_objects(source / "cas", target / "cas") if (source / "cas" / "store.json").is_file() else {}
    copied = []
    for stamp in list(sets)[-keep:]:
        if stamp in there:
            continue
        sums = expected_sums(sets[stamp])
        marker = MARKER.format(stamp)
        for f in sorted(sets[stamp], key=lambda p: p.name == marker):  # the completion marker goes last
            value = copy_verified(f, target / "daily" / f.name)
            if sums.get(f.name, value) != value:
                raise ValueError(f"local backup file does not match its checksum: {f.name}")
        copied.append(stamp)
    there = complete_sets(target / "daily")
    removed = list(there)[:-keep]
    for stamp in removed:  # only sets this tool wrote; the marker first, so a half-removed set never looks complete
        for f in sorted(there[stamp], key=lambda p: p.name != MARKER.format(stamp)):
            f.unlink()
    left = [s for s in there if s not in removed]
    return {**out, "copied": copied, "removed": removed, "sets": left, "latest": left[-1], "target": str(target)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--state-root", type=Path, default=Path.home() / ".evolving-profile")
    root = ap.parse_args().state_root
    try:
        cfg = json.loads((root / "config" / "backup-second-disk.json").read_text())
    except FileNotFoundError:
        cfg = {}
    if not cfg.get("enabled"):
        print(json.dumps({"status": "not_configured"}))
        return 0
    receipt = root / "control-plane" / RECEIPT
    try:
        last = json.loads(receipt.read_text())
    except (OSError, ValueError):
        last = {}
    started, code = time.time(), 0
    try:
        row = {"status": "completed", **run(root, volume_mount(cfg["volume_uuid"]), cfg.get("directory") or "EP-Backups",
                                            max(2, int(cfg.get("keep_sets", 14))))}
        row["last_success_at"] = time.time()
    except Missing as exc:
        row, code = {"status": "disk_not_connected", "detail": str(exc)}, 3
    except Exception as exc:  # reported in the receipt, the log and the exit code
        row, code = {"status": "failed", "detail": f"{type(exc).__name__}: {str(exc)[:200]}"}, 1
    row = {**{k: last[k] for k in ("last_success_at", "latest") if k in last}, **row,
           "schema": "ep.backup-second-disk.v1", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "seconds": round(time.time() - started, 1)}
    receipt.parent.mkdir(parents=True, exist_ok=True)
    tmp = receipt.with_name(receipt.name + ".tmp")
    tmp.write_text(json.dumps(row, ensure_ascii=False, indent=1) + "\n")
    os.replace(tmp, receipt)
    print(json.dumps(row, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
