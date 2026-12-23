"""Audit logging for feature usage tracking.

Provides fire-and-forget audit logging of all mutating and core operations
(retain, recall, reflect, bank CRUD, etc.) across HTTP, MCP, and system transports.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..engine.db_utils import acquire_with_retry
from ..models import RequestContext
from .audit_trace_archive import RecallTraceArchive, compact_recall_response
from .schema import fq_table_explicit

logger = logging.getLogger(__name__)


class AuditLogEntry(BaseModel):
    """A single audit log entry."""

    id: str
    action: str
    transport: str
    bank_id: str | None
    started_at: str | None
    ended_at: str | None
    duration_ms: int | None = Field(
        default=None,
        description="Server-computed duration in milliseconds (started_at → ended_at). Null if not yet completed.",
    )
    request: dict[str, Any] | None
    response: dict[str, Any] | None
    metadata: dict[str, Any]


class AuditLogListResponse(BaseModel):
    """Response model for list audit logs endpoint."""

    bank_id: str
    total: int
    limit: int
    offset: int
    items: list[AuditLogEntry]


class AuditLogStatsBucket(BaseModel):
    """A single time bucket in audit log stats."""

    time: str
    actions: dict[str, int]
    total: int


class AuditLogStatsResponse(BaseModel):
    """Response model for audit log stats endpoint."""

    bank_id: str
    period: str
    trunc: str
    start: str
    buckets: list[AuditLogStatsBucket]


@dataclass
class AuditEntry:
    """A single audit log entry."""

    action: str
    transport: str  # "http", "mcp", "system"
    bank_id: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    ended_at: datetime | None = None
    request: dict[str, Any] | None = None
    response: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _json_default(obj: Any) -> str:
    """JSON serializer for objects not serializable by default."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, bytes):
        return "<bytes>"
    if isinstance(obj, set):
        return list(obj)
    return str(obj)


def _safe_json(data: Any) -> str | None:
    """Serialize data to JSON string, returning None on failure."""
    if data is None:
        return None
    try:
        return json.dumps(data, default=_json_default)
    except Exception:
        logger.debug("Failed to serialize audit data", exc_info=True)
        return None


class AuditLogger:
    """Fire-and-forget audit log writer.

    Retention of old rows is handled by the background :class:`MaintenanceLoop`.
    """

    def __init__(
        self,
        pool_getter: Callable[[], Any],
        schema_getter: Callable[[], str],
        enabled: bool,
        allowed_actions: list[str],
        bank_enabled_resolver: Callable[[str, RequestContext | None], Awaitable[bool]] | None = None,
        trace_archive: RecallTraceArchive | None = None,
    ) -> None:
        self._pool_getter = pool_getter
        self._schema_getter = schema_getter
        self._enabled = enabled
        self._allowed_actions: frozenset[str] | None = frozenset(allowed_actions) if allowed_actions else None
        # Resolves the hierarchical ``audit_log_enabled`` for one bank
        # (env -> tenant -> bank). None means "no per-bank resolution wired",
        # in which case the global value alone decides.
        self._bank_enabled_resolver = bank_enabled_resolver
        archive_root = os.getenv(
            "EVOLVING_PROFILE_AUDIT_TRACE_ARCHIVE_ROOT",
            str(Path.home() / ".evolving-profile" / "audit" / "recall-trace-archive"),
        )
        self._trace_archive = trace_archive or RecallTraceArchive(Path(archive_root))

    def action_allowed(self, action: str) -> bool:
        """Global action-allowlist check. Cheap, synchronous, bank-independent.

        The allowlist is deployment-wide, so this is a valid pre-filter to skip
        work for actions that can never be audited. It deliberately does NOT
        consult the enabled flag: that is per-bank overridable, so a bank may
        turn auditing ON even when the deployment default is off.
        """
        if self._allowed_actions is None:
            return True
        return action in self._allowed_actions

    async def should_log(self, action: str, bank_id: str | None, context: RequestContext | None = None) -> bool:
        """Full audit decision: action allowlist AND the bank's resolved switch.

        ``audit_log_enabled`` is hierarchical (env -> tenant -> bank), so the
        effective value depends on which bank the action targets. Falls back to
        the global value when there is no bank in scope or no resolver wired.
        """
        if not self.action_allowed(action):
            return False
        if bank_id is None or self._bank_enabled_resolver is None:
            return self._enabled
        try:
            return await self._bank_enabled_resolver(bank_id, context)
        except Exception as e:
            # Never let a config-resolution failure break the request. Fall back
            # to the deployment default: a transient DB blip must not silently
            # create an audit gap for a bank meant to be audited. The tradeoff is
            # the opt-out direction — a bank that overrode to false under a
            # default-on deployment will be audited during the outage. We accept
            # that: a few extra audit rows during a DB blip is the safer failure
            # than dropping records that compliance may require.
            logger.warning(f"Audit config resolution failed for bank={bank_id}: {e}; using global default")
            return self._enabled

    def log_fire_and_forget(self, entry: AuditEntry) -> None:
        """Schedule an audit write as a background task.

        Assumes the caller already made the audit decision via ``should_log``;
        only the bank-independent allowlist is re-checked here.
        """
        if not self.action_allowed(entry.action):
            return
        # Evaluation / probe traffic (X-EP-Synthetic) is still audited, but marked so it can be filtered.
        # Every audit writer (HTTP, MCP, system, retain) ends here, inside the request's context.
        synthetic = _synthetic_mark()
        if synthetic:
            entry.metadata.setdefault("synthetic", synthetic)
        try:
            asyncio.create_task(self._safe_log(entry))
        except RuntimeError:
            # No running event loop (e.g. during shutdown)
            logger.debug("Cannot schedule audit log write: no running event loop")

    async def _safe_log(self, entry: AuditEntry) -> None:
        """Write audit entry to DB. Errors are logged, never raised."""
        pool = self._pool_getter()
        if pool is None:
            logger.debug("Audit log skipped: pool not available")
            return
        try:
            # fq_table_explicit qualifies per dialect: "schema".audit_log on
            # PostgreSQL, bare audit_log on Oracle (where the schema is set at the
            # session level). A raw f"{schema}.audit_log" produced public.audit_log
            # on Oracle, where "public" is a reserved word — every write failed
            # with ORA-00903 even though the table exists.
            table = fq_table_explicit("audit_log", self._schema_getter())
            response = entry.response
            metadata = dict(entry.metadata)
            if entry.action == "recall" and isinstance(response, dict):
                response, archive_metadata = recall_audit_payload(response, metadata, self._trace_archive)
                metadata.update(archive_metadata)
            async with acquire_with_retry(pool, max_retries=1) as conn:
                await conn.execute(
                    f"""
                    INSERT INTO {table}
                        (id, action, transport, bank_id, started_at, ended_at, request, response, metadata)
                    VALUES
                        ($1, $2, $3, $4, $5, $6, $7::jsonb, $8::jsonb, $9::jsonb)
                    """,
                    uuid.uuid4(),
                    entry.action,
                    entry.transport,
                    entry.bank_id,
                    entry.started_at,
                    entry.ended_at,
                    _safe_json(entry.request),
                    _safe_json(response),
                    _safe_json(metadata) or "{}",
                )
        except Exception as e:
            logger.warning(f"Audit log write failed for action={entry.action}: {e}")


def recall_audit_payload(response: dict, metadata: dict, archive: Any) -> tuple[dict, dict]:
    """What a recall writes to the audit row, and what it sends to the trace archive.

    Synthetic traffic (evaluation runs, hook probes) keeps its final results in the audit row but its
    detailed trace is dropped instead of archived: one evaluation run of a few hundred questions used
    to add well over a gigabyte of traces nobody reads, and the archive has no expiry.
    """
    if metadata.get("synthetic") and "trace" in response:
        trimmed = {key: value for key, value in response.items() if key != "trace"}
        return slim_recall_results(trimmed), {
            "trace_archive": {"status": "skipped_synthetic", "synthetic": str(metadata["synthetic"])}
        }
    hot_response, archive_metadata = compact_recall_response(response, archive)
    return slim_recall_results(hot_response), archive_metadata


# Result metadata worth keeping in the audit row; the rest (source record, authority, retained item
# ids, hashes) is a copy of ``memory_units.metadata`` and can be looked up by the result's id.
_AUDIT_RESULT_METADATA_KEYS = ("source", "project")


def slim_recall_results(response: dict) -> dict:
    """Drop the copied per-result metadata: it was about 70% of every recall audit row, and the
    audit table is carried by the database and by each full backup.

    Results without an id keep their metadata, because nothing else could identify them. The caller's
    objects are not changed.
    """
    results = response.get("results")
    if not isinstance(results, list):
        return response
    slim = []
    for item in results:
        if isinstance(item, dict) and item.get("id") and isinstance(item.get("metadata"), dict):
            kept = {key: item["metadata"][key] for key in _AUDIT_RESULT_METADATA_KEYS if key in item["metadata"]}
            item = {**item, "metadata": kept}
        slim.append(item)
    return {**response, "results": slim}


def _synthetic_mark() -> str | None:
    """The synthetic-traffic marker of the current request (``eval`` / ``hook_probe``), if any.

    Switch ``EVOLVING_PROFILE_API_AUDIT_SYNTHETIC_MARK`` (default on; adds one metadata key).
    """
    if os.environ.get("EVOLVING_PROFILE_API_AUDIT_SYNTHETIC_MARK", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    from .request_origin import current_synthetic

    return current_synthetic()


@asynccontextmanager
async def audit_context(
    audit_logger: AuditLogger | None,
    action: str,
    transport: str,
    bank_id: str | None = None,
    request: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    context: RequestContext | None = None,
):
    """Async context manager that times the operation and writes audit on exit.

    Usage:
        async with audit_context(logger, "retain", "http", bank_id, request_dict) as entry:
            result = await do_work()
            entry.response = result_dict
    """
    if audit_logger is None or not await audit_logger.should_log(action, bank_id, context):
        entry = AuditEntry(action=action, transport=transport, bank_id=bank_id)
        yield entry
        return

    entry = AuditEntry(
        action=action,
        transport=transport,
        bank_id=bank_id,
        started_at=datetime.now(timezone.utc),
        request=request,
        metadata=metadata or {},
    )
    try:
        yield entry
    finally:
        entry.ended_at = datetime.now(timezone.utc)
        audit_logger.log_fire_and_forget(entry)
