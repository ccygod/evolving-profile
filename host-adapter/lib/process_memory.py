"""EP5.1 Agent Process Memory contract and local state store.

The store is deliberately independent from Bank facts. It keeps raw execution
evidence, derived process records, and task-local capability observations in a
small versioned JSON document so the first EP5.1 rollout can be audited and
rolled back without a database migration.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
import uuid
import re
from . import platform_lock as fcntl
import threading
from contextlib import contextmanager
from functools import wraps
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from lib.recall_relevance import apply_relevance_policy, resolve_min_relevance
from .memory_envelope import normalize_memory_envelope
from .process_relevance_memo import memoized_classification
import sqlite3 as _sqlite3
from . import process_search_view as _psv
from . import process_prerank as _prerank
from . import process_journal as _journal

# 来源在宿主对话记录里、不在过程记忆库里的引用前缀
EXTERNAL_SOURCE_PREFIXES = ("codex_thread_history:",)
from . import process_distill_gate as _gate
from . import process_layers as _layers
from .quiet_failures import note as _note_quiet


def _fire(mechanism_id, changed=None, **kw):
    """触发计数（见 mechanism_fires）；拿不到模块就什么都不做。"""
    try:
        from lib.mechanism_fires import fire
        fire(mechanism_id, changed, **kw)
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("process_memory._fire", quiet_exc)


_MUTATION_LOCKS = {}
_MUTATION_LOCKS_GUARD = threading.Lock()
_MUTATION_DEPTH = threading.local()


_AUTO_PROMOTE_LAST_RUN: dict[str, float] = {}
AUTO_PROMOTE_DEFAULT_INTERVAL = 60.0


def auto_promote_min_interval() -> float:
    """EVOLVING_PROFILE_PROCESS_AUTO_PROMOTE_MIN_INTERVAL in seconds; 60 by default, 0 disables the limit."""
    raw = str(os.environ.get("EVOLVING_PROFILE_PROCESS_AUTO_PROMOTE_MIN_INTERVAL", "")).strip().casefold()
    if raw in {"", "default"}:
        return AUTO_PROMOTE_DEFAULT_INTERVAL
    if raw in {"off", "false", "no"}:
        return 0.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return AUTO_PROMOTE_DEFAULT_INTERVAL


_STAGED_WRITES_NOTICED = False


def _staged_writes_notice(stream=None) -> bool:
    """EVOLVING_PROFILE_PROCESS_STAGED_WRITES 打开了，但写路径没有接暂存日志：往 stderr 提示一次（每进程一次）。"""
    global _STAGED_WRITES_NOTICED
    if _STAGED_WRITES_NOTICED:
        return False
    if str(os.environ.get("EVOLVING_PROFILE_PROCESS_STAGED_WRITES", "0")).strip().casefold() not in {"1", "true", "on", "yes"}:
        return False
    _STAGED_WRITES_NOTICED = True
    import sys
    print("[EP] EVOLVING_PROFILE_PROCESS_STAGED_WRITES 已打开，但写路径没有接暂存日志（process_staging 只提供 stage/commit）；"
          "翻了不会改变任何行为。要降低写入开销请用 EVOLVING_PROFILE_PROCESS_JOURNAL。", file=stream or sys.stderr)
    return True


def serialized_mutation(method):
    """Serialize complete read/modify/write operations, including nested ones."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self.locked():
            return method(self, *args, **kwargs)
    return wrapped


SCHEMA_VERSION = "agent-process-memory.v1"
TAXONOMY_VERSION = "task-archetype.v1"
DIMENSION_REGISTRY_VERSION = "process-dimensions.v1"
KINDS = {"trace", "event", "process_observation", "episode", "pattern", "skill", "process_draft", "capability_observation"}
PHASES = {"understand", "plan", "retrieve", "act", "observe", "verify", "recover", "deliver", "reflect"}
MATURITIES = {"observed", "diagnosed", "repaired", "verified", "replicated", "generalized", "deprecated"}
OUTCOMES = {"correct", "partially_correct", "recovered", "regressed", "blocked", "ambiguous", "inefficient", "not_applicable"}
INTERVENTIONS = {"observe", "hint", "recommend", "scaffold", "guard"}
TRANSFER = {"unknown", "candidate", "verified", "blocked"}
INDEPENDENT_VERIFIERS = {
    "deterministic_tool", "automated_test", "render_or_visual_check", "source_check",
    "user_acceptance", "episode_replication", "pattern_replication",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _id(prefix: str) -> str:
    return f"pm_{prefix}_{uuid.uuid4().hex}"


def _hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def normalize_record(record: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ValueError("process_memory_record_invalid")
    value = dict(record)
    kind = str(value.get("kind") or "").strip()
    if kind not in KINDS:
        raise ValueError("process_memory_kind_invalid")
    phase = str(value.get("phase") or "observe").strip()
    if phase not in PHASES:
        raise ValueError("process_memory_phase_invalid")
    maturity = str(value.get("maturity") or ("observed" if kind in {"trace", "event", "process_observation", "capability_observation"} else "candidate"))
    if maturity not in MATURITIES and maturity != "candidate":
        raise ValueError("process_memory_maturity_invalid")
    outcome = str(value.get("outcome") or "ambiguous")
    if outcome not in OUTCOMES and kind != "capability_observation":
        raise ValueError("process_memory_outcome_invalid")
    source_trace_ids = [str(item) for item in _list(value.get("source_trace_ids")) if str(item)]
    if kind != "capability_observation" and not source_trace_ids:
        raise ValueError("process_memory_source_trace_required")
    verification = _list(value.get("verification_evidence"))
    value = project_task_outcome({**value, "outcome": outcome, "verification_evidence": verification})
    outcome = value["outcome"]
    value.update({
        "schema_version": str(value.get("schema_version") or SCHEMA_VERSION),
        "taxonomy_version": str(value.get("taxonomy_version") or TAXONOMY_VERSION),
        "dimension_registry_version": str(value.get("dimension_registry_version") or DIMENSION_REGISTRY_VERSION),
        "process_memory_id": str(value.get("process_memory_id") or _id(kind)),
        "kind": kind,
        "task_archetype": [str(item) for item in _list(value.get("task_archetype")) if str(item)] or ["other"],
        "process_dimensions": [str(item) for item in _list(value.get("process_dimensions")) if str(item)],
        "phase": phase,
        "maturity": maturity,
        "outcome": outcome,
        "status": str(value.get("status") or "active"),
        "source_trace_ids": source_trace_ids,
        "verification_evidence": verification,
        "counterevidence": _list(value.get("counterevidence")),
        "preconditions": _list(value.get("preconditions")),
        "repair_actions": _list(value.get("repair_actions")),
        "transfer_scope": dict(value.get("transfer_scope") or {}),
        "model_profile": dict(value.get("model_profile") or {}),
        "environment_fingerprint": dict(value.get("environment_fingerprint") or {}),
        "modality_profile": dict(value.get("modality_profile") or {}),
        "model_capability_fingerprint": dict(value.get("model_capability_fingerprint") or {}),
        "evaluation_set_version": value.get("evaluation_set_version"),
        "drift_status": str(value.get("drift_status") or "stable"),
        "intervention_level": str(value.get("intervention_level") or "hint"),
        "agent": dict(value.get("agent") or {}),
        "primary_context": dict(value.get("primary_context") or {}),
        "related_contexts": _list(value.get("related_contexts")),
        "derived_from": _list(value.get("derived_from")),
        "supersedes": _list(value.get("supersedes")),
        "revalidation_due": value.get("revalidation_due"),
        "selection_exposure": dict(value.get("selection_exposure") or {"shown": 0, "selected": 0, "skipped": 0}),
        "created_at": str(value.get("created_at") or _now()),
        "updated_at": str(value.get("updated_at") or _now()),
    })
    # Every process-memory row now carries the same governance envelope used
    # by the other EP memory families.  The existing process fields remain the
    # content contract; this nested projection is additive and can be ignored
    # by older readers.
    process_kind = {
        "episode": "experience", "pattern": "procedure", "skill": "procedure",
        "process_observation": "observation", "capability_observation": "observation",
        "trace": "evidence", "event": "evidence", "process_draft": "process",
    }.get(kind, "process")
    context = dict(value.get("primary_context") or {})
    if context.get("project_key"):
        scope = {"kind": "project", "id": context.get("project_key")}
    elif context.get("task_id"):
        scope = {"kind": "task", "id": context.get("task_id")}
    elif context.get("session_id"):
        scope = {"kind": "session", "id": context.get("session_id")}
    else:
        scope = {"kind": "agent"}
    envelope = value.get("memory_envelope")
    if envelope is None:
        envelope = {
            "kind": process_kind,
            "scope": scope,
            "audience": ["agent"],
            "source_refs": source_trace_ids,
            "source_type": "agent_process_memory",
            "observed_at": value.get("updated_at"),
            "verification_state": "verified" if value.get("task_verified") else "observed",
            "confidence": 1.0 if value.get("task_verified") else None,
            "host_id": (value.get("environment_fingerprint") or {}).get("host_id"),
            "session_id": context.get("session_id"),
            "task_id": context.get("task_id"),
            "content_ref": value.get("process_memory_id"),
            "outcome": {
                "status": value.get("outcome"),
                "maturity": value.get("maturity"),
                "drift_status": value.get("drift_status"),
            },
            "retention_policy": {"mode": "governed_process_memory"},
        }
    value["memory_envelope"] = normalize_memory_envelope(envelope)
    return value


def _verifier_is_independent(item: dict[str, Any]) -> bool:
    kind = str(item.get("verifier_kind") or "")
    status = str(item.get("status") or "").lower()
    scope = str(item.get("scope") or item.get("verification_scope") or "").lower()
    if scope in {"episode_existence_only", "candidate_shape_only", "source_locator_only", "tool_execution_only", "tool_returned"}:
        return False
    return kind in INDEPENDENT_VERIFIERS and status in {"passed", "accepted", "verified", "success"}


def _has_verifier(items: list[Any]) -> bool:
    return any(isinstance(item, dict) and _verifier_is_independent(item) for item in items)


def project_task_outcome(record: dict[str, Any]) -> dict[str, Any]:
    """Read legacy mechanical success honestly while preserving its original claim."""
    value = dict(record)
    verified = _has_verifier(_list(value.get("verification_evidence")))
    value["task_verified"] = verified
    if not verified and value.get("outcome") in {"correct", "recovered", "partially_correct"}:
        value.setdefault("recorded_outcome", value["outcome"])
        value["outcome"] = "ambiguous"
        value["outcome_basis"] = "task_verification_missing"
    return value


def compatibility_match(record: dict[str, Any], compatibility: dict[str, Any] | None) -> bool:
    if not compatibility:
        return True
    model = dict(record.get("model_profile") or {})
    transfer = dict(record.get("transfer_scope") or {})
    requested_family = compatibility.get("model_family") or compatibility.get("family")
    requested_version = compatibility.get("model_version") or compatibility.get("version")
    if transfer.get("transfer_status") == "blocked":
        return False
    if requested_family and model.get("family") != requested_family:
        if transfer.get("model_family") != requested_family or transfer.get("transfer_status") != "verified":
            return False
        if transfer.get("model_version") and requested_version and transfer.get("model_version") != requested_version:
            return False
    elif requested_version and model.get("version") != requested_version:
        return False
    required = set(str(item) for item in compatibility.get("toolchain") or [])
    available = set(str(item) for item in (record.get("environment_fingerprint") or {}).get("toolchain") or [])
    if required and not required.issubset(available):
        return False
    wanted_fp = compatibility.get("capability_fingerprint")
    actual_fp = model.get("capability_fingerprint")
    return not (wanted_fp and actual_fp != wanted_fp)


def _is_diagnostic_process_record(record: dict[str, Any]) -> bool:
    """Keep benchmark/report prose out of reusable execution-memory recall."""
    text = str(record.get("text") or "")
    markers = ("实际验证：", "验证结果：", "→ Agent Recall", "MCP 工具测试", "当前策略改成")
    tool_diagnostic = ("agent_recall" in text or "agent_research" in text) and "返回 0 条" in text
    if not text.startswith("自动捕获失败-修复过程"):
        return False
    # Without a repair action these are only quoted chat fragments (294 of them, 10-02..10-06).
    return not record.get("repair_actions") or sum(marker in text for marker in markers) >= 2 or tool_diagnostic


def compute_intervention(profile: dict[str, Any], task: dict[str, Any] | None) -> dict[str, Any]:
    """Return a task-local intervention decision; policy thresholds are configurable."""
    profile = profile or {}
    failure_evidence = int(profile.get("failure_evidence") or 0)
    confidence = str(profile.get("confidence") or "unknown")
    complexity = str((task or {}).get("complexity") or "normal")
    if confidence == "unknown" and failure_evidence == 0:
        level = "hint"
    elif confidence == "high" and failure_evidence == 0 and complexity != "high":
        level = "hint"
    elif confidence == "unknown" and failure_evidence >= 2 or complexity == "high" and failure_evidence >= 1:
        level = "scaffold"
    else:
        level = "recommend"
    return {"state": "independent" if level == "hint" else ("scaffolded" if level == "scaffold" else "assisted"), "intervention_level": level, "reason": "task_local_capability_policy"}


_SWEPT_DIRS: set[str] = set()


def _trust_routing_enabled() -> bool:
    """EVOLVING_PROFILE_PROCESS_TRUST_ROUTING，默认关：开启后 record_trajectory / record_process_observation 按来源分流。"""
    return str(os.environ.get("EVOLVING_PROFILE_PROCESS_TRUST_ROUTING", "0")).strip().casefold() in {"1", "true", "on", "yes"}


class ProcessMemoryStore:
    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self.surprise_judge = None  # H2：意外度判定者（fn(candidate, instances) -> {"surprising", ...}）；None = 没人判，保守留在整理层
        # 进程内每个目录第一次使用时清一次崩溃残留的临时文件（之后每次写入前再清）。
        key = str(self.path.parent)
        if key not in _SWEPT_DIRS:
            _SWEPT_DIRS.add(key)
            self._sweep_tmp()

    def _sweep_tmp(self) -> None:
        if not _journal.sweep_enabled():
            return
        try:
            _journal.sweep_stale_tmp(self.path.parent)
        except Exception as quiet_exc:  # noqa: BLE001 - 清理失败绝不影响读写
            _note_quiet("process_memory._sweep_tmp", quiet_exc)

    @contextmanager
    def locked(self):
        """Shared process/file lock, reentrant across instances of the same path.

        Reads remain lock-free because writes replace whole files atomically.
        Thread-local depth avoids taking a second flock on a nested descriptor.
        """
        key = str(self.path.expanduser().resolve())
        with _MUTATION_LOCKS_GUARD:
            mutex = _MUTATION_LOCKS.setdefault(key, threading.RLock())
        with mutex:
            active = getattr(_MUTATION_DEPTH, 'active', None)
            if active is None:
                active = {}; _MUTATION_DEPTH.active = active
            if key in active:
                yield
                return
            target = Path(key); target.parent.mkdir(parents=True, exist_ok=True)
            with target.with_suffix(target.suffix + '.lock').open('a+') as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                active[key] = handle
                try:
                    yield
                finally:
                    active.pop(key, None)
                    fcntl.flock(handle, fcntl.LOCK_UN)

    def _read_base(self) -> dict[str, Any]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(value, dict) and isinstance(value.get("records"), list):
                return value
        except (OSError, ValueError, TypeError):
            pass
        return {"schema": SCHEMA_VERSION, "records": [], "profiles": {}, "updated_at": _now()}

    def _read(self) -> dict[str, Any]:
        """基线 + 增量日志（若有）。先读日志再读基线：压实夹在两次读取之间时只会重复（按 id 去重），不会漏。"""
        commits = _journal.read_commits(self.path)
        mtime = _journal.base_mtime_ns(self.path) if commits else 0
        return _journal.merge_into(self._read_base(), commits, mtime)

    def _read_strict(self) -> dict[str, Any]:
        """写路径专用读取：文件存在、非空却解析失败时抛错，而不是退回空库——否则下一次写入会把整库覆盖成一条。
        判断只看基线：基线损坏时不能因为日志里还有几条就当作"可读"而把基线覆盖掉。"""
        try:
            size = self.path.stat().st_size
        except OSError:
            size = 0
        commits = _journal.read_commits(self.path)
        mtime = _journal.base_mtime_ns(self.path) if commits else 0
        value = self._read_base()
        if size > 0 and not value.get("records") and not self._parses():
            raise ValueError("process_memory_store_unreadable")
        return _journal.merge_into(value, commits, mtime)

    def _parses(self) -> bool:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return False
        return isinstance(value, dict) and isinstance(value.get("records"), list)

    @serialized_mutation
    def _write(self, value: dict[str, Any], *, appended: dict[str, Any] | None = None) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._sweep_tmp()
        value["updated_at"] = _now()
        prev_stat = _psv._stat_of(self.path) if _psv.view_enabled() else None
        fd, temp = tempfile.mkstemp(prefix="process-memory-", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
        finally:
            try:
                os.unlink(temp)
            except FileNotFoundError:
                pass
        # 调用方传入的是已并入日志的完整状态，基线现在包含日志里的全部内容；日志可以删了。
        # 在替换之后才删：中途被杀只会留下"已并入基线"的日志，读取时按 id 去重。
        if _journal.journal_path(self.path).exists():
            _journal._fsync_dir(self.path.parent)
            _journal.remove_journal(self.path)
        if _psv.view_enabled():
            self._view_after_write(value, appended, prev_stat)

    def compact_journal(self) -> dict[str, Any]:
        """把增量日志压实回 records.json（原子替换），返回统计。没有日志时什么也不做。"""
        with self.locked():
            before = _journal.journal_size(self.path)
            if not before:
                return {"compacted": False, "journal_bytes": 0}
            data = self._read_strict()
            started = time.time()
            self._write(data)
            return {"compacted": True, "journal_bytes": before, "records": len(data["records"]), "seconds": round(time.time() - started, 3)}

    def _journal_commit(self, records: list[dict[str, Any]], profiles: dict[str, Any] | None = None) -> None:
        """增量写：只往日志追加一行并 fsync，不读也不重写基线。须在存储锁内调用。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._sweep_tmp()
        prev_stat = _psv._stat_of(self.path) if _psv.view_enabled() else None
        view_total = None
        if prev_stat is not None and len(records) == 1:
            try:
                view = _psv.SearchView(_psv.view_path_for(self.path), self.path)
                if view.is_current():
                    view_total = view.total()
            except Exception as quiet_exc:  # noqa: BLE001
                _note_quiet("process_memory._journal_commit", quiet_exc)
                view_total = None
        _journal.append_commit(self.path, records, profiles, at=_now())
        if view_total is not None:
            try:
                _psv.SearchView(_psv.view_path_for(self.path), self.path).append_one(records[0], index=view_total, expected_prev=prev_stat, profiles=profiles or None)
            except Exception as quiet_exc:  # noqa: BLE001 - 视图是派生物；失败时下次检索按（大小，mtime）自愈重建
                _note_quiet("process_memory._journal_commit", quiet_exc)
        if _journal.journal_size(self.path) >= _journal.compact_threshold_bytes():
            self.compact_journal()

    def _view_after_write(self, value: dict[str, Any], appended: dict[str, Any] | None, prev_stat: tuple[int, int] | None) -> None:
        """可检索视图随写入增量维护；任何失败都不影响写入，下次读取靠（大小，mtime）校验自愈。"""
        try:
            view = _psv.SearchView(_psv.view_path_for(self.path), self.path)
            if appended is not None and view.append_one(appended, index=len(value["records"]) - 1, expected_prev=prev_stat):
                return
            view.rebuild(value["records"], value.get("profiles") or {})
        except Exception as quiet_exc:  # noqa: BLE001 - 视图是派生物，不能拖垮原始层写入
            _note_quiet("process_memory._view_after_write", quiet_exc)

    @staticmethod
    def _projected(row: Any) -> dict[str, Any]:
        try:
            return normalize_record(row)
        except (TypeError, ValueError):
            return project_task_outcome(row)

    def all(self) -> list[dict[str, Any]]:
        projected = []
        for row in self._read().get("records") or []:
            # Existing rows may predate the envelope or be intentionally
            # incomplete quarantine fixtures.  Project valid legacy rows into
            # the new envelope on read; preserve malformed rows for the old
            # diagnostics path instead of making retrieval fail closed for the
            # entire store.
            try:
                projected.append(normalize_record(row))
            except (TypeError, ValueError):
                projected.append(project_task_outcome(row))
        return projected

    def known_ids(self) -> set[str]:
        """Every record id, without parsing the whole store (parsing takes many times the file's size).
        The search view keeps all ids, noise rows included; any doubt falls back to the full read."""
        try:
            if _psv.view_enabled():
                view = _psv.SearchView(_psv.view_path_for(self.path), self.path)
                if view.is_current():
                    conn = _sqlite3.connect(f"file:{view.path}?mode=ro", uri=True, timeout=30)
                    try:
                        return {row[0] for row in conn.execute("SELECT id FROM records") if not row[0].startswith("__noid__:")}
                    finally:
                        conn.close()
        except Exception as quiet_exc:  # noqa: BLE001 - derived view; the store itself stays authoritative
            _note_quiet("process_memory.known_ids", quiet_exc)
        return self._source_id_index(self.all())

    @staticmethod
    def _source_id_index(records: list[dict[str, Any]]) -> set[str]:
        return {item["process_memory_id"] for item in records if isinstance(item, dict) and isinstance(item.get("process_memory_id"), str) and item["process_memory_id"].strip()}

    def audit_source_integrity(self, record: dict[str, Any], *, known_ids: set[str] | None = None) -> dict[str, Any]:
        """Return a read-only link audit without altering maturity or evidence."""
        if known_ids is None:
            known_ids = self.known_ids()
        raw_sources = record.get("source_trace_ids")
        references = raw_sources if isinstance(raw_sources, list) else []
        sources = [source for source in references if isinstance(source, str) and source.strip()]
        invalid = [source for source in references if not isinstance(source, str) or not source.strip()]
        if raw_sources is not None and not isinstance(raw_sources, list):
            invalid.append(raw_sources)
        # 指向宿主对话线程（如 codex_thread_history:<线程>:<轮>）的来源不在过程记忆库里，本来就查不到，
        # 不能算“悬空”；过去 349 条这样的引用被误报成来源丢失。
        external = [source for source in sources if source not in known_ids and source.startswith(EXTERNAL_SOURCE_PREFIXES)]
        missing = [source for source in sources if source not in known_ids and source not in external]
        resolved = [source for source in sources if source in known_ids]
        status = "dangling" if missing else ("invalid" if invalid else ("resolved" if resolved else ("external" if external else "unavailable")))
        integrity = {"status": status, "missing_source_trace_ids": missing, "invalid_source_trace_ids": invalid, "resolved_source_trace_ids": resolved, "boundary": "local_record_link_audit_not_verification_of_source_claims"}
        if external:
            integrity["external_source_ids"] = external
        return {**record, "source_integrity": integrity}

    def _resolve_sources(self, source_ids: list[str]) -> list[dict[str, Any]]:
        records = {str(item.get("process_memory_id")): item for item in self.all()}
        missing = [item for item in source_ids if item not in records]
        if missing:
            raise ValueError("process_memory_source_not_found:" + ",".join(missing))
        return [records[item] for item in source_ids]

    @staticmethod
    def _shared_field(records: list[dict[str, Any]], field: str) -> Any:
        values = [records[0].get(field)] + [item.get(field) for item in records[1:]]
        return values[0] if all(value == values[0] for value in values[1:]) else {}

    def _promoted_payload(self, records: list[dict[str, Any]], payload: dict[str, Any]) -> dict[str, Any]:
        value = dict(payload)
        for field in ("model_profile", "environment_fingerprint", "primary_context"):
            inherited = self._shared_field(records, field)
            if field in value and inherited and value[field] != inherited:
                raise ValueError("process_memory_scope_widening")
            value[field] = inherited
        return value

    @serialized_mutation
    def _append(self, record: dict[str, Any]) -> dict[str, Any]:
        if _journal.journal_enabled():
            if self.path.exists():  # 全新库没有基线：只有日志，读取时合并，压实时才生成基线
                self._guard_base_readable()
            self._journal_commit([record])
            return record
        data = self._read_strict()
        data["records"].append(record)
        self._write(data, appended=record)
        return record

    def _guard_base_readable(self) -> None:
        """日志写入不读（可能数十 MB 的）基线，只做廉价检查：基线存在且非空，但开头不是一个 JSON 对象，就拒绝写入。"""
        try:
            with self.path.open("rb") as handle:
                head = handle.read(64).lstrip()
        except OSError:
            return
        if head and not head.startswith(b"{"):
            raise ValueError("process_memory_store_unreadable")

    @serialized_mutation
    def set_drift_status(self, process_memory_id: str, drift_status: str, verification_evidence: list[Any] | None = None) -> dict[str, Any]:
        if drift_status not in {"stable", "watch", "revalidation_required", "deprecated"}:
            raise ValueError("process_memory_drift_status_invalid")
        data = self._read_strict()
        record = next((item for item in data["records"] if item.get("process_memory_id") == process_memory_id), None)
        if record is None:
            raise ValueError("process_memory_record_not_found")
        evidence = _list(verification_evidence)
        if drift_status == "stable" and not _has_verifier(evidence):
            raise ValueError("revalidation_evidence_required")
        record["drift_status"] = drift_status
        if evidence:
            record["verification_evidence"] = list(record.get("verification_evidence") or []) + evidence
        record["updated_at"] = _now()
        record.setdefault("revalidation_history", []).append({"status": drift_status, "at": record["updated_at"], "evidence": evidence})
        self._write(data)
        return dict(record)

    @serialized_mutation
    def set_rollout(self, process_memory_id: str, action: str, *, experiment_id: str | None = None, reason: str = '', baseline: list[Any] | None = None, memory: list[Any] | None = None) -> dict[str, Any]:
        from lib.process_memory_evaluation import evaluate_ab, transfer_gate
        if action not in {'shadow', 'canary', 'publish', 'rollback'}:
            raise ValueError('rollout_action_invalid')
        if action in {'shadow', 'canary'} and not experiment_id:
            raise ValueError('rollout_experiment_required')
        data = self._read_strict()
        record = next((r for r in data['records'] if r.get('process_memory_id') == process_memory_id), None)
        if record is None:
            raise ValueError('process_memory_record_not_found')
        metrics = None
        if action == 'publish':
            metrics = evaluate_ab(baseline or [], memory or [])
            if transfer_gate(metrics)['status'] != 'verified' or record.get('maturity') not in {'verified','replicated','generalized'}:
                raise ValueError('rollout_evaluation_required')
        record['rollout_state'] = {'publish': 'active', 'rollback': 'rolled_back'}.get(action, action)
        record['experiment_id'] = experiment_id
        record.setdefault('rollout_history', []).append({'action': action, 'at': _now(), 'reason': reason, 'experiment_id': experiment_id, 'evaluation': metrics})
        record['updated_at'] = _now()
        self._write(data)
        return dict(record)

    @serialized_mutation
    def record_trajectory(self, record: dict[str, Any]) -> dict[str, Any]:
        identity = record.get("process_memory_id") or _id("trace")
        value = normalize_record({**record, "process_memory_id": identity, "kind": "trace", "maturity": "observed", "source_trace_ids": record.get("source_trace_ids") or [identity]})
        return self._route_append(record, value)

    def _route_append(self, source: dict[str, Any], value: dict[str, Any]) -> dict[str, Any]:
        """H8：开关打开时，外部文本、未验证的助手自述写进旁边的非可信分区（默认检索看不到），其余照旧。"""
        _staged_writes_notice()
        if _trust_routing_enabled():
            from . import process_staging as _staging
            trust, reason = _staging.classify_trust({**source, **{k: v for k, v in value.items() if k not in source}})
            if trust == "untrusted":
                return _staging.untrusted_store_for(self)._append({**value, "trust": "untrusted", "untrusted_reason": reason})
        return self._append(value)

    def search_untrusted(self, query: str, **kwargs: Any) -> dict[str, Any]:
        """显式查看非可信分区（默认检索不跨区）。参数同 search_page。"""
        from . import process_staging as _staging
        return _staging.untrusted_store_for(self).search_page(query, **kwargs)

    def confirm_untrusted(self, process_memory_id: str, verification_evidence: list[Any]) -> dict[str, Any]:
        """经独立验证后转正：在可信库追加一条同 id 的记录（带 promoted_from_untrusted 与验证证据），
        非可信分区里的原记录标为 promoted（不删除）。没有独立验证者就拒绝。"""
        from . import process_staging as _staging
        evidence = _list(verification_evidence)
        if not _has_verifier(evidence):
            raise ValueError("verification_evidence_required")
        other = _staging.untrusted_store_for(self)
        with other.locked():
            data = other._read_strict()
            row = next((r for r in data["records"] if r.get("process_memory_id") == process_memory_id), None)
            if row is None:
                raise ValueError("process_memory_record_not_found")
            if row.get("status") == "promoted":
                raise ValueError("untrusted_record_already_promoted")
            trusted = {k: v for k, v in row.items() if k not in {"trust", "untrusted_reason", "status"}}
            trusted.update({"verification_evidence": list(row.get("verification_evidence") or []) + evidence, "promoted_from_untrusted": True,
                            "trust": "verified_after_untrusted", "updated_at": _now()})
            result = self._append(normalize_record(trusted))
            row["status"] = "promoted"
            row["promoted_at"] = _now()
            other._write(data)
        return result

    def auto_promote_if_due(self, *, limit: int = 100, min_interval_seconds: float | None = None, clock=time.monotonic) -> dict[str, Any]:
        """Rate-limited entry for the per-tool-call path: run ``auto_promote_verified_process`` at most once per interval.

        One MCP adapter process serves one session, so the last-run time is kept per store path in this process.
        A skipped call returns ``{"episodes": 0, "patterns": 0, "skipped": "rate_limited"}`` and touches nothing, not even a
        read: a pass costs about 0.5 s on a large store (reading the whole base file, tens of MB), and the traces it would have looked at are
        still among the latest ``limit`` on the next pass. ``EVOLVING_PROFILE_PROCESS_AUTO_PROMOTE_MIN_INTERVAL`` (seconds,
        default 60, 0 = never skip) sets the interval; the batch/backfill callers keep calling
        ``auto_promote_verified_process`` directly and are not limited.
        """
        interval = auto_promote_min_interval() if min_interval_seconds is None else max(0.0, float(min_interval_seconds))
        key = str(self.path)
        now = float(clock())
        if interval > 0:
            last = _AUTO_PROMOTE_LAST_RUN.get(key)
            if last is not None and 0 <= now - last < interval:
                _fire("process_auto_promote_rate_limit", True)
                return {"episodes": 0, "patterns": 0, "skipped": "rate_limited"}
        _fire("process_auto_promote_rate_limit", False)
        result = self.auto_promote_verified_process(limit=limit)
        _AUTO_PROMOTE_LAST_RUN[key] = now
        return result

    @serialized_mutation
    def auto_promote_verified_process(self, *, limit: int = 100, allow_episodes: bool = True, allow_patterns: bool = True) -> dict[str, int]:
        """Automatically derive Episodes and Patterns from verified receipts.

        This is intentionally evidence-driven: no human confirmation is needed,
        but a trace must carry an independent verifier receipt.  The resulting
        records remain shadow/candidate until transfer and rollout gates pass.
        """
        raw_rows = self._read().get("records") or []
        # 只规范化真正用到的行（最近 limit 条 trace、全部 episode/pattern）；其余约 98% 的回执不必逐条规范化。
        records = [self._projected(row) if (row.get("kind") if isinstance(row, dict) else None) in {"episode", "pattern"} else row for row in raw_rows]
        episode_sources = {str(source) for row in records if row.get("kind") == "episode" for source in row.get("source_trace_ids") or []}
        added_episodes = 0
        traces = [row for row in records if isinstance(row, dict) and row.get("kind") == "trace"
                  and not _psv.is_error_fix_record(row)][-max(1, int(limit)):]
        for trace in [self._projected(row) for row in traces]:
            if not allow_episodes:
                continue
            trace_id = str(trace.get("process_memory_id"))
            if trace_id in episode_sources or not _has_verifier(trace.get("verification_evidence") or []):
                continue
            if trace.get("outcome") not in {"correct", "recovered", "partially_correct"}:
                continue
            self.promote_episode(trace_id, {
                "text": f"自动提炼过程事件：{str(trace.get('text') or '')[:2400]}",
                "failure_signature": trace.get("failure_signature") or [],
                "repair_actions": trace.get("repair_actions") or [],
                "verification_evidence": trace.get("verification_evidence") or [],
                "transfer_scope": {"transfer_status": "candidate"},
                "rollout_state": "shadow",
                "auto_derived": True,
            }, trace=trace)
            added_episodes += 1
        # 没有新增 episode 时存储没变，不必再整库读一遍（旧行为每次调用都读两遍）。
        refreshed = self.all() if added_episodes else [row for row in records if isinstance(row, dict) and row.get("kind") in {"episode", "pattern"}]
        groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        for row in refreshed:
            if row.get("kind") != "episode" or row.get("maturity") not in {"verified", "replicated", "generalized"}:
                continue
            key = tuple(sorted([*(row.get("task_archetype") or ["other"]), *(row.get("process_dimensions") or []), *(row.get("failure_signature") or [])]))
            groups.setdefault(key, []).append(row)
        existing_derived = {tuple(sorted(str(item) for item in (row.get("derived_from") or []))) for row in refreshed if row.get("kind") == "pattern"}
        added_patterns = 0
        for key, episodes in groups.items():
            if not allow_patterns:
                continue
            contexts = {json.dumps(row.get("primary_context") or {}, sort_keys=True) for row in episodes}
            ids = [str(row.get("process_memory_id")) for row in episodes]
            if len(ids) < 2 or len(contexts) < 2 or tuple(sorted(ids)) in existing_derived:
                continue
            self.promote_pattern(ids, {
                "text": "自动提炼可复用过程模式：" + "、".join(key),
                "transfer_scope": {"transfer_status": "candidate"},
                "rollout_state": "shadow",
                "auto_derived": True,
            })
            added_patterns += 1
        return {"episodes": added_episodes, "patterns": added_patterns}

    @serialized_mutation
    def record_process_observation(self, observation: dict[str, Any]) -> dict[str, Any]:
        value = normalize_record({**observation, "kind": "process_observation", "maturity": "observed", "outcome": observation.get("outcome") or "ambiguous", "source_trace_ids": observation.get("source_trace_ids") or [f"historical:{observation.get('primary_context', {}).get('session_id', 'unknown')}:{observation.get('observation_key', _id('observation'))}"], "intervention_level": "observe"})
        return self._route_append(observation, value)

    @serialized_mutation
    def record_process_draft(self, draft: dict[str, Any]) -> dict[str, Any]:
        """Store an optional short Agent-authored brief without model work."""
        if not isinstance(draft, dict) or not str(draft.get("text") or "").strip():
            raise ValueError("process_draft_text_required")
        if len(str(draft.get("text"))) > 3000:
            raise ValueError("process_draft_too_long")
        if not draft.get("failure_signature") and not draft.get("repair_actions"):
            raise ValueError("process_draft_requires_failure_or_repair")
        if not draft.get("source_trace_ids"):
            raise ValueError("process_draft_source_trace_required")
        value = normalize_record({
            **draft,
            "kind": "process_draft",
            "maturity": "diagnosed",
            "outcome": draft.get("outcome") or "recovered",
            "source_trace_ids": draft.get("source_trace_ids"),
            "process_memory_id": _id("draft"),
            "intervention_level": "observe",
        })
        return self._append(value)

    @serialized_mutation
    def promote_episode(self, trace_id: str, payload: dict[str, Any], *, trace: dict[str, Any] | None = None) -> dict[str, Any]:
        """``trace``: already-loaded source row, so batch promotion does not re-read the store per item."""
        trace = trace or next((item for item in self.all() if item.get("process_memory_id") == trace_id and item.get("kind") == "trace"), None)
        if trace is None:
            raise ValueError("process_memory_trace_not_found")
        evidence = _list(payload.get("verification_evidence"))
        if not _has_verifier(evidence):
            raise ValueError("verification_evidence_required")
        return self._append(normalize_record({**trace, **payload, "kind": "episode", "maturity": "verified", "source_trace_ids": [trace_id], "process_memory_id": _id("episode")}))

    @serialized_mutation
    def promote_pattern(self, episode_ids: list[str], payload: dict[str, Any]) -> dict[str, Any]:
        records = self._resolve_sources([str(item) for item in episode_ids])
        if len(records) < 2 or any(item.get("kind") != "episode" or item.get("maturity") not in {"verified", "replicated", "generalized"} for item in records):
            raise ValueError("pattern_requires_verified_episodes")
        traces = [trace_id for item in records for trace_id in item.get("source_trace_ids") or []]
        payload = self._promoted_payload(records, payload)
        record = normalize_record({**payload, "kind": "pattern", "maturity": "replicated", "task_archetype": records[0].get("task_archetype"), "process_dimensions": records[0].get("process_dimensions"), "phase": records[0].get("phase", "reflect"), "outcome": "recovered", "source_trace_ids": sorted(set(traces)), "derived_from": episode_ids, "verification_evidence": [{"verifier_kind": "episode_replication", "status": "passed", "ids": episode_ids}], "process_memory_id": _id("pattern")})
        return self._append(self._with_version_fields(record))

    @serialized_mutation
    def promote_skill(self, pattern_ids: list[str], payload: dict[str, Any]) -> dict[str, Any]:
        records = self._resolve_sources([str(item) for item in pattern_ids])
        if not records or any(item.get("kind") != "pattern" or item.get("maturity") not in {"replicated", "generalized"} for item in records):
            raise ValueError("skill_requires_replicated_patterns")
        traces = [trace_id for item in records for trace_id in item.get("source_trace_ids") or []]
        payload = self._promoted_payload(records, payload)
        gate_verdict = None
        if _gate.gate_enabled():
            gate_verdict = _gate.gate_for_skill_promotion(self.all(), records, judge=self.surprise_judge)
            self._log_gate({"at": _now(), "pattern_ids": [str(i) for i in pattern_ids], **gate_verdict.as_dict()})
            if gate_verdict.layer != "skill":
                # 不丢：来源 pattern/episode/trace 都原样在库里；这里不新建技能，只返回结论并留痕。
                return {"held_by_distill_gate": True, "layer": gate_verdict.layer, "decision": gate_verdict.decision,
                        "reasons": gate_verdict.reasons, "source_ids": [str(i) for i in pattern_ids], "gate": gate_verdict.as_dict()}
            payload = {**payload, "distill_gate": gate_verdict.as_dict()}
        record = normalize_record({**payload, "kind": "skill", "maturity": "verified", "task_archetype": records[0].get("task_archetype"), "process_dimensions": records[0].get("process_dimensions"), "phase": records[0].get("phase", "reflect"), "outcome": "correct", "source_trace_ids": sorted(set(traces)), "derived_from": pattern_ids, "verification_evidence": [{"verifier_kind": "pattern_replication", "status": "passed", "ids": pattern_ids}], "process_memory_id": _id("skill")})
        return self._append(self._with_version_fields(record))

    def _with_version_fields(self, record: dict[str, Any]) -> dict[str, Any]:
        """H1：开关打开时给新技能/模式补谱系、版本号与 supersedes（上一版本原样保留，可用 rollback_to_version 回滚）。"""
        if not _layers.layer_fields_enabled():
            return record
        fields = _layers.layer_fields_for_new_record(self.all(), record, enabled=True)
        merged = {**record, **{k: v for k, v in fields.items() if k != "supersedes"}}
        if fields.get("supersedes"):
            merged["supersedes"] = list(dict.fromkeys([*(record.get("supersedes") or []), *fields["supersedes"]]))
        return merged

    def rollback_to_version(self, lineage: str, target_version: int, *, reason: str = "", kind: str = "skill") -> dict[str, Any]:
        """把技能（或 pattern）谱系回滚到指定版本：更高版本标 rolled_back，目标版本恢复；不删除任何版本，幂等。"""
        return _layers.rollback_skill_lineage(self, lineage, int(target_version), reason=reason, kind=kind)

    def _log_gate(self, entry: dict[str, Any]) -> None:
        """提炼门槛的每次裁决追加一行到 <库>.distill-gate.jsonl（留痕，不进检索，不影响写入成败）。"""
        try:
            path = self.path.with_name(self.path.stem + ".distill-gate.jsonl")
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    @serialized_mutation
    def record_skill_candidate(self, pattern_ids: list[str], payload: dict[str, Any]) -> dict[str, Any]:
        """Keep a source-backed skill hypothesis visible without making it retrievable.

        Historical imports often contain enough repeated shape to show a useful
        runbook candidate, but not enough independent task verification to publish
        it.  This explicit middle layer prevents the UI from presenting an empty
        skill section while preserving the default search gate (maturity must be
        verified/replicated/generalized and rollout must be active).
        """
        records = self._resolve_sources([str(item) for item in pattern_ids])
        if not records or any(item.get("kind") != "pattern" for item in records):
            raise ValueError("skill_candidate_requires_patterns")
        if any(item.get("maturity") not in {"diagnosed", "replicated", "generalized", "verified"} for item in records):
            raise ValueError("skill_candidate_pattern_maturity_invalid")
        traces = [trace_id for item in records for trace_id in item.get("source_trace_ids") or []]
        inherited = self._shared_field(records, "model_profile")
        if not inherited:
            inherited = {"family": "historical_unknown", "version": "candidate"}
        context = self._shared_field(records, "primary_context")
        if not context:
            context = {"scope": "historical_candidate_cluster"}
        value = normalize_record({
            **payload,
            "kind": "skill",
            "maturity": "diagnosed",
            "status": "candidate",
            "task_archetype": records[0].get("task_archetype"),
            "process_dimensions": sorted({dimension for record in records for dimension in record.get("process_dimensions") or []}),
            "phase": records[0].get("phase", "reflect"),
            "outcome": "ambiguous",
            "source_trace_ids": sorted(set(traces)),
            "derived_from": pattern_ids,
            "verification_evidence": [{"verifier_kind": "source_check", "status": "passed", "scope": "candidate_shape_only", "pattern_ids": pattern_ids}],
            "transfer_scope": {"transfer_status": "unknown"},
            "rollout_state": "shadow",
            "promotion_allowed": False,
            "candidate_reason": "repeated historical pattern shape; independent task verification still required",
            "model_profile": inherited,
            "primary_context": context,
            "process_memory_id": _id("skill_candidate"),
        })
        return self._append(value)

    def _search_corpus(self) -> dict[str, Any]:
        """检索候选来源：默认是全部原始记录；开关开启时是可检索视图（去掉纯工具回执噪声）。

        视图任何失败都退回原始层，保证检索不因派生物出问题而不可用。
        """
        if _psv.view_enabled() and _psv._stat_of(self.path) is not None:
            try:
                view = _psv.SearchView(_psv.view_path_for(self.path), self.path)
                if not view.is_current():
                    with self.locked():
                        if not view.is_current():
                            data = self._read()
                            view.rebuild(data.get("records") or [], data.get("profiles") or {})
                loaded = view.load()
                projected = []
                for row in loaded["records"]:
                    try:
                        projected.append(normalize_record(row))
                    except (TypeError, ValueError):
                        projected.append(project_task_outcome(row))
                return {"records": projected, "known_ids": loaded["all_ids"], "total": loaded["total"], "view_excluded": loaded["excluded"]}
            except Exception as quiet_exc:  # noqa: BLE001
                _note_quiet("process_memory._search_corpus", quiet_exc)
        records = self.all()
        return {"records": records, "known_ids": self._source_id_index(records), "total": len(records), "view_excluded": None}

    def _ranked_search_with_audit(self, query: str, *, compatibility: dict[str, Any] | None = None, task_archetype: str | None = None, primary_context: dict[str, Any] | None = None, experiment_id: str | None = None, include_unverified: bool = False, minimum_relevance: str | None = None, policy: dict[str, Any] | None = None, main_query: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        corpus = self._search_corpus()
        records, known_ids, total_records = corpus["records"], corpus["known_ids"], corpus["total"]
        candidates = []
        # Count only the first rejecting gate. This distinguishes an explicit
        # mature-only request from a content-relevance zero without exposing
        # excluded record bodies, contexts, or compatibility values.
        excluded_by_gate = dict.fromkeys(("diagnostic", "error_fix_ledger", "rollout", "status_or_drift", "maturity", "context", "compatibility"), 0)
        if corpus["view_excluded"] is not None:
            excluded_by_gate["search_view_noise"] = sum(corpus["view_excluded"].values())
        for record in records:
            if _is_diagnostic_process_record(record):
                excluded_by_gate["diagnostic"] += 1
                continue
            if _psv.is_error_fix_record(record):
                excluded_by_gate["error_fix_ledger"] += 1
                continue
            rollout = record.get('rollout_state', 'active')
            if rollout in {'shadow', 'rolled_back'} or (rollout == 'canary' and (not experiment_id or experiment_id != record.get('experiment_id'))):
                excluded_by_gate["rollout"] += 1
                continue
            if record.get("status") in {"deprecated", "blocked"} or record.get("drift_status") in {"deprecated", "revalidation_required"}:
                excluded_by_gate["status_or_drift"] += 1
                continue
            if not include_unverified and record.get("maturity") not in {"verified", "replicated", "generalized"}:
                excluded_by_gate["maturity"] += 1
                continue
            record_families = set(record.get("task_archetype") or [])
            # No task-family constraint means the family is unknown, not a
            # match.  Treating an omitted filter as a match would turn the
            # recall-first fallback into an all-records fallback.
            family_match = bool(task_archetype) and task_archetype in record_families
            if primary_context and any((record.get("primary_context") or {}).get(k) != v for k, v in primary_context.items()):
                # Context mismatch is a soft penalty unless the record carries
                # an explicit conflicting project/session identity.
                if any((record.get("primary_context") or {}).get(k) not in (None, "", v) for k, v in primary_context.items()):
                    excluded_by_gate["context"] += 1
                    continue
            compatibility_match_value = compatibility_match(record, compatibility)
            # A caller-supplied model/tool compatibility constraint is a hard
            # isolation boundary.  Recall-first may keep weak lexical matches
            # inside that boundary, but must never mix an explicitly
            # incompatible model family or version into the candidate set.
            if compatibility and not compatibility_match_value:
                excluded_by_gate["compatibility"] += 1
                continue
            context_match = bool(primary_context) and all((record.get("primary_context") or {}).get(k) == v for k, v in primary_context.items())
            related_by_scope = family_match or (bool(compatibility) and compatibility_match_value) or context_match
            copy = self.audit_source_integrity(record, known_ids=known_ids)
            copy["recall_match_audit"] = {"task_family_match": family_match, "compatibility_match": compatibility_match_value, "context_match": context_match, "related_by_scope": related_by_scope}
            copy["readback_tool"] = "read_agent_process_memory"
            copy["readback_boundary"] = "Agent Process Memory record; do not pass its pm_* ID to user-memory read_source."
            candidates.append(copy)
        resolved = self._search_relevance_policy(policy, minimum_relevance)
        with memoized_classification():
            rows, audit = apply_relevance_policy(query, candidates, resolved, main_query=main_query)
        audit.update({"eligible_candidate_count": len(candidates), "scope_or_maturity_excluded_count": total_records - len(candidates),
                      "eligibility_audit": {"include_unverified": bool(include_unverified), "total_record_count": total_records,
                                            "eligible_candidate_count": len(candidates), "excluded_by_gate": excluded_by_gate}})
        if _prerank.prerank_enabled():
            rows = _prerank.rerank(query, main_query, rows)
        for row in rows:
            row["recall_match_audit"]["lexical_term_hits"] = len(row["relevance_match_signals"].get("matched_terms") or [])
        # Dates remain metadata, never overwrite relevance or outrank relations.
        return rows, audit

    def _ranked_search(self, query: str, *, compatibility: dict[str, Any] | None = None, task_archetype: str | None = None, primary_context: dict[str, Any] | None = None, experiment_id: str | None = None, include_unverified: bool = False, minimum_relevance: str | None = None, policy: dict[str, Any] | None = None, main_query: str | None = None) -> list[dict[str, Any]]:
        return self._ranked_search_with_audit(query, compatibility=compatibility, task_archetype=task_archetype, primary_context=primary_context, experiment_id=experiment_id, include_unverified=include_unverified, minimum_relevance=minimum_relevance, policy=policy, main_query=main_query)[0]

    @staticmethod
    def _search_relevance_policy(policy: dict[str, Any] | None, minimum_relevance: str | None) -> dict[str, Any]:
        if policy and "effective_level" in policy:
            settings = {"recall_policy": {"default_min_relevance": policy["effective_level"]}}
            if minimum_relevance is None:
                resolve_min_relevance(settings, "agent_memory")  # Validate without erasing request audit.
                return dict(policy)
            decision = resolve_min_relevance(settings, "agent_memory", requested=minimum_relevance)
            decision.update({key: policy[key] for key in ("configured_level", "configuration_source", "global_level", "plane_setting") if key in policy})
            decision["reasons"] = list(dict.fromkeys([*(policy.get("reasons") or []), *decision["reasons"]]))
            return {**policy, **decision}
        return resolve_min_relevance(policy, "agent_memory", requested=minimum_relevance)

    def search_page(self, query: str, *, compatibility: dict[str, Any] | None = None, task_archetype: str | None = None, primary_context: dict[str, Any] | None = None, experiment_id: str | None = None, include_unverified: bool = False, offset: int = 0, limit: int = 8, minimum_relevance: str | None = None, policy: dict[str, Any] | None = None, main_query: str | None = None) -> dict[str, Any]:
        ranked, audit = self._ranked_search_with_audit(query, compatibility=compatibility, task_archetype=task_archetype, primary_context=primary_context, experiment_id=experiment_id, include_unverified=include_unverified, minimum_relevance=minimum_relevance, policy=policy, main_query=main_query)
        start = max(0, int(offset or 0))
        size = max(1, min(int(limit or 8), 50))
        page = []
        for copy in ranked[start:start + size]:
            exposure = dict(copy.get("selection_exposure") or {})
            exposure["shown"] = int(exposure.get("shown") or 0) + 1
            copy["selection_exposure"] = exposure
            page.append(copy)
        next_offset = start + len(page) if start + len(page) < len(ranked) else None
        resolved = self._search_relevance_policy(policy, minimum_relevance)
        return {"records": page, "total_count": len(ranked), "offset": start, "page_size": size, "next_offset": next_offset, "relevance_policy": resolved, "relevance_audit": audit}

    def search(self, query: str, *, compatibility: dict[str, Any] | None = None, task_archetype: str | None = None, primary_context: dict[str, Any] | None = None, experiment_id: str | None = None, include_unverified: bool = False, limit: int = 8, minimum_relevance: str | None = None, policy: dict[str, Any] | None = None, main_query: str | None = None) -> list[dict[str, Any]]:
        return self.search_page(query, compatibility=compatibility, task_archetype=task_archetype, primary_context=primary_context, experiment_id=experiment_id, include_unverified=include_unverified, limit=limit, minimum_relevance=minimum_relevance, policy=policy, main_query=main_query)["records"]

    @serialized_mutation
    def record_capability_observation(self, observation: dict[str, Any]) -> dict[str, Any]:
        if str(observation.get("verifier_kind") or "") == "agent_self_report":
            raise ValueError("capability_verifier_required")
        if not _verifier_is_independent({**observation, "status": observation.get("status") or "passed"}):
            raise ValueError("capability_verifier_required")
        data = self._read_strict()
        sample_id = observation.get('sample_id')
        if sample_id:
            existing = next((row for row in data['records'] if row.get('kind') == 'capability_observation'
                             and row.get('sample_id') == sample_id and row.get('bank_id') == observation.get('bank_id')), None)
            if existing:
                return existing
        version = str(observation.get("model_version") or "")
        key = "|".join(str(observation.get(field) or "unknown") for field in ("model_family", "task_archetype", "phase")) + (f"|{version}" if version else "")
        old = dict(data.get("profiles", {}).get(key) or {"sample_count": 0, "success_count": 0, "failure_count": 0})
        outcome = str(observation.get("outcome") or "unknown").lower()
        recovered = outcome == "recovered"
        success = outcome in {"success", "correct", "passed", "recovered"}
        failure = outcome in {"failure", "failed", "incorrect", "regressed"}
        old["sample_count"] = int(old.get("sample_count") or 0) + 1
        old["success_count"] = int(old.get("success_count") or 0) + (1 if success else 0)
        old["failure_count"] = int(old.get("failure_count") or 0) + int(failure)
        old["first_pass_success_count"] = int(old.get("first_pass_success_count") or 0) + int(success and not recovered)
        old["recovery_success_count"] = int(old.get("recovery_success_count") or 0) + int(recovered)
        old["unknown_count"] = int(old.get("unknown_count") or 0) + int(not success and not failure)
        n = old["success_count"] + old["failure_count"]
        old["assessed_count"] = n
        old["confidence_interval"] = [0.0, 1.0]
        if n:
            rate = old["success_count"] / n
            z = 1.96
            denominator = 1 + z * z / n
            center = (rate + z * z / (2 * n)) / denominator
            margin = z * math.sqrt((rate * (1 - rate) + z * z / (4 * n)) / n) / denominator
            old["confidence_interval"] = [max(0.0, center - margin), min(1.0, center + margin)]
        old["confidence"] = "unknown" if n < 5 else ("high" if old["confidence_interval"][0] >= 0.65 else "medium")
        old.update({"model_family": observation.get("model_family"), "model_version": observation.get("model_version"), "task_archetype": observation.get("task_archetype"), "phase": observation.get("phase"), "last_observed_at": _now(), "time_window": {"start": old.get("time_window", {}).get("start") or _now(), "end": _now()}})
        data.setdefault("profiles", {})[key] = old
        evidence = _list(observation.get("verification_evidence")) or [{"verifier_kind": observation.get("verifier_kind"), "status": observation.get("status") or "passed", "scope": observation.get("verification_scope") or "task_result", **({"evidence_refs": observation["evidence_refs"]} if observation.get("evidence_refs") else {})}]
        result = normalize_record({"kind": "capability_observation", "phase": str(observation.get("phase") or "observe"), "outcome": outcome, "maturity": "verified", "model_profile": {"family": observation.get("model_family"), "version": observation.get("model_version")}, "task_archetype": [str(observation.get("task_archetype") or "other")], "verification_evidence": evidence, "evidence_refs": _list(observation.get("evidence_refs")), "observation_scope": observation.get("verification_scope") or "task_result", "sample_id": observation.get("sample_id"), "profile": old, "bank_id": observation.get("bank_id"), "primary_context": dict(observation.get("primary_context") or {})})
        # Sample receipt and aggregate commit together. A crash cannot leave
        # a counted sample without its idempotency/source receipt.
        if _journal.journal_enabled():
            self._journal_commit([result], {key: old})
            return result
        data['records'].append(result)
        self._write(data)
        return result

    def capability_profile(self, model_family: str, task_archetype: str, phase: str, model_version: str | None = None) -> dict[str, Any]:
        key = "|".join((str(model_family), str(task_archetype), str(phase))) + (f"|{model_version}" if model_version else "")
        profiles = None
        if _psv.view_enabled():
            try:
                view = _psv.SearchView(_psv.view_path_for(self.path), self.path)
                if view.is_current():
                    profiles = view.profiles()
            except Exception as quiet_exc:  # noqa: BLE001
                _note_quiet("process_memory.capability_profile", quiet_exc)
                profiles = None
        if profiles is None:
            profiles = self._read().get("profiles", {})
        return dict(profiles.get(key) or {"confidence": "unknown", "sample_count": 0, "success_count": 0, "failure_count": 0, "confidence_interval": [0.0, 1.0]})
