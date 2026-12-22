"""Fenced worker writes bind every placeholder to the right argument.

Regression: ``_schedule_retry`` built its fence with ``parameter_offset=2`` while the
statement already used ``$2`` (retry time) and ``$3`` (error message). The leased path
sent six arguments to a five-placeholder statement, asyncpg raised InterfaceError, and
every ``RetryTaskAt`` from a leased task left the row 'processing' until the lease
expired -- after which it was failed as "lease expired (claim fenced)".

The fake connection below behaves like asyncpg's bind step: the number of distinct
placeholders must equal the number of arguments, and each fence column must receive the
value it is compared with.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio


class _StrictConn:
    def __init__(self):
        self.calls = []

    def transaction(self):
        return _Ctx(self)

    async def execute(self, query, *args):
        placeholders = {int(n) for n in re.findall(r"\$(\d+)", query)}
        if placeholders and max(placeholders) != len(args):
            raise RuntimeError(
                f"the server expects {max(placeholders)} arguments for this query, {len(args)} were passed"
            )
        self.calls.append((query, args))
        return "UPDATE 1"


class _Ctx:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *exc):
        return False


class _Backend:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Ctx(self.conn)


def _bound(query: str, args: tuple, column: str):
    match = re.search(rf"{column} = \$(\d+)", query)
    assert match, f"{column} not compared in: {query}"
    return args[int(match.group(1)) - 1]


def _poller():
    from evolving_profile_api.worker import WorkerPoller

    conn = _StrictConn()
    poller = WorkerPoller(backend=_Backend(conn), worker_id="w-test", executor=AsyncMock())
    poller._maybe_update_parent_operation = AsyncMock()
    return poller, conn


def _assert_fence(query, args):
    assert _bound(query, args, "operation_id") == "op-1"
    assert _bound(query, args, "worker_id") == "w-test"
    assert _bound(query, args, "lease_id") == "lease-1"
    assert _bound(query, args, "claim_version") == 3


@pytest.mark.asyncio
async def test_schedule_retry_with_lease_binds_every_placeholder():
    poller, conn = _poller()
    retry_at = datetime(2030, 1, 1, tzinfo=UTC)

    await poller._schedule_retry("op-1", retry_at, "boom", None, lease_id="lease-1", claim_version=3)

    query, args = conn.calls[0]
    _assert_fence(query, args)
    assert _bound(query, args, "next_retry_at") == retry_at
    assert _bound(query, args, "error_message") == "boom"


@pytest.mark.asyncio
async def test_schedule_retry_without_lease_still_binds():
    poller, conn = _poller()
    retry_at = datetime(2030, 1, 1, tzinfo=UTC)

    await poller._schedule_retry("op-1", retry_at, "boom", None)

    query, args = conn.calls[0]
    assert "lease_id IS NULL" in query
    assert _bound(query, args, "next_retry_at") == retry_at
    assert _bound(query, args, "error_message") == "boom"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["defer", "failed", "completed", "heartbeat"])
async def test_other_fenced_writes_bind_every_placeholder(method):
    poller, conn = _poller()
    when = datetime(2030, 1, 1, tzinfo=UTC)
    if method == "defer":
        await poller._defer_operation("op-1", when, "later", None, lease_id="lease-1", claim_version=3)
    elif method == "failed":
        await poller._mark_failed("op-1", "boom", None, lease_id="lease-1", claim_version=3)
    elif method == "completed":
        await poller._mark_completed("op-1", None, lease_id="lease-1", claim_version=3)
    else:
        await poller.heartbeat("op-1", None, lease_id="lease-1", claim_version=3)

    query, args = conn.calls[0]
    _assert_fence(query, args)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["retry", "defer"])
async def test_failed_requeue_write_releases_the_row_instead_of_waiting_for_lease_expiry(kind):
    from evolving_profile_api.worker.exceptions import DeferOperation, RetryTaskAt
    from evolving_profile_api.worker.poller import ClaimedTask

    exc = (
        RetryTaskAt(retry_at=datetime(2030, 1, 1, tzinfo=UTC), message="provider down")
        if kind == "retry"
        else DeferOperation(exec_date=datetime(2030, 1, 1, tzinfo=UTC), reason="later")
    )
    poller, _conn = _poller()
    poller._run_executor = AsyncMock(side_effect=exc)
    poller._schedule_retry_all = AsyncMock(side_effect=RuntimeError("db write failed"))
    poller._defer_all = AsyncMock(side_effect=RuntimeError("db write failed"))
    poller._reclaim_own_processing_tasks = AsyncMock(return_value=1)
    task = ClaimedTask(
        operation_id="op-1",
        task_dict={"type": "consolidation", "bank_id": "bank-x"},
        schema=None,
        lease_id="lease-1",
        claim_version=3,
    )

    await poller._execute_task_inner(task)

    poller._reclaim_own_processing_tasks.assert_awaited_once_with(None, operation_id="op-1")


# --- one finalize-only attempt for a row whose facts are already stored (real statements, scratch schema) ---


class _RealBackend:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Ctx(self.conn)


@pytest_asyncio.fixture
async def scratch_ops():
    """A minimal async_operations table in a scratch schema of the local TEST database."""
    info = Path.home() / ".pg0/instances/hindsight-test/instance.json"
    if not info.is_file():
        pytest.skip("no test PostgreSQL")
    d = json.loads(info.read_text())
    try:
        conn = await asyncpg.connect(
            host="127.0.0.1", port=d["port"], user=d["username"], password=d["password"], database=d["database"], timeout=3
        )
    except Exception:  # noqa: BLE001
        pytest.skip("test PostgreSQL not reachable")
    assert await conn.fetchval("select current_database()") != "evolving_profile"
    schema = "ops_finalize_" + uuid4().hex[:8]
    await conn.execute(f"CREATE SCHEMA {schema}")
    await conn.execute(
        f"""CREATE TABLE {schema}.async_operations (operation_id uuid PRIMARY KEY, status text, worker_id text,
            claimed_at timestamptz, lease_id text, lease_expires_at timestamptz, heartbeat_at timestamptz,
            retry_count int, updated_at timestamptz, completed_at timestamptz, error_message text,
            task_payload jsonb, result_metadata jsonb NOT NULL DEFAULT '{{}}')"""
    )

    async def add(metadata, *, retry_count=1, worker="w-test"):
        op = uuid4()
        await conn.execute(
            f"""INSERT INTO {schema}.async_operations (operation_id, status, worker_id, claimed_at, lease_id,
                lease_expires_at, retry_count, task_payload, result_metadata)
                VALUES ($1, 'processing', $2, now(), 'l', now() - interval '1 minute', $3, '{{}}', $4::jsonb)""",
            op, worker, retry_count, json.dumps(metadata),
        )  # fmt: skip
        return op

    async def reclaim_again(op, worker="w-test"):
        """The same row is claimed again and its lease is lost again."""
        await conn.execute(
            f"""UPDATE {schema}.async_operations SET status='processing', worker_id=$2,
                lease_expires_at = now() - interval '1 minute' WHERE operation_id=$1""",
            op, worker,
        )  # fmt: skip

    async def row(op):
        return dict(await conn.fetchrow(f"SELECT * FROM {schema}.async_operations WHERE operation_id=$1", op))

    try:
        yield conn, schema, add, reclaim_again, row
    finally:
        await conn.execute(f"DROP SCHEMA {schema} CASCADE")
        await conn.close()


DONE = {"facts_committed": True, "document_ids": ["d1"], "facts_committed_document_ids": ["d1"], "unit_ids_count": 4}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["lease", "own", "own_single", "unowned"])
async def test_row_with_all_facts_stored_gets_exactly_one_finalize_attempt(scratch_ops, path):
    from evolving_profile_api.worker import WorkerPoller

    conn, schema, add, reclaim_again, row = scratch_ops
    poller = WorkerPoller(backend=_RealBackend(conn), worker_id="w-test", executor=AsyncMock(), max_retries=1)
    poller._maybe_update_parent_operation = AsyncMock()
    worker = None if path == "unowned" else "w-test"
    op = await add(DONE, worker=worker)

    async def sweep():
        if path == "lease":
            return await poller.reclaim_expired_tasks(schema)
        if path == "unowned":
            return await poller._reclaim_unowned_processing_tasks(schema)
        return await poller._reclaim_own_processing_tasks(schema, operation_id=str(op) if path == "own_single" else None)

    assert await sweep() == 1
    after = await row(op)
    assert (after["status"], after["lease_id"], after["retry_count"]) == ("pending", None, 1)
    assert json.loads(after["result_metadata"]) == {**DONE, "finalize_only_attempt": True}
    poller._maybe_update_parent_operation.assert_not_awaited()

    await reclaim_again(op, worker)
    assert await sweep() == 0
    assert (await row(op))["status"] == "failed"
    poller._maybe_update_parent_operation.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"progress": {"detail": {"facts_committed": 3}}},  # part of the document only: the checkpoint is not set
        {**DONE, "document_ids": ["d1", "d2"]},  # one of two documents stored: a re-run would extract again
        {**DONE, "batch_id": "b"},
    ],
)
async def test_rows_without_the_full_checkpoint_fail_as_before(scratch_ops, metadata):
    from evolving_profile_api.worker import WorkerPoller

    conn, schema, add, _again, row = scratch_ops
    poller = WorkerPoller(backend=_RealBackend(conn), worker_id="w-test", executor=AsyncMock(), max_retries=1)
    poller._maybe_update_parent_operation = AsyncMock()
    op = await add(metadata)
    assert await poller.reclaim_expired_tasks(schema) == 0
    assert (await row(op))["status"] == "failed"


@pytest.mark.asyncio
async def test_rows_inside_the_retry_budget_keep_the_ordinary_retry(scratch_ops):
    from evolving_profile_api.worker import WorkerPoller

    conn, schema, add, _again, row = scratch_ops
    poller = WorkerPoller(backend=_RealBackend(conn), worker_id="w-test", executor=AsyncMock(), max_retries=1)
    op = await add(DONE, retry_count=0)
    assert await poller.reclaim_expired_tasks(schema) == 1
    after = await row(op)
    assert after["retry_count"] == 1 and "finalize_only_attempt" not in json.loads(after["result_metadata"])
