"""Bounded "recent executions" projections, one row per execution.

These two projections (recall traces, effectiveness receipts) used to be one JSON file each.
Every recall and every feedback event re-read, re-sorted and rewrote the whole file: about
16 MB and 25 MB written, 0.3 s and 0.5 s of CPU inside the request, to record some 60 KB.
Here an event writes only its own row. The append-only audit logs stay the source of truth,
so this file can be deleted at any time.

``path`` is still the old JSON path everywhere. The database sits beside it (``.sqlite3``);
on first use the old JSON is imported once and then left untouched, so going back to the old
code only shows a gap for the time in between.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import zlib
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

DIAGNOSTIC_MODES = {"replay", "shadow_replay", "cassette_replay"}
DIAGNOSTIC_ORIGINS = {"test_probe", "diagnostic", "fixture", "benchmark"}


def database_path(path: Path) -> Path:
    path = Path(path)
    return path.with_name(path.stem + ".sqlite3")


def _rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in (value if isinstance(value, list) else [value]) if isinstance(row, dict)]


def _columns(key: str, value: Any) -> tuple:
    rows = _rows(value)
    diagnostic = any(row.get("execution_mode") in DIAGNOSTIC_MODES or row.get("prompt_origin") in DIAGNOSTIC_ORIGINS
                     for row in rows)
    at = max((str(row.get("at") or "") for row in rows), default="")
    hook = next((str(row["hook_invocation_id"]) for row in rows if row.get("hook_invocation_id")), "")
    body = zlib.compress(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogatepass"), 1)
    return key, at, int(diagnostic), hook, body


def _decode(body: bytes) -> Any:
    return json.loads(zlib.decompress(body).decode("utf-8", "surrogatepass"))


def _legacy(path: Path) -> dict[str, Any]:
    try:
        entries = json.loads(Path(path).read_text(encoding="utf-8")).get("entries")
    except (OSError, ValueError, AttributeError):
        return {}
    return entries if isinstance(entries, dict) else {}


_REPAIR = threading.Lock()


def _set_damaged_aside(path: Path) -> bool:
    """Move an unreadable database out of the way (one copy is kept) so the next use starts a new one.

    Only when SQLite itself says the file is damaged; a busy or full disk is not a reason."""
    target = database_path(path)
    with _REPAIR:
        try:
            with closing(sqlite3.connect(target, timeout=5)) as connection:
                if connection.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok":
                    return True  # another thread has already replaced it
        except sqlite3.OperationalError:
            return False
        except sqlite3.DatabaseError:
            pass
        try:
            target.replace(target.with_name(target.name + ".damaged"))
            for suffix in ("-wal", "-shm"):
                target.with_name(target.name + suffix).unlink(missing_ok=True)
        except OSError:
            return False
        return True


def _damaged(error: sqlite3.Error) -> bool:
    # "malformed" / "not a database" are plain DatabaseError; locked, full and read-only are OperationalError.
    return type(error) is sqlite3.DatabaseError


def _open(path: Path) -> sqlite3.Connection:
    """Open the projection. Switching a new file to WAL does not wait for other connections, so when
    several first users create it at once the losers see "locked"; they try again."""
    deadline = time.monotonic() + 5
    while True:
        try:
            return _open_once(path)
        except sqlite3.OperationalError as error:
            if "locked" not in str(error) or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def _open_once(path: Path) -> sqlite3.Connection:
    target = database_path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    connection = sqlite3.connect(target, timeout=5, isolation_level=None)
    try:
        if connection.execute("PRAGMA user_version").fetchone()[0] < 1:
            target.chmod(0o600)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("PRAGMA user_version").fetchone()[0] < 1:
                connection.execute("CREATE TABLE entries(id TEXT PRIMARY KEY, at TEXT NOT NULL, diagnostic INTEGER NOT NULL,"
                                   " hook_id TEXT NOT NULL, body BLOB NOT NULL)")
                connection.execute("CREATE INDEX entries_recent ON entries(diagnostic, at)")
                connection.execute("CREATE INDEX entries_hook ON entries(hook_id)")
                connection.executemany("INSERT OR REPLACE INTO entries VALUES(?,?,?,?,?)",
                                       [_columns(str(key), value) for key, value in _legacy(path).items()])
                connection.execute("PRAGMA user_version=1")
            connection.execute("COMMIT")
        # The audit log is the record; losing the last row of a projection in a power cut is harmless.
        connection.execute("PRAGMA synchronous=NORMAL")
    except BaseException:
        connection.close()
        raise
    return connection


def upsert(path: Path, key: str, update: Callable[[Any], Any], *, keep: int) -> None:
    """Replace one entry with ``update(current or None)``; keep the newest ``keep`` real and ``keep`` diagnostic ones."""
    try:
        _upsert(path, key, update, keep)
    except sqlite3.DatabaseError as error:
        if not (_damaged(error) and _set_damaged_aside(path)):
            raise
        _upsert(path, key, update, keep)


def _upsert(path: Path, key: str, update: Callable[[Any], Any], keep: int) -> None:
    with closing(_open(path)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            found = connection.execute("SELECT body FROM entries WHERE id=?", (key,)).fetchone()
            connection.execute("INSERT OR REPLACE INTO entries VALUES(?,?,?,?,?)",
                               _columns(key, update(_decode(found[0]) if found else None)))
            for lane in (0, 1):  # a replay burst must not evict real turns
                connection.execute("DELETE FROM entries WHERE diagnostic=? AND id NOT IN"
                                   " (SELECT id FROM entries WHERE diagnostic=? ORDER BY at DESC, id LIMIT ?)",
                                   (lane, lane, max(1, int(keep))))
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:  # a full disk makes SQLite roll back by itself
                connection.execute("ROLLBACK")
            raise


def iterate(path: Path, ids: Iterable[str] | None = None, *, hooks: bool = False) -> Iterator[tuple[str, Any]]:
    """(id, entry), newest first; one entry in memory at a time. ``hooks`` also matches the hook invocation id."""
    wanted = None if ids is None else {str(value) for value in ids if str(value)}
    if wanted is not None and not wanted:
        return
    if not database_path(path).exists():
        entries = _legacy(path)
        for key, value in sorted(entries.items(), key=lambda pair: _columns(*pair)[1], reverse=True):
            if wanted is None or key in wanted or (hooks and _columns(key, value)[3] in wanted):
                yield key, value
        return
    with closing(_open(path)) as connection:
        if wanted is None:
            keys = [row[0] for row in connection.execute("SELECT id FROM entries ORDER BY at DESC, id")]
        else:
            keys = [row[0] for row in connection.execute("SELECT id, hook_id FROM entries ORDER BY at DESC, id")
                    if row[0] in wanted or (hooks and row[1] in wanted)]
        for key in keys:
            found = connection.execute("SELECT body FROM entries WHERE id=?", (key,)).fetchone()
            if found:
                yield key, _decode(found[0])


def get(path: Path, key: str) -> Any:
    return next((value for _, value in iterate(path, [key])), None)
