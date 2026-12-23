#!/usr/bin/env python3
"""Restore the newest complete backup for real, next to the live system, and prove that it is usable.

pg_restore --list or a checksum only shows that a file is readable. This starts an empty PostgreSQL of its
own in a new directory, restores the whole database into it, compares it with the live one (read only),
runs a full-text and a vector query, then restores the capture store, the data sidecars and opens the
rebuild kit. Everything it created is removed again, whatever happened.

    ep-restore-drill.py                   run now, from the second disk when it is connected, else the local set
    ep-restore-drill.py --source local    run now from the local set
    ep-restore-drill.py --if-due          what the v6 daemon calls every hour: runs once per 30 days, and puts it
                                          off while a backup runs or is near, the machine is busy, on battery or
                                          short of memory, or the second disk is away (the last two for 7 days)

It can not reach the live database with a write: live queries are read-only sessions, and before every restore
or query on the copy `assert_scratch` demands our own port, database name, data directory and server process.
Directories are deleted only when they carry the marker this script wrote.

Report: control-plane/restore-drill.json (counts, timings and verdicts; no contents, no secrets).
exit codes: 0 passed, not due or postponed; 1 the backup did not pass; 3 could not run.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import getpass
import gzip
import hashlib
import importlib.util
import json
import os
import plistlib
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
RECEIPT = "restore-drill.json"
PREFIX, MARKER = "ep-restore-drill-", ".ep-restore-drill"
LIVE_PORT, LIVE_DB, SCRATCH_DB = 15432, "evolving_profile", "ep_restore_drill"
# The roles RESTORE.txt in the rebuild kit says to create. A dump that needs another one fails here first.
ADMIN_ROLE, APP_ROLE = "evolving_profile_admin", "evolving_profile"
KEYCHAIN_SERVICE = "evolving-profile-backup-key-v1"
OPENSSL_DECRYPT = ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-md", "sha256"]

PERIOD_DAYS, RETRY_HOURS, PATIENCE_DAYS = 30, 24, 7
BACKUP_QUIET_MINUTES = 90          # do not start this close to a scheduled backup
BUSY_LOAD_PER_CPU = 0.6
SPACE_FACTOR = 3
TIME_LIMIT_SECONDS = 5400          # below the daemon's own timeout, so that the cleanup always gets to run
SAMPLE = 500
# Rows written while the snapshot was being taken can carry an earlier created_at.
SNAPSHOT_SLACK = dt.timedelta(minutes=5)
KEY_TABLES = ("public.documents", "public.chunks", "public.memory_units", "public.memory_links", "public.entities",
              "public.unit_entities", "public.banks", "public.mental_models", "ep_events.events")
# Background jobs (supersession, consolidation, hygiene) write these without touching updated_at, so a difference
# to the live row is counted, not a failure. In metadata that goes for every key but the ones that say where a
# memory comes from.
DERIVED_COLUMNS = {"consolidated_at", "consolidation_failed_at", "observation_scopes", "proof_count", "search_vector",
                   "search_vector_cjk_v1", "superseded_by_id", "supersession_scope", "text_signals"}
PROVENANCE_KEYS = {f"metadata.{k}" for k in (
    "source_quote", "source_start", "source_end", "source_content_sha256", "original_source_content_sha256",
    "source_document_id", "content_sha256", "retained_at", "session_ids")}
KIT_MEMBERS = {"KIT.json", "RESTORE.txt", "post-restore.sql"}


class CheckFailed(Exception):
    """The backup did not pass."""


class NotRun(Exception):
    """Nothing was learned about the backup."""


class Stopped(BaseException):
    """Asked to stop (signal or time limit); passes through `except Exception`."""


def sibling(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


second_disk = sibling("backup_second_disk", "backup-second-disk.py")


def utc(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(time.time() if ts is None else ts, dt.timezone.utc).isoformat(timespec="seconds")


def first_error(stderr: str) -> str:
    """One line of a PostgreSQL error. The lines after it, and long quoted values in it, can hold private text."""
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    line = next((x for x in lines if "error:" in x.lower()), lines[0] if lines else "no message")
    return re.sub(r"([\"'])[^\"']{40,}(\1|$)", r"\1…\1", line)[:200]


# ---------------------------------------------------------------- which backup
def choose_backup(state_root: Path, want: str = "auto") -> dict:
    """The newest complete set: from the second disk when it is connected, else the local one."""
    candidates = []
    if want in ("auto", "second_disk"):
        mount = second_disk_mount(state_root)
        if mount:
            candidates.append(("second_disk", mount))
    if want in ("auto", "local"):
        candidates.append(("local", local_backup_root(state_root)))
    for source, root in candidates:
        sets = second_disk.complete_sets(root / "daily")
        if sets:
            stamp = list(sets)[-1]
            return {"source": source, "root": root, "stamp": stamp, "files": {f.name: f for f in sets[stamp]}}
    raise NotRun("no complete backup set found" if want != "second_disk" else "the second disk is not connected or holds no set")


def local_backup_root(state_root: Path) -> Path:
    try:
        root = json.loads((state_root / "config/backup-settings.json").read_text())["local"]["root"]
    except (FileNotFoundError, KeyError):
        root = None
    return Path(str(root).replace("$HOME", str(Path.home()))).expanduser() if root else state_root / "backups/managed"


def second_disk_config(state_root: Path) -> dict:
    try:
        cfg = json.loads((state_root / "config/backup-second-disk.json").read_text())
    except FileNotFoundError:
        return {}
    return cfg if cfg.get("enabled") else {}


def second_disk_mount(state_root: Path) -> Path | None:
    cfg = second_disk_config(state_root)
    if not cfg:
        return None
    try:
        return second_disk.volume_mount(cfg["volume_uuid"]) / (cfg.get("directory") or "EP-Backups")
    except second_disk.Missing:
        return None


def part(backup: dict, kind: str) -> Path:
    suffix = {"database": "db-{}.dump", "capture": "capture-{}.sqlite.gz.enc", "sidecars": "config-{}.cas-set.enc",
              "manifest": "config-{}.data-manifest.json", "kit": "config-{}.rebuild-kit.enc"}[kind]
    name = "evolving-profile-" + suffix.format(backup["stamp"])
    if name not in backup["files"]:
        raise CheckFailed(f"the set has no {kind} file")
    return backup["files"][name]


def verify_checksums(backup: dict) -> dict:
    files = backup["files"]
    sums = second_disk.expected_sums(list(files.values()))
    if not sums:
        raise CheckFailed("the set has no checksum list")
    missing = sorted(set(sums) - set(files))
    if missing:
        raise CheckFailed(f"listed but missing: {', '.join(missing)}")
    unlisted = sorted(n for n in files if n not in sums and not n.startswith("SHA256SUMS-") and not n.endswith(".ok"))
    if unlisted:
        raise CheckFailed(f"not in the checksum list: {', '.join(unlisted)}")
    bad = sorted(n for n, value in sums.items() if second_disk.digest(files[n], uncached=True) != value)
    if bad:
        raise CheckFailed(f"checksum mismatch: {', '.join(bad)}")
    return {"files": len(sums), "bytes": sum(files[n].stat().st_size for n in sums)}


# ---------------------------------------------------------------- databases
class Db:
    """One database reached through psql; `env` holds the whole address, so nothing shows up in `ps`."""

    def __init__(self, psql: Path, env: dict[str, str]):
        self.psql, self.env = psql, env

    def text(self, query: str, timeout: int = 300, **variables: str) -> str:
        sets = [x for k, v in variables.items() for x in ("-v", f"{k}={v}")]
        # Through stdin: psql substitutes :'name' there, and not in -c.
        done = subprocess.run([str(self.psql), "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", *sets, "-f", "-"],
                              input=query, env=self.env, capture_output=True, text=True, timeout=timeout)
        if done.returncode:
            raise RuntimeError(first_error(done.stderr))
        return done.stdout.strip()

    def rows(self, query: str, **variables: str) -> list[dict]:
        return json.loads(self.text(f"SELECT coalesce(json_agg(t), '[]'::json) FROM ({query}) t;", **variables))


def clean_env(**extra: str) -> dict[str, str]:
    """No inherited PG* setting may ever point a command of this script at another server."""
    return {**{k: v for k, v in os.environ.items() if not k.startswith("PG")}, "PGCONNECT_TIMEOUT": "10", **extra}


SESSION = "-c TimeZone=UTC -c DateStyle=ISO,MDY -c IntervalStyle=postgres -c extra_float_digits=1"


def live_env(state_root: Path) -> dict[str, str]:
    url = None
    for line in (state_root / "profiles/evolving-profile-api.env").read_text(errors="replace").splitlines():
        m = re.match(r"\s*(?:export\s+)?EVOLVING_PROFILE_API_DATABASE_URL\s*=\s*(.*)$", line)
        if m:
            url = m.group(1).strip().strip("'\"")
    if not url:
        raise NotRun("the profile names no database")
    u = urllib.parse.urlparse(url.replace("postgresql+asyncpg", "postgresql", 1))
    env = clean_env(PGHOST=u.hostname or "127.0.0.1", PGPORT=str(u.port or 5432), PGDATABASE=(u.path or "/").lstrip("/"),
                    PGOPTIONS=f"-c default_transaction_read_only=on -c statement_timeout=120000 {SESSION}")
    if u.username:
        env["PGUSER"] = urllib.parse.unquote(u.username)
    if u.password:
        env["PGPASSWORD"] = urllib.parse.unquote(u.password)
    return env


def open_live(psql: Path, state_root: Path) -> tuple[Db, dict]:
    try:
        live = Db(psql, live_env(state_root))
        info = live.rows("SELECT current_database() AS name, current_setting('transaction_read_only') AS read_only, "
                         "pg_database_size(current_database()) AS bytes, pg_postmaster_start_time() AS started")[0]
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise NotRun(f"the live database does not answer: {type(exc).__name__}") from exc
    if info["name"] != LIVE_DB or info["read_only"] != "on":
        raise NotRun("the live connection is not a read-only session on the expected database")
    return live, info


def pg_bin_dir(home: Path | None = None) -> Path:
    """The binaries the live server runs from; without its launchd job, the newest installed ones."""
    home = home or Path.home()
    try:
        job = plistlib.loads((home / "Library/LaunchAgents/com.evolving-profile.postgres.plist").read_bytes())
        found = [Path(job["ProgramArguments"][0]).parent]
    except (OSError, KeyError, IndexError, plistlib.InvalidFileException):
        found = sorted(home.glob(".pg0/installation/*/bin"), key=lambda p: [int(n) for n in re.findall(r"\d+", p.parent.name)])
    if not found or not all((found[-1] / tool).is_file() for tool in ("initdb", "postgres", "pg_restore", "psql")):
        raise NotRun("no complete PostgreSQL installation found")
    return found[-1]


def free_port(taken: set[int]) -> int:
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in taken:
            return port


class Scratch:
    """A throwaway PostgreSQL server inside `work`, started and stopped as our own child process."""

    def __init__(self, bin_dir: Path, work: Path, live_port: int):
        self.bin, self.work, self.live_port = bin_dir, work, live_port
        self.data = work / "pgdata"
        self.port = free_port({LIVE_PORT, live_port})
        self.proc: subprocess.Popen | None = None
        self.password = secrets.token_hex(24)
        self.env = clean_env(PGHOST="127.0.0.1", PGPORT=str(self.port), PGUSER=ADMIN_ROLE, PGPASSWORD=self.password,
                             PGDATABASE=SCRATCH_DB, PGOPTIONS=SESSION, LC_ALL="C.UTF-8")
        self.db = Db(bin_dir / "psql", self.env)

    def start(self) -> None:
        pw = self.work / "pw"
        with open(os.open(pw, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(self.password)
        try:
            run([self.bin / "initdb", "-D", self.data, "-U", ADMIN_ROLE, "--pwfile", pw, "--auth=scram-sha-256",
                 "--encoding=UTF8", "--locale=C.UTF-8", "--no-sync"], self.env)
        finally:
            pw.unlink()
        # Durability is worthless here and costs disk writes. No Unix socket: nothing can collide with another server's.
        settings = {"listen_addresses": "127.0.0.1", "unix_socket_directories": "", "max_connections": "20",
                    "shared_buffers": "128MB", "maintenance_work_mem": "256MB", "work_mem": "32MB", "jit": "off",
                    "fsync": "off", "synchronous_commit": "off", "full_page_writes": "off", "wal_level": "minimal",
                    "max_wal_senders": "0", "max_wal_size": "2GB", "autovacuum": "off", "random_page_cost": "1.1",
                    "max_parallel_maintenance_workers": "1", "logging_collector": "off"}
        with (self.work / "pg.log").open("wb") as log:
            self.proc = subprocess.Popen(
                [str(self.bin / "postgres"), "-D", str(self.data), "-p", str(self.port),
                 *(x for k, v in settings.items() for x in ("-c", f"{k}={v}"))],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=self.env)
        admin = Db(self.db.psql, {**self.env, "PGDATABASE": "postgres"})
        for _ in range(120):
            if self.proc.poll() is not None:
                raise RuntimeError("the scratch server stopped while starting")
            with contextlib.suppress(RuntimeError):  # not accepting connections yet
                admin.text("SELECT 1;")
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("the scratch server did not answer within a minute")
        admin.text(f"CREATE ROLE {APP_ROLE} LOGIN;\nCREATE DATABASE {SCRATCH_DB} OWNER {APP_ROLE} TEMPLATE template0;")

    def check(self) -> None:
        """Called before anything is written to or read from the copy."""
        seen = self.db.rows("SELECT current_setting('port')::int AS port, current_setting('data_directory') AS data_directory, "
                            "current_database() AS database")[0]
        first = (self.data / "postmaster.pid").read_text().splitlines()[0]
        assert_scratch(seen, port=self.port, work=self.work, live_port=self.live_port,
                       server_pid=int(first), child_pid=self.proc.pid if self.proc and self.proc.poll() is None else None)

    def stop(self) -> bool:
        """True when the server is gone. Only ever signals the child this object started."""
        if self.proc is None or self.proc.poll() is not None:
            return True
        for sig, wait in ((signal.SIGINT, 60), (signal.SIGQUIT, 20), (signal.SIGKILL, 10)):
            self.proc.send_signal(sig)
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(wait)
                return True
        return False


def assert_scratch(seen: dict, *, port: int, work: Path, live_port: int, server_pid: int, child_pid: int | None) -> None:
    problems = []
    if seen.get("port") != port or port in (LIVE_PORT, live_port):
        problems.append("port")
    if seen.get("database") != SCRATCH_DB:
        problems.append("database name")
    data = Path(str(seen.get("data_directory") or "/")).resolve()
    if not (work / MARKER).is_file() or work.resolve() not in data.parents:
        problems.append("data directory")
    if child_pid is None or server_pid != child_pid:
        problems.append("server process")
    if problems:
        raise RuntimeError(f"refusing to touch this server, it is not the scratch one: {', '.join(problems)}")


def run(cmd: list, env: dict[str, str] | None = None, timeout: int = TIME_LIMIT_SECONDS) -> None:
    done = subprocess.run([str(c) for c in cmd], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          errors="replace", timeout=timeout)
    if done.returncode:
        raise CheckFailed(f"{Path(str(cmd[0])).name} exit {done.returncode}: {first_error(done.stderr)}")


# ---------------------------------------------------------------- restoring, in the order RESTORE.txt gives
def restore_database(scratch: Scratch, dump: Path) -> dict:
    """Everything but the sequence values: any error in it fails the drill."""
    scratch.check()
    tool = str(scratch.bin / "pg_restore")
    listed = subprocess.run([tool, "--list", str(dump)], env=scratch.env, capture_output=True, text=True, timeout=300)
    if listed.returncode:
        raise CheckFailed(f"the dump has no readable table of contents: {first_error(listed.stderr)}")
    lines = [x for x in listed.stdout.splitlines() if x and not x.startswith(";")]
    values = [x for x in lines if " SEQUENCE SET " in x]
    (scratch.work / "values.list").write_text("\n".join(values) + "\n")
    (scratch.work / "rest.list").write_text("\n".join(x for x in lines if x not in values) + "\n")
    run([tool, "--exit-on-error", "-j", "2", "-L", scratch.work / "rest.list", "-d", SCRATCH_DB, dump], scratch.env)
    return {"entries": len(lines), "bytes": scratch.db.rows("SELECT pg_database_size(current_database()) AS n")[0]["n"]}


OWNED_SEQUENCES = """SELECT format('%I.%I', sn.nspname, s.relname) AS seq, format('%I.%I', tn.nspname, t.relname) AS tab, quote_ident(a.attname) AS col
  FROM pg_class s JOIN pg_namespace sn ON sn.oid=s.relnamespace
  JOIN pg_depend d ON d.objid=s.oid AND d.classid='pg_class'::regclass AND d.refclassid='pg_class'::regclass AND d.deptype IN ('a','i')
  JOIN pg_class t ON t.oid=d.refobjid JOIN pg_namespace tn ON tn.oid=t.relnamespace
  JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum=d.refobjsubid WHERE s.relkind='S' ORDER BY 1"""


def restore_sequences(scratch: Scratch, dump: Path, post_restore_sql: str | None) -> dict:
    """pg_dump writes 0 for a sequence its role may not read, and restoring that is an error. The kit carries the
    script that repairs it; afterwards no sequence may hand out a number that is taken."""
    scratch.check()
    if not post_restore_sql:
        raise CheckFailed("the rebuild kit gave no post-restore.sql")
    done = subprocess.run([str(scratch.bin / "pg_restore"), "-L", str(scratch.work / "values.list"), "-d", SCRATCH_DB, str(dump)],
                          env=scratch.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    refused = judge_sequence_errors(done.returncode, done.stderr)
    scratch.db.text(post_restore_sql)
    behind = []
    owned = scratch.db.rows(OWNED_SEQUENCES)
    for s in owned:
        row = scratch.db.rows(f"SELECT (SELECT max({s['col']}) FROM {s['tab']}) AS top, last_value, is_called FROM {s['seq']}")[0]
        if row["top"] is not None and row["last_value"] + row["is_called"] <= row["top"]:
            behind.append(s["seq"])
    if behind:
        raise CheckFailed(f"sequences would repeat numbers: {', '.join(behind)}")
    return {"sequences": len(owned), "values_missing_in_dump": refused, "all_past_their_data": True}


def judge_sequence_errors(code: int, stderr: str) -> int:
    errors = [x for x in stderr.splitlines() if x.startswith("pg_restore: error:")]
    known = [x for x in errors if "setval: value 0 is out of bounds" in x]
    if len(known) != len(errors) or bool(code) != bool(errors):
        raise CheckFailed(f"sequence values do not restore: {first_error(stderr)}")
    return len(known)


# ---------------------------------------------------------------- checks on the restored database
TABLES = """SELECT n.nspname||'.'||c.relname AS name, EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid=c.oid
  AND a.attname='created_at' AND a.atttypid='timestamptz'::regtype AND NOT a.attisdropped) AS dated
  FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  WHERE c.relkind IN ('r','p') AND n.nspname IN ('public','ep_events') ORDER BY 1"""
TABLE_NAME = re.compile(r"[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*")


def count_rows(db: Db, tables: dict[str, bool], before: str) -> dict[str, int]:
    """Rows per table; where rows carry created_at, only those from before the backup."""
    if not tables:
        return {}
    if bad := [t for t in tables if not TABLE_NAME.fullmatch(t)]:
        raise RuntimeError(f"{len(bad)} table names need quoting")
    parts = [f"SELECT '{t}' AS name, count(*) AS n FROM {t}" + (" WHERE created_at <= :'before'::timestamptz" if dated else "")
             for t, dated in tables.items()]
    return {r["name"]: r["n"] for r in db.rows(" UNION ALL ".join(parts), before=before)}


def judge_counts(restored: dict[str, int], live: dict[str, int], dated: dict[str, bool]) -> dict:
    """The live system went on deleting and archiving since the backup, so the copy may hold more. Of the dated rows
    it may not hold fewer; tables without a date only have to be of the same size."""
    problems = [f"{t} is missing" for t in KEY_TABLES if t not in restored and t in live]
    exact = 0
    for table in sorted(set(restored) & set(live)):
        have, want = restored[table], live[table]
        exact += have == want
        if dated.get(table) and want - have > max(5, want * 0.001):
            problems.append(f"{table}: {want - have} of {want} earlier rows are not in the backup")
        elif abs(have - want) > 1000 and not 0.5 <= have / max(want, 1) <= 2:
            problems.append(f"{table}: {have} rows restored, {want} live")
        elif table in KEY_TABLES and want and not have:
            problems.append(f"{table} is empty")
    if problems:
        raise CheckFailed("; ".join(problems[:5]))
    return {"tables": len(restored), "tables_compared": len(set(restored) & set(live)), "tables_equal": exact,
            "only_in_live": sorted(set(live) - set(restored)), "only_in_backup": sorted(set(restored) - set(live)),
            "key_tables": {t: {"backup": restored[t], "live": live[t]} for t in KEY_TABLES if t in restored and t in live}}


def check_counts(copy: Db, live: Db, before: str) -> dict:
    ours, theirs = ({r["name"]: r["dated"] for r in db.rows(TABLES)} for db in (copy, live))
    dated = {t: ours[t] and theirs.get(t, True) for t in ours}
    return judge_counts(count_rows(copy, dated, before),
                        count_rows(live, {t: dated.get(t, d) for t, d in theirs.items()}, before), dated)


def check_objects(copy: Db, live: Db) -> dict:
    extensions = "SELECT extname AS name, extversion AS version FROM pg_extension"
    ours, theirs = ({r["name"]: r["version"] for r in db.rows(extensions)} for db in (copy, live))
    if ours != theirs:
        raise CheckFailed(f"extensions differ: {sorted(set(ours.items()) ^ set(theirs.items()))}")
    indexes = """SELECT i.indexrelid::regclass::text AS name, i.indisvalid AND i.indisready AS valid FROM pg_index i
      JOIN pg_class c ON c.oid=i.indrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname IN ('public','ep_events')"""
    here, there = ({r["name"].removeprefix("public."): r["valid"] for r in db.rows(indexes)} for db in (copy, live))
    invalid = [n for n, valid in here.items() if not valid]
    missing = set(there) - set(here)
    if invalid:
        raise CheckFailed(f"{len(invalid)} restored indexes are not valid")
    if len(missing) > max(3, len(there) * 0.1):  # a few can be newer than the backup
        raise CheckFailed(f"{len(missing)} of {len(there)} live indexes were not restored")
    return {"extensions": ours, "indexes": len(here), "invalid_indexes": 0, "indexes_only_in_live": len(missing)}


def compare_rows(live_rows: list[dict], copy_rows: list[dict]) -> dict:
    """`live_rows` have not changed since the backup, so each has to be in the copy, field by field."""
    def flat(row: dict) -> dict:
        return {**{k: v for k, v in row.items() if k != "metadata"},
                **{f"metadata.{k}": v for k, v in (row.get("metadata") or {}).items()}}

    restored = {r["id"]: flat(r) for r in copy_rows}
    missing = sum(r["id"] not in restored for r in live_rows)
    differ: dict[str, int] = {}
    for row in map(flat, live_rows):
        copy = restored.get(row["id"], row)
        for field in row.keys() | copy.keys():
            if copy.get(field) != row.get(field):
                differ[field] = differ.get(field, 0) + 1
    wrong = {f for f in differ if f in PROVENANCE_KEYS or not f.startswith("metadata.") and f not in DERIVED_COLUMNS}
    if missing or wrong:
        raise CheckFailed(f"{missing} of {len(live_rows)} sampled memories are missing, differing fields: { {f: differ[f] for f in sorted(wrong)} }")
    if not live_rows:
        raise CheckFailed("no memory older than the backup to compare")
    return {"sampled": len(live_rows), "fields_each": len(live_rows[0]) - 1, "missing": 0, "differing": 0,
            "bookkeeping_changed_since": dict(sorted(differ.items()))}


def check_sample(copy: Db, live: Db, before: str) -> dict:
    columns = "SELECT column_name AS name FROM information_schema.columns WHERE table_schema='public' AND table_name='memory_units'"
    ours, theirs = ({r["name"] for r in db.rows(columns)} for db in (copy, live))
    shared = sorted((ours & theirs) - {"id", "metadata"})
    if any(not re.fullmatch(r"[a-z0-9_]+", c) for c in shared):
        raise RuntimeError("a column name needs quoting")
    hashes = "id::text AS id, " + ", ".join(f"md5({c}::text) AS {c}" for c in shared) + (
        ", (SELECT json_object_agg(key, md5(value::text)) FROM jsonb_each(metadata)) AS metadata")
    picked = live.rows(f"SELECT {hashes} FROM public.memory_units WHERE created_at <= :'before'::timestamptz "
                       f"AND updated_at <= :'before'::timestamptz ORDER BY random() LIMIT {SAMPLE}", before=before)
    found = copy.rows(f"SELECT {hashes} FROM public.memory_units WHERE id = ANY(:'ids'::uuid[])",
                      ids="{" + ",".join(r["id"] for r in picked) + "}")
    return compare_rows(picked, found)


def check_search(copy: Db) -> dict:
    """Both queries look for a memory that is known to be there, through the index the application uses."""
    copy.text("ANALYZE public.memory_units;")
    word = copy.rows("SELECT id, quote_literal(w.lexeme) AS term FROM (SELECT id, search_vector_cjk_v1 v FROM public.memory_units "
                     "WHERE length(search_vector_cjk_v1) > 5 ORDER BY random() LIMIT 1) m, unnest(m.v) w WHERE w.lexeme !~ '[''\\\\]' ORDER BY length(w.lexeme) DESC LIMIT 1")
    near = copy.rows("SELECT id, bank_id, fact_type FROM public.memory_units WHERE embedding IS NOT NULL AND (bank_id, fact_type) = "
                     "(SELECT bank_id, fact_type FROM public.memory_units WHERE embedding IS NOT NULL GROUP BY 1, 2 ORDER BY count(*) DESC LIMIT 1) "
                     "ORDER BY random() LIMIT 1")
    if not word or not near:
        raise CheckFailed("the copy holds nothing to search for")
    text_from = "FROM public.memory_units WHERE search_vector_cjk_v1 @@ :'term'::tsquery"
    text = copy.rows(f"SELECT count(*) AS hits, coalesce(bool_or(id = :'id'::uuid), false) AS found {text_from}", **word[0])[0]
    # Literals, not parameters: the vector indexes are partial, one per bank and kind of memory.
    nearest = ("SELECT id, embedding <=> (SELECT embedding FROM public.memory_units WHERE id = :'id'::uuid) AS distance FROM public.memory_units "
               "WHERE embedding IS NOT NULL AND bank_id = :'bank_id' AND fact_type = :'fact_type' ORDER BY 2 LIMIT 10")
    vector = copy.rows(nearest, **near[0])
    plans = {"text": copy.text(f"SET enable_seqscan=off; EXPLAIN SELECT id {text_from};", **word[0]),
             "vector": copy.text(f"EXPLAIN {nearest};", **near[0])}
    return judge_search(text, vector, {k: re.findall(r"(?:Index Scan using|Bitmap Index Scan on) (\S+)", v) for k, v in plans.items()})


def judge_search(text: dict, vector: list[dict], used: dict[str, list[str]]) -> dict:
    if not text["found"]:
        raise CheckFailed("full-text search does not find a memory by a word in it")
    if not vector or vector[0]["distance"] > 1e-3:
        raise CheckFailed("vector search does not find a memory by its own vector")
    unused = [kind for kind, name in (("text", "idx_memory_units_cjk"), ("vector", "idx_mu_emb"))
              if not any(n.startswith(name) for n in used[kind])]
    if unused:
        raise CheckFailed(f"{' and '.join(unused)} search does not use its index")
    return {"text_hits": text["hits"], "vector_hits": len(vector), "indexes_used": True}


# ---------------------------------------------------------------- the encrypted parts
@contextlib.contextmanager
def backup_key(work: Path):
    """The Keychain secret in a 0600 file for exactly as long as the caller needs it."""
    path = work / "key"
    done = subprocess.run(["security", "find-generic-password", "-a", getpass.getuser(), "-s", KEYCHAIN_SERVICE, "-w"],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    if done.returncode or not done.stdout.strip():
        raise NotRun(f"the backup key could not be read from the keychain (security exit {done.returncode})")
    try:
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(done.stdout)
        yield path
    finally:
        path.unlink(missing_ok=True)


@contextlib.contextmanager
def decrypted(source: Path, key: Path):
    """The plaintext as a stream; it never touches the disk here."""
    proc = subprocess.Popen([*OPENSSL_DECRYPT, "-in", str(source), "-pass", f"file:{key}"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        yield proc.stdout
        while proc.stdout.read(1 << 20):  # tar and gzip can stop before the padding
            pass
        if proc.wait(60):
            raise CheckFailed(f"{source.name} does not decrypt")
    finally:
        proc.stdout.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def is_sqlite(path: Path) -> bool:
    with path.open("rb") as f:
        return f.read(15) == b"SQLite format 3"


def sqlite_report(path: Path) -> dict:
    with contextlib.closing(sqlite3.connect(f"{path.as_uri()}?immutable=1", uri=True)) as db:
        verdict = db.execute("PRAGMA integrity_check").fetchone()[0]
        if verdict != "ok":
            raise CheckFailed(f"{path.name} is damaged")
        names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND sql NOT LIKE 'CREATE VIRTUAL%'")]
        return {"integrity": verdict, "tables": len(names),
                "rows": sum(db.execute('SELECT count(*) FROM "{}"'.format(n.replace('"', '""'))).fetchone()[0] for n in names)}


def check_capture(backup: dict, manifest: dict, work: Path, key: Path) -> dict:
    target, h = work / "capture.sqlite", hashlib.sha256()
    try:
        with decrypted(part(backup, "capture"), key) as stream, gzip.open(stream) as plain, target.open("wb") as out:
            while block := plain.read(1 << 20):
                h.update(block)
                out.write(block)
    except (OSError, EOFError) as exc:
        raise CheckFailed(f"the capture store does not unpack ({type(exc).__name__})") from exc
    if h.hexdigest() != manifest.get("capture_snapshot_sha256"):
        raise CheckFailed("the capture store differs from the snapshot the backup recorded")
    out = {**sqlite_report(target), "bytes": target.stat().st_size, "matches_recorded_snapshot": True}
    target.unlink()
    return out


def check_sidecars(backup: dict, manifest: dict, work: Path, key: Path) -> dict:
    ep_cas = sibling("ep_cas", "ep_cas.py")
    dest, set_file = work / "sidecars", part(backup, "sidecars")
    try:
        store = ep_cas.Store(backup["root"] / "cas", key, create=False)
        store.restore_set(set_file, dest)
        rows = store.read_set(set_file)["files"]
    except Exception as exc:
        # The message can name a file; the kind of failure is what matters.
        raise CheckFailed(f"the data files do not restore: {type(exc).__name__} {str(exc).split(':')[0][:60]}") from exc
    # restore_set hashed what it wrote; this hashes what is on the disk.
    bad = sum(not (f := dest / r["archive_path"]).is_file() or f.stat().st_size != r["bytes"]
              or second_disk.digest(f, uncached=True) != r["sha256"] for r in rows)
    if bad:
        raise CheckFailed(f"{bad} of {len(rows)} restored data files differ from the manifest")
    if len(rows) != manifest.get("verified_file_count"):
        raise CheckFailed(f"{len(rows)} data files, the backup recorded {manifest.get('verified_file_count')}")
    databases = [f for f in dest.rglob("*.sqlite*") if f.is_file() and is_sqlite(f)]
    for f in databases:
        sqlite_report(f)
    return {"files": len(rows), "bytes": sum(r["bytes"] for r in rows), "mismatches": 0, "sqlite_files_intact": len(databases)}


def check_kit(backup: dict, key: Path, keep: dict | None = None) -> dict:
    """Holds secrets in the clear, so it is only read from the stream; the report gets counts, no names.
    `keep` receives the script the database restore needs."""
    hashes, extras, listing = {}, set(), {}
    try:
        with decrypted(part(backup, "kit"), key) as stream, tarfile.open(fileobj=stream, mode="r|gz") as tar:
            for member in tar:
                data = tar.extractfile(member).read()
                if member.name.startswith("home/"):
                    hashes[member.name[5:]] = hashlib.sha256(data).hexdigest()
                else:
                    extras.add(member.name)
                    if member.name == "KIT.json":
                        listing = json.loads(data)["files"]
                    elif member.name == "post-restore.sql" and keep is not None:
                        keep["sql"] = data.decode()
    except (OSError, EOFError, tarfile.TarError, ValueError, AttributeError) as exc:
        raise CheckFailed(f"the rebuild kit does not unpack ({type(exc).__name__})") from exc
    if KIT_MEMBERS - extras:
        raise CheckFailed(f"the rebuild kit lacks {', '.join(sorted(KIT_MEMBERS - extras))}")
    if not hashes or hashes != listing:
        raise CheckFailed("the rebuild kit does not match its own list")
    return {"home_files": len(hashes), "other_parts": len(extras), "matches_its_list": True}


# ---------------------------------------------------------------- work directory
def make_work(root: Path) -> Path:
    work = Path(tempfile.mkdtemp(prefix=PREFIX, dir=root)).resolve()  # 0700
    (work / MARKER).write_text(f"{os.getpid()}\n")
    return work


def remove_work(work: Path) -> bool:
    """Deletes a directory this script made, and nothing else."""
    if work.is_symlink() or not work.name.startswith(PREFIX) or not (work / MARKER).is_file() or work.stat().st_uid != os.getuid():
        raise RuntimeError("refusing to delete a directory this script did not create")
    # The marker goes last: a deletion that is cut short can be finished by the next run.
    for child in work.iterdir():
        if child.name != MARKER:
            shutil.rmtree(child) if child.is_dir() and not child.is_symlink() else child.unlink()
    (work / MARKER).unlink()
    work.rmdir()
    return not work.exists()


def sweep(root: Path) -> int:
    """Finish what a killed run left behind. The caller holds the lock, so no other run is using these."""
    swept = 0
    for work in root.glob(PREFIX + "*"):
        if work.is_symlink() or not (work / MARKER).is_file():
            continue
        with contextlib.suppress(FileNotFoundError, ValueError, IndexError):
            pid = int((work / "pgdata/postmaster.pid").read_text().splitlines()[0])
            for sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGKILL):
                if not serves(pid, work):
                    break
                os.kill(pid, sig)
                for _ in range(40):
                    if not serves(pid, work):
                        break
                    time.sleep(0.5)
            if serves(pid, work):
                raise RuntimeError("the server of an earlier run does not stop")
        remove_work(work)
        swept += 1
    return swept


def serves(pid: int, work: Path) -> bool:
    """Whether `pid` is a PostgreSQL server on the data directory inside `work` (pids get reused)."""
    command = subprocess.run(["/bin/ps", "-ww", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
    return any(f"postgres -D {base}/pgdata " in command for base in {work, work.resolve()})


@contextlib.contextmanager
def only_run(root: Path):
    with (root / (PREFIX + "lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise NotRun("another drill is running") from None
        yield


# ---------------------------------------------------------------- the drill
def drill(state_root: Path, want: str, work_root: Path, report: dict) -> None:
    """Fills `report`. Raises NotRun when nothing was learned; every other outcome is in report["status"]."""
    steps = report["steps"] = {}
    failed = report["failed_steps"] = []

    def step(name: str, fn, *args):
        started = time.monotonic()
        try:
            detail, status = fn(*args) or {}, "passed"
        except NotRun:
            raise
        except Exception as exc:
            text = str(exc) if isinstance(exc, (CheckFailed, RuntimeError)) else type(exc).__name__
            detail, status = {"error": text[:300]}, "failed"
            failed.append(name)
        except BaseException:
            steps[name] = {"status": "stopped", "seconds": round(time.monotonic() - started, 1)}
            raise
        steps[name] = {"status": status, "seconds": round(time.monotonic() - started, 1), **detail}
        return status == "passed"

    bin_dir = pg_bin_dir()
    live, before = open_live(bin_dir / "psql", state_root)
    backup = choose_backup(state_root, want)
    report["backup"] = {"stamp": backup["stamp"], "source": backup["source"]}
    need, free = SPACE_FACTOR * before["bytes"], shutil.disk_usage(work_root).free
    if free < need:
        raise NotRun(f"{free / 1e9:.0f} GB free, the drill wants {need / 1e9:.0f} GB")
    report["swept_leftovers"] = sweep(work_root)
    work = make_work(work_root)
    scratch = Scratch(bin_dir, work, int(live.env["PGPORT"]))
    try:
        with backup_key(work) as key:  # a locked keychain should show now, not after the long part
            intact = step("checksums", verify_checksums, backup)
            kept: dict[str, str] = {}
            if intact:
                step("rebuild_kit", check_kit, backup, key, kept)
        if intact:
            manifest = json.loads(part(backup, "manifest").read_text())
            snapshot = dt.datetime.fromisoformat(manifest["component_snapshots"]["postgresql"]["started_at"])
            report["backup"]["database_at"] = snapshot.isoformat(timespec="seconds")
            cut = (snapshot - SNAPSHOT_SLACK).isoformat()

            if step("start_server", scratch.start) and step("restore_database", lambda: restore_database(scratch, part(backup, "database"))):
                step("sequences", lambda: restore_sequences(scratch, part(backup, "database"), kept.get("sql")))
                step("row_counts", check_counts, scratch.db, live, cut)
                step("extensions_and_indexes", check_objects, scratch.db, live)
                step("sampled_memories", check_sample, scratch.db, live, cut)
                step("search", check_search, scratch.db)
            if scratch.stop() and scratch.data.exists():
                shutil.rmtree(scratch.data)  # makes room for the data files
            with backup_key(work) as key:
                step("capture_store", check_capture, backup, manifest, work, key)
                step("data_files", check_sidecars, backup, manifest, work, key)
    except KeyError as exc:
        steps["manifest"] = {"status": "failed", "error": f"the data manifest lacks {exc}"}
        failed.append("manifest")
    finally:
        def clean():
            stopped = scratch.stop()
            if not stopped:
                raise RuntimeError("the scratch server does not stop; its directory was kept")
            return {"server_stopped": stopped, "directory_removed": remove_work(work)}

        # The live server must be the same process as before; asked last, after ours is gone.
        step("cleanup", clean)
        step("live_untouched", lambda: live_untouched(before, live))
    report["status"] = "failed" if failed else "passed"


def live_untouched(before: dict, live: Db) -> dict:
    now = live.rows("SELECT pg_postmaster_start_time() AS started")[0]["started"]
    if now != before["started"]:
        raise RuntimeError("the live server was restarted during the drill")
    return {"running_since": now}


# ---------------------------------------------------------------- when
def next_backup_minutes(now: dt.datetime, plist: Path | None = None) -> float | None:
    """Minutes until launchd starts the next backup; None when there is no schedule to read."""
    try:
        slots = plistlib.loads((plist or Path.home() / "Library/LaunchAgents/com.evolving-profile.backup.plist")
                               .read_bytes())["StartCalendarInterval"]
    except (OSError, KeyError, plistlib.InvalidFileException):
        return None
    waits = [((s.get("Hour", now.hour) * 60 + s.get("Minute", 0)) - (now.hour * 60 + now.minute)) % 1440
             for s in (slots if isinstance(slots, list) else [slots])]
    return min(waits, default=None)


def sysctl(name: str) -> str:
    return subprocess.run(["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True, timeout=10).stdout.strip()


def not_now(state_root: Path, waited_days: float) -> str | None:
    """Why this is a bad moment, or None. The live database and the disk space are checked by the drill itself."""
    if any((state_root / "codex/state").glob("backup-*.lock")):
        return "a backup is running"
    minutes = next_backup_minutes(dt.datetime.now())
    if minutes is not None and minutes < BACKUP_QUIET_MINUTES:
        return "a backup starts soon"
    if os.getloadavg()[1] > BUSY_LOAD_PER_CPU * (os.cpu_count() or 1):
        return "the machine is busy"
    # 1 normal, 2 warning, 4 critical. This machine can sit at 2 for days, so that alone stops counting after a while.
    if int(sysctl("kern.memorystatus_vm_pressure_level") or 1) >= (2 if waited_days < PATIENCE_DAYS else 4):
        return "the machine is short of memory"
    if "Battery Power" in subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True, timeout=10).stdout:
        return "the machine runs on battery"
    if waited_days < PATIENCE_DAYS and second_disk_config(state_root) and second_disk_mount(state_root) is None:
        return "the second disk is not connected"
    return None


def is_due(last: dict, now: float) -> bool:
    return (now - (last.get("last_success_at") or 0) >= PERIOD_DAYS * 86400
            and now - (last.get("last_attempt_at") or 0) >= RETRY_HOURS * 3600)


def waiting_since(last: dict, now: float) -> float:
    if last.get("last_success_at"):
        return last["last_success_at"] + PERIOD_DAYS * 86400
    return (last.get("postponed") or {}).get("since") or now


def read_receipt(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def write_receipt(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(row, ensure_ascii=False, indent=1) + "\n")
    os.replace(tmp, path)


def postpone(path: Path, last: dict, reason: str, now: float) -> dict:
    write_receipt(path, {**last, "postponed": {"since": waiting_since(last, now), "at": utc(now), "reason": reason}})
    return {"status": "postponed", "reason": reason}


def stop_on_signals() -> None:
    def handler(number, _frame):
        for n in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGALRM):
            signal.signal(n, signal.SIG_IGN)  # once: the cleanup must not be interrupted as well
        raise Stopped("time limit reached" if number == signal.SIGALRM else f"stopped by signal {number}")

    for n in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGALRM):
        signal.signal(n, handler)


def attempt(state_root: Path, want: str, work_root: Path, receipt: Path, *, scheduled: bool, run_drill=drill) -> tuple[dict, int]:
    last, started = read_receipt(receipt), time.time()
    report = {"schema": "ep.restore-drill.v1", "at": utc(started)}
    try:
        with only_run(work_root):
            run_drill(state_root, want, work_root, report)
    except NotRun as exc:
        if scheduled and not report.get("steps"):
            return postpone(receipt, last, str(exc), started), 0
        report.update(status="not_run", detail=str(exc))
    except Stopped as exc:
        report.update(status="failed" if "time limit" in str(exc) else "interrupted", detail=str(exc))
    except Exception as exc:
        report.update(status="failed", detail=f"the drill itself broke: {type(exc).__name__}")
    failures = [f"{name}: {report['steps'][name]['error']}" for name in report.get("failed_steps", [])]
    if failures:
        report["detail"] = "; ".join(failures)[:400]
    report["seconds"] = round(time.time() - started, 1)
    # "at" and "status" always describe the last real attempt; a run that never began leaves them alone.
    kept = {k: last[k] for k in ("last_success_at", "last_success_stamp") if k in last}
    if report["status"] == "passed":
        kept = {"last_success_at": time.time(), "last_success_stamp": report["backup"]["stamp"]}
    if report["status"] != "not_run" or report.get("steps"):
        write_receipt(receipt, {**kept, "last_attempt_at": started, **report})
    return report, {"passed": 0, "not_run": 3}.get(report["status"], 1)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--state-root", type=Path, default=Path.home() / ".evolving-profile")
    ap.add_argument("--source", choices=("auto", "second_disk", "local"), default="auto")
    ap.add_argument("--if-due", action="store_true", help="run only when a month has passed and the moment is good")
    ap.add_argument("--report", type=Path, help="write the report here instead of control-plane/" + RECEIPT)
    ap.add_argument("--work-root", type=Path, default=Path(tempfile.gettempdir()))
    args = ap.parse_args()
    receipt = args.report or args.state_root / "control-plane" / RECEIPT
    if args.if_due:
        last, now = read_receipt(receipt), time.time()
        if not is_due(last, now):
            print(json.dumps({"status": "idle"}))
            return 0
        reason = not_now(args.state_root, (now - waiting_since(last, now)) / 86400)
        if reason:
            print(json.dumps(postpone(receipt, last, reason, now)))
            return 0
    os.nice(10)
    stop_on_signals()
    signal.alarm(TIME_LIMIT_SECONDS)
    report, code = attempt(args.state_root, args.source, args.work_root.resolve(), receipt, scheduled=args.if_due)
    if args.if_due:
        report = {k: report[k] for k in ("status", "reason", "detail", "backup", "seconds") if k in report}
        if code:
            print(f"restore drill {report['status']}: {report.get('detail')}", file=sys.stderr)
    print(json.dumps(report, ensure_ascii=False, indent=None if args.if_due else 1))
    return code


if __name__ == "__main__":
    sys.exit(main())
