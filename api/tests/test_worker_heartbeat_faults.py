"""A single failed heartbeat must not cost a healthy task its lease."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from evolving_profile_api.worker.poller import WorkerPoller


def make(beats):
    p = object.__new__(WorkerPoller)
    p._worker_id, p._heartbeat_interval_seconds, p._reclaim_interval_seconds, p._last_reclaim_at = "w", 0.01, 60, 0.0
    p._leased_tasks, p._active_tasks, p.log = {}, {}, []

    async def heartbeat(op, schema, **kw):
        p.log.append("beat")
        r = beats.pop(0) if beats else True
        if isinstance(r, Exception):
            raise r
        return r
    p.heartbeat = heartbeat
    return p


TASK = SimpleNamespace(operation_id="o", all_operation_ids=["o"], schema=None, lease_id="l", claim_version=1)


@pytest.mark.asyncio
async def test_heartbeat_goes_on_after_a_database_hiccup():
    p = make([OSError("reset"), OSError("reset")])
    t = asyncio.create_task(p._heartbeat_loop(TASK))
    await asyncio.sleep(0.15)
    running = not t.done()
    t.cancel()
    assert running and len(p.log) >= 4


@pytest.mark.asyncio
async def test_heartbeat_stops_when_the_lease_is_lost():
    p = make([False])
    await asyncio.wait_for(p._heartbeat_loop(TASK), 1)
    assert p.log == ["beat"]


async def _sweep(beats):
    p = make(beats)
    bg = asyncio.create_task(asyncio.sleep(5))
    p._leased_tasks["o"] = TASK
    p._active_tasks["o"] = SimpleNamespace(bg_task=bg)

    async def schemas():
        return [None]

    async def reclaim(schema):
        p.log.append("reclaim")
        return 0
    p._get_schemas, p.reclaim_expired_tasks = schemas, reclaim
    await p._reclaim_expired_if_due(now=time.monotonic() + 1e6)
    bg.cancel()
    return p


@pytest.mark.asyncio
async def test_running_leases_are_renewed_before_the_sweep():
    assert (await _sweep([])).log == ["beat", "reclaim"]


@pytest.mark.asyncio
async def test_sweep_is_skipped_when_leases_cannot_be_renewed():
    p = await _sweep([OSError("down")])
    assert p.log == ["beat"] and p._last_reclaim_at == 0.0
