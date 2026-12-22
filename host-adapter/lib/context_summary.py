"""Evidence-preserving Session/Project context summaries.

Context is a navigation and disambiguation layer, not a Bank fact lane.  The
module is deliberately deterministic: model-generated summaries may be used
as seeds later, but this layer only bounds, groups, and records provenance.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
import re
import hashlib
import sqlite3
from . import context_index_store as store
from . import platform_lock as fcntl
import threading
from collections import OrderedDict
from contextlib import contextmanager
from functools import wraps


_INDEX_LOCKS = {}
_INDEX_LOCKS_GUARD = threading.Lock()
_INDEX_ACTIVE = threading.local()


@contextmanager
def context_index_lock(path):
    """Serialize whole index transactions across workers/processes."""
    key = str(Path(path).expanduser().resolve())
    with _INDEX_LOCKS_GUARD:
        mutex = _INDEX_LOCKS.setdefault(key, threading.RLock())
    with mutex:
        active = getattr(_INDEX_ACTIVE, 'paths', None)
        if active is None:
            active = set(); _INDEX_ACTIVE.paths = active
        if key in active:
            yield
            return
        target = Path(key); target.parent.mkdir(parents=True, exist_ok=True)
        with target.with_suffix(target.suffix + '.lock').open('a+') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX); active.add(key)
            try:
                yield
            finally:
                active.remove(key); fcntl.flock(handle, fcntl.LOCK_UN)


def _serialize_index_write(method):
    @wraps(method)
    def wrapped(path, *args, **kwargs):
        with context_index_lock(path):
            return method(path, *args, **kwargs)
    return wrapped


BUDGETS = {
    "session": {
        "compact": {"max_chars": 500, "max_tokens": 400},
        "standard": {"max_chars": 5000, "max_tokens": 3000},
        # Long Sessions can contain many explicit user constraints. Keep
        # compact/standard cheap, but give the source-linked full tier enough
        # room to preserve them without silently truncating conditions.
        "full": {"max_chars": 12000, "max_tokens": 7000},
    },
    "project": {
        "compact": {"max_chars": 800, "max_tokens": 600},
        "standard": {"max_chars": 3000, "max_tokens": 2000},
        "full": {"max_chars": 8000, "max_tokens": 5000},
    },
}

SCHEMA = "evolving-profile.context-index.v1"


def estimate_tokens(text: str) -> int:
    """Conservative local estimate used only for budget enforcement.

    It intentionally overestimates mixed text rather than depending on a
    provider tokenizer that may change between GPT-6 Luna and other hosts.
    """
    value = str(text or "")
    return max(0, math.ceil(len(value) / 2))


def _clean(text: str) -> str:
    lines = []
    for raw in str(text or "").replace("\r\n", "\n").splitlines():
        line = " ".join(raw.split())
        if line:
            lines.append(line)
    return "\n".join(lines).strip()


def _clip_chars(text: str, maximum: int) -> tuple[str, bool]:
    value = str(text or "")
    if len(value) <= maximum:
        return value, False
    clipped = value[: max(0, maximum - 1)].rstrip() + "…"
    return clipped, True


def bounded_summary(text: str, context_type: str, tier: str) -> tuple[str, dict]:
    if context_type not in BUDGETS or tier not in BUDGETS[context_type]:
        raise ValueError("invalid_context_budget")
    limits = BUDGETS[context_type][tier]
    value = _clean(text)
    value, clipped = _clip_chars(value, int(limits["max_chars"]))
    # Character and token limits are independent safety rails.  Re-clip until
    # both pass, preserving a visible truncation marker when possible.
    while estimate_tokens(value) > int(limits["max_tokens"]) and value:
        target = max(1, int(limits["max_tokens"]) * 2 - 1)
        value, more_clipped = _clip_chars(value, target)
        clipped = clipped or more_clipped
    return value, {
        "context_type": context_type,
        "tier": tier,
        "max_chars": int(limits["max_chars"]),
        "max_tokens": int(limits["max_tokens"]),
        "chars": len(value),
        "estimated_tokens": estimate_tokens(value),
        "truncated": clipped,
    }


def _unique(values: Iterable[str]) -> list[str]:
    seen = set()
    result = []
    for value in values:
        item = str(value or "").strip()
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _summary_layers(text: str, context_type: str) -> tuple[dict, dict]:
    summaries = {}
    receipts = {}
    for tier in ("compact", "standard", "full"):
        summaries[tier], receipts[tier] = bounded_summary(text, context_type, tier)
    return summaries, receipts


def reproject_context_row(row: dict) -> dict:
    """Bound an existing seed without claiming semantic review or lost coverage."""
    context_type = str(row.get("context_type") or "")
    seed = str((row.get("summary") or {}).get("full") or (row.get("summary") or {}).get("standard") or "")
    if context_type not in BUDGETS or not seed:
        raise ValueError("context_row_missing_seed")
    prior_budget = row.get("summary_budget") or {}
    inherited_truncation = bool((prior_budget.get("full") or {}).get("truncated")) or seed.endswith("…")
    summaries, receipts = _summary_layers(seed, context_type)
    for tier in receipts:
        receipts[tier]["truncated"] = receipts[tier]["truncated"] or inherited_truncation
        receipts[tier]["source_already_truncated"] = inherited_truncation
    return {
        **row,
        "summary": summaries,
        "summary_budget": receipts,
        "status": "deterministic_projection_unreviewed",
        "processing_method": "deterministic_source_projection",
        "summary_model": None,
        "review_model": None,
    }


def build_session_context(session_id: str, project_key: str, source_ids: Iterable[str],
                          seed_text: str, updated_at: str | None = None) -> dict:
    """Create a reviewable Session Context from a rollout/summary seed."""
    session_id = str(session_id or "").strip()
    if not session_id:
        raise ValueError("session_id_required")
    updated = str(updated_at or datetime.now(timezone.utc).isoformat())
    summaries, budget = _summary_layers(seed_text, "session")
    return {
        "context_id": "session:" + session_id,
        "context_type": "session",
        "session_id": session_id,
        "project_key": str(project_key or "").strip(),
        "summary": summaries,
        "summary_budget": budget,
        "source_ids": _unique(source_ids),
        "updated_at": updated,
        "status": "seeded_pending_review",
        "summary_model": "gpt-6-luna-light-reasoning_seed_contract",
        "review_model": "gpt-6-sol-medium-reasoning_on_sample_or_conflict",
        "evidence_role": "context_navigation_only",
    }


def build_project_context(project_key: str, sessions: Iterable[dict], updated_at: str | None = None) -> dict:
    """Aggregate only sessions explicitly belonging to ``project_key``."""
    project_key = str(project_key or "").strip()
    eligible = [row for row in sessions if isinstance(row, dict) and str(row.get("project_key") or "") == project_key]
    eligible.sort(key=lambda row: (str(row.get("updated_at") or ""), str(row.get("session_id") or "")))
    combined = "\n".join(
        f"[{row.get('session_id')}] {part}"
        for row in eligible
        if (part := str(row.get("summary", {}).get("standard") or "").strip())
    )
    summaries, budget = _summary_layers(combined, "project")
    return {
        "context_id": "project:" + project_key,
        "context_type": "project",
        "project_key": project_key,
        "identity_status": "unverified_workspace_bucket",
        "summary": summaries,
        "summary_budget": budget,
        "session_ids": _unique(row.get("session_id") for row in eligible),
        "source_ids": _unique(source for row in eligible for source in row.get("source_ids") or []),
        "updated_at": str(updated_at or datetime.now(timezone.utc).isoformat()),
        "status": "seeded_pending_review" if eligible else "unknown_no_session_context",
        "summary_model": "gpt-6-luna-light-reasoning_seed_contract",
        "review_model": "gpt-6-sol-medium-reasoning_on_sample_or_conflict",
        "evidence_role": "context_navigation_only",
    }


def _one_previous_summary(row):
    """Keep the last reviewed summary only, not the one inside it, and so on. Each re-summary used to wrap the whole
    old row, so the index grew without bound (12-21: 113 levels in one session, 220 MB, rewritten every minute)."""
    previous = row.get("previous_reviewed_summary") if isinstance(row, dict) else None
    if not isinstance(previous, dict) or "previous_reviewed_summary" not in previous:
        return row
    return {**row, "previous_reviewed_summary": {k: v for k, v in previous.items() if k != "previous_reviewed_summary"}}


def _index_metadata(preserved=None) -> dict:
    return {
        **{key: value for key, value in (preserved or {}).items() if key not in ("sessions", "projects")},
        "schema": SCHEMA,
        "source_of_truth": "codex_rollout_or_ep_session_index",
        "evidence_role": "context_navigation_only",
    }


def _remove_leftovers(target: Path) -> None:
    # Writes are serialized, so an hour-old mkstemp sibling belongs to a writer that was killed midway.
    for leftover in target.parent.glob(target.name + ".*"):
        try:
            if re.fullmatch(r"[a-z0-9_]{8}", leftover.name[len(target.name) + 1:]) and time.time() - leftover.stat().st_mtime > 3600:
                leftover.unlink()
        except OSError:
            pass


@_serialize_index_write
def write_context_index(path: str | os.PathLike, sessions: Iterable[dict], projects: Iterable[dict], *, _preserved_metadata=None) -> dict:
    """Replace the whole derived index; raw source files are untouched."""
    target = store.json_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    sessions, projects = [_one_previous_summary(row) for row in sessions], list(projects)
    _remove_leftovers(target)
    truth = store.authority(path)
    if (store.requested_mode() or truth or "sqlite") == "sqlite":
        return store.replace(path, sessions, projects, _index_metadata(_preserved_metadata))
    if truth == "sqlite":
        store.export_json(path, switch=True)
    return _write_json_index(target, sessions, projects, _preserved_metadata)


def _write_json_index(target: Path, sessions: list, projects: list, preserved=None) -> dict:
    payload = {**_index_metadata(preserved), "updated_at": datetime.now(timezone.utc).isoformat(),
               "sessions": sessions, "projects": projects}
    fd, temporary = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return {"ok": True, "path": str(target), "session_count": len(sessions), "project_count": len(projects)}


def update_context_index(path, transform, *, session_ids=None, project_keys=None):
    """Read/transform/write the latest rows without dropping unrelated ones.

    ``session_ids`` / ``project_keys`` (own id or context id) limit what is read and written to those rows, so
    changing one session costs one row. The transform then sees only them, except in JSON mode where it still
    sees everything: it must pick its rows by id. Without a scope it gets the whole index.
    Explicit rebuild callers continue to use write_context_index replacement.
    A transform executes under the same lock and may reject a changed source row.
    """
    with context_index_lock(path):
        target = store.json_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        _remove_leftovers(target)
        if store.prepare_write(path, _read_json_index, _one_previous_summary):
            return store.update(path, transform, constants=_index_metadata(), normalise=_one_previous_summary,
                                session_ids=session_ids, project_keys=project_keys)
        current = _read_json_index(target)
        if current.get('status', '').startswith('unavailable_') and target.exists():
            raise ValueError('context_index_unavailable_for_update')
        changed = transform(current)
        if not isinstance(changed, dict) or not isinstance(changed.get('sessions'), list) or not isinstance(changed.get('projects'), list):
            raise ValueError('context_index_update_invalid')
        return _write_json_index(target, [_one_previous_summary(row) for row in changed['sessions']], changed['projects'], changed)


def migrate_context_index(path) -> dict:
    """Import the JSON index now instead of at the next write; also the way back after a rollback."""
    with context_index_lock(path):
        if store.requested_mode() == "json":
            raise ValueError("context_index_store_switched_to_json")
        if store.prepare_write(path, _read_json_index, _one_previous_summary, wanted="sqlite") and store.authority(path) is None:
            return store.replace(path, [], [], _index_metadata({"status": "ready"}))
        return store.status(path)


def rollback_context_index(path) -> dict:
    """Write everything back to the JSON file and make it the truth until migrate is run again."""
    with context_index_lock(path):
        if store.authority(path) != "sqlite":
            return {"ok": True, "switched": False, "reason": "json_is_already_the_truth"}
        return store.export_json(path, switch=True)


def backup_context_index(path, label: str) -> str:
    """Copy whichever file is the truth next to it as ``<name>.<label>``; safe inside a running update."""
    if store.authority(path) == "sqlite":
        source = store.store_path(path)
        return store.backup(path, source.with_name(source.name + "." + label))
    source = store.json_path(path)
    target = source.with_name(source.name + "." + label)
    shutil.copy2(source, target)
    return str(target)


def read_context_index(path: str | os.PathLike, *, session_ids=None, project_keys=None, sessions_in_projects=None,
                       navigation: bool = False) -> dict:
    """The index, or only the rows asked for (own id or context id; ``"*"`` for all rows of a kind).

    ``navigation`` returns the small search projection of each row instead of its full content. In JSON mode the
    whole index comes back whatever was asked, so callers still select rows by id.
    """
    try:
        value = store.read(path, session_ids=session_ids, project_keys=project_keys,
                           sessions_in_projects=sessions_in_projects, navigation=navigation) if store.store_path(path).is_file() else None
    except (sqlite3.Error, ValueError):
        # Not the JSON instead: it may be weeks old by now and nobody would notice.
        return {"schema": SCHEMA, "status": "unavailable_invalid_index", "sessions": [], "projects": []}
    if value is None:
        return _read_json_index(store.json_path(path))
    value.setdefault("status", "ready")
    return value


def context_session_revisions(path) -> dict:
    """Session id -> source_stat_revision, without loading any summary."""
    value = store.session_revisions(path) if store.store_path(path).is_file() else None
    if value is None:
        value = {row.get("session_id"): row.get("source_stat_revision") for row in _read_json_index(store.json_path(path))["sessions"]}
    return value


def _read_json_index(path: str | os.PathLike) -> dict:
    target = Path(path).expanduser()
    if not target.is_file():
        return {"schema": SCHEMA, "status": "unavailable_missing_index", "sessions": [], "projects": []}
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": SCHEMA, "status": "unavailable_invalid_index", "sessions": [], "projects": []}
    if not isinstance(payload, dict):
        return {"schema": SCHEMA, "status": "unavailable_schema_mismatch", "sessions": [], "projects": []}
    # Older local indexes may predate the schema marker.  Preserve their
    # navigation-only session/project rows while marking the source as a
    # legacy projection; this does not promote summaries to facts.
    if payload.get("schema") not in (None, SCHEMA):
        return {"schema": SCHEMA, "status": "unavailable_schema_mismatch", "sessions": [], "projects": []}
    if payload.get("schema") is None and not isinstance(payload.get("sessions"), list) and not isinstance(payload.get("projects"), list):
        return {"schema": SCHEMA, "status": "unavailable_schema_mismatch", "sessions": [], "projects": []}
    if payload.get("schema") is None:
        payload["schema"] = SCHEMA
        payload["status"] = "legacy_ready"
    payload.setdefault("status", "ready")
    payload.setdefault("sessions", [])
    payload.setdefault("projects", [])
    return payload


_CTX_CACHE: "OrderedDict[str, tuple[tuple[int, int, int], dict]]" = OrderedDict()
_CTX_CACHE_LOCK = threading.Lock()
_CTX_CACHE_MAX = 8
_CTX_CACHE_TTL_S = 300.0  # 空闲这么久后由守护定时器释放（索引文件可达上百 MB，解析后占内存约十倍，不能让常驻适配器一直抱着）
_CTX_CACHE_MAX_FILE_BYTES = 512 * 1024 * 1024
_CTX_CACHE_TIMER: "threading.Timer | None" = None


def _arm_cache_eviction() -> None:
    """（持有 _CTX_CACHE_LOCK 时调用）重新计时：空闲 TTL 之后清空缓存。"""
    global _CTX_CACHE_TIMER
    if _CTX_CACHE_TIMER is not None:
        _CTX_CACHE_TIMER.cancel()
    timer = threading.Timer(_CTX_CACHE_TTL_S, clear_context_index_cache)
    timer.daemon = True
    timer.start()
    _CTX_CACHE_TIMER = timer


def context_index_cache_enabled() -> bool:
    """默认开；EVOLVING_PROFILE_CONTEXT_INDEX_CACHE=0 退回每次读文件。"""
    return str(os.environ.get("EVOLVING_PROFILE_CONTEXT_INDEX_CACHE", "1")).strip().casefold() not in {"0", "false", "off", "no"}


def clear_context_index_cache() -> None:
    global _CTX_CACHE_TIMER
    with _CTX_CACHE_LOCK:
        _CTX_CACHE.clear()
        if _CTX_CACHE_TIMER is not None:
            _CTX_CACHE_TIMER.cancel()
            _CTX_CACHE_TIMER = None


def read_context_index_cached(path: str | os.PathLike) -> dict:
    """read_context_index 的只读专用缓存版：SQLite 按变更计数失效，JSON 按（mtime_ns, 大小, inode）失效，进程内最多缓存 8 个文件。

    空闲 5 分钟后整体释放。返回的是缓存里的同一个对象，调用方绝不能就地修改它（update_context_index 等写路径要继续用
    read_context_index，它每次返回新对象）。写入走原子替换（inode 与 mtime 都变），所以文件一变缓存即失效；
    文件缺失/无效/模式不符的"不可用"结果不缓存，每次重新判定。
    """
    if not context_index_cache_enabled():
        return read_context_index(path)
    target = store.json_path(path)
    size = 0
    try:
        if store.store_path(path).is_file() and store.authority(path) == "sqlite":
            key = store.revision(path)
        else:
            st = target.stat()
            key, size = (st.st_mtime_ns, st.st_size, st.st_ino), st.st_size
    except (OSError, sqlite3.Error):
        return read_context_index(path)
    name = str(target)
    with _CTX_CACHE_LOCK:
        hit = _CTX_CACHE.get(name)
        if hit is not None and hit[0] == key:
            _CTX_CACHE.move_to_end(name)
            _arm_cache_eviction()
            return hit[1]
    value = read_context_index(path)
    if str(value.get("status") or "").startswith("unavailable") or size > _CTX_CACHE_MAX_FILE_BYTES:
        return value
    with _CTX_CACHE_LOCK:
        _CTX_CACHE[name] = (key, value)
        _CTX_CACHE.move_to_end(name)
        while len(_CTX_CACHE) > _CTX_CACHE_MAX:
            _CTX_CACHE.popitem(last=False)
        _arm_cache_eviction()
    return value


def context_navigation(session_id: str, cwd: str, index_path: str | os.PathLike) -> str:
    """Return a small, explicitly non-factual L0 navigation block."""
    project_key = hashlib.sha256(str(cwd or "").encode("utf-8")).hexdigest()[:16] if cwd else ""
    index = read_context_index(index_path, session_ids=[session_id], project_keys=[project_key], navigation=True)
    session = next((row for row in index.get("sessions", [])
                    if str(row.get("session_id") or "") == str(session_id or "")), None)
    project = next((row for row in index.get("projects", [])
                    if project_key and str(row.get("project_key") or "") == project_key), None)
    payload = {
        "status": index.get("status") or "unavailable",
        "session": {
            "context_id": session.get("context_id") if session else None,
            "summary": (session.get("summary") or {}).get("compact") if session else None,
            "source_ids": session.get("source_ids", []) if session else [],
            "state": session.get("status") if session else "not_found",
        },
        "project": {
            "context_id": project.get("context_id") if project else None,
            "summary": (project.get("summary") or {}).get("compact") if project else None,
            "source_ids": project.get("source_ids", []) if project else [],
            "state": project.get("status") if project else "not_found",
        },
        "boundary": "navigation_only_not_bank_fact; expand_with_read_context_summary_when_needed",
    }
    return "<evolving_profile_context_navigation>\n" + json.dumps(payload, ensure_ascii=False) + "\n</evolving_profile_context_navigation>"


def discover_codex_rollout_seeds(memory_root: str | os.PathLike) -> list[dict]:
    """Parse native Codex rollout-summary metadata without treating it as fact.

    Each markdown file is one bounded seed.  The original summary path and
    thread ID remain provenance; no Bank record is created here.
    """
    root = Path(memory_root).expanduser()
    if not root.is_dir():
        return []
    rows = []
    for path in sorted((root / "rollout_summaries").glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        headers = {}
        for line in text.splitlines()[:20]:
            match = re.match(r"^(thread_id|updated_at|rollout_path|cwd):\s*(.+?)\s*$", line)
            if match:
                headers[match.group(1)] = match.group(2)
        thread_id = headers.get("thread_id") or path.stem
        cwd = headers.get("cwd", "")
        project_key = hashlib.sha256(cwd.encode("utf-8")).hexdigest()[:16] if cwd else ""
        body = text.split("\n\n", 1)[1] if "\n\n" in text else text
        rows.append({
            "session_id": thread_id,
            "project_key": project_key,
            "source_ids": [str(path)],
            "seed_text": _clean(body),
            "updated_at": headers.get("updated_at"),
            "rollout_path": headers.get("rollout_path"),
            "cwd": cwd,
        })
    return rows


def build_index_from_codex_memory(memory_root: str | os.PathLike) -> tuple[list[dict], list[dict]]:
    """Build review-pending Context rows from Codex native summaries."""
    sessions = [build_session_context(
        row["session_id"], row["project_key"], row["source_ids"], row["seed_text"], row.get("updated_at")
    ) for row in discover_codex_rollout_seeds(memory_root)]
    project_keys = _unique(row.get("project_key") for row in sessions)
    projects = [build_project_context(key, sessions) for key in project_keys if key]
    return sessions, projects
