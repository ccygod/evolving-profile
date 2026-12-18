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

import re
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest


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
