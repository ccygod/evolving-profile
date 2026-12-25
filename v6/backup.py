#!/usr/bin/env python3
"""The daily backup of an installation made by scripts/install.py: the memories, and the settings needed to read them.

    ep backup            one set in backups/daily/<time>/: database.dump (pg_dump), files.tar.gz, how-to-restore.txt

Unencrypted, readable only by this user, the newest seven are kept. A set counts only once both files were read back.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
from pathlib import Path

from . import services

KEEP = 7
# Not in the database: settings, preferences, what waits to be stored, summaries, the knowledge plane.
FOLDERS = ("profiles", "config", "state", "guidance-v1", "codex/state", "context", "catalog", "process-memory",
           "knowledge-plane", "summaries", "corrections", "task-state", "memory-os")
RESTORE = """Restore
1. Install Evolving Profile, then: ep stop
2. Unpack files.tar.gz into the .evolving-profile folder. state/setup.json in it holds the database password.
3. Install once more over it (scripts/install.sh, or scripts\\install.ps1 on Windows): the settings now match.
4. With the database of the installation running, as the connection in profiles/evolving-profile-api.env names it:
   pg_restore --clean --if-exists --no-owner --dbname=<that connection> database.dump
   pg_restore is in ~/.pg0/installation/<version>/bin.
"""


def program(name: str) -> str:
    found = shutil.which(name, path=os.pathsep.join([*services.database_programs(), os.environ.get("PATH", "")]))
    if not found:
        raise RuntimeError(f"{name} was not found; install the PostgreSQL client programs")
    return found


def add(archive: tarfile.TarFile, root: Path, folder: str, scratch: Path) -> None:
    for path in sorted((root / folder).rglob("*")):
        if not path.is_file() or path.is_symlink() or path.name.endswith(("-wal", "-shm", ".lock", ".pid")):
            continue
        source = path
        if path.suffix in (".sqlite", ".sqlite3", ".db"):
            source = scratch / "copy.sqlite"  # a plain copy of a database in use can be torn
            source.unlink(missing_ok=True)
            with sqlite3.connect(path) as live, sqlite3.connect(source) as copy:
                live.backup(copy)
            live.close()
            copy.close()
        archive.add(source, arcname=path.relative_to(root).as_posix())


def make(root: Path) -> Path:
    setup = services.read_setup(root)
    daily = root / "backups" / "daily"
    daily.mkdir(parents=True, exist_ok=True)
    os.chmod(root / "backups", 0o700)
    with tempfile.TemporaryDirectory(dir=daily, prefix="unfinished-") as name:
        folder = Path(name)
        dump = folder / "database.dump"
        env = {**os.environ, **services.database_env(setup)}
        subprocess.run([program("pg_dump"), "--format=custom", f"--file={dump}"], env=env, check=True, capture_output=True, text=True)
        listing = subprocess.run([program("pg_restore"), "--list", str(dump)], check=True, capture_output=True, text=True).stdout
        if "memory_units" not in listing:
            raise RuntimeError("the dump does not contain the memories")
        with tempfile.TemporaryDirectory() as scratch, tarfile.open(folder / "files.tar.gz", "w:gz") as archive:
            for part in FOLDERS:
                add(archive, root, part, Path(scratch))
            archive.add(root / "codex.json", arcname="codex.json")
        with tarfile.open(folder / "files.tar.gz") as archive:
            if "state/setup.json" not in archive.getnames():
                raise RuntimeError("the file archive is incomplete")
        (folder / "how-to-restore.txt").write_text(RESTORE, encoding="utf-8")
        target = daily / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copytree(folder, target)
    for path in target.iterdir():
        os.chmod(path, 0o600)
    for old in sorted(path for path in daily.iterdir() if path.is_dir() and path.name[0].isdigit())[:-KEEP]:
        shutil.rmtree(old)
    return target


def main() -> int:
    root = services.default_state_root()
    row = {"at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "status": "completed", "code": "backup_ok"}
    try:
        target = make(root)
        row["detail"] = f"{target} ({sum(p.stat().st_size for p in target.iterdir()) / 1e6:.0f} MB)"
    except Exception as error:  # noqa: BLE001  the receipt is what the health watch reads
        reason = getattr(error, "stderr", None) or str(error)
        row.update(status="failed", code=type(error).__name__, detail=reason.strip()[-300:])
    receipts = root / "logs" / "backup-run-receipts.jsonl"
    receipts.parent.mkdir(parents=True, exist_ok=True)
    with receipts.open("a", encoding="utf-8") as log:
        log.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(json.dumps(row, ensure_ascii=False))
    return 0 if row["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
