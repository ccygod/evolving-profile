"""Old ``consolidation_failed_at`` stamps heal by themselves, a bounded number of times.

Before: a memory stamped ``consolidation_failed_at`` (for example after a provider outage
pushed consolidation onto a weaker fallback model whose output ran past the cap) was
excluded from every later consolidation until someone ran a bank-wide recover by hand.
"""

import uuid

import pytest

from evolving_profile_api.engine.maintenance import (
    CONSOLIDATION_AUTO_RECOVER_KEY,
    ENV_CONSOLIDATION_FAILED_AUTO_RECOVER_HOURS,
    ENV_CONSOLIDATION_FAILED_AUTO_RECOVER_MAX,
    MaintenanceLoop,
)
from evolving_profile_api.engine.memory_engine import MemoryEngine


async def _bank(memory: MemoryEngine, request_context) -> str:
    bank_id = f"auto-recover-{uuid.uuid4().hex[:8]}"
    await memory.get_bank_profile(bank_id=bank_id, request_context=request_context)
    return bank_id


async def _fact(conn, bank_id, *, failed_hours_ago, attempts=None, consolidated=False, fact_type="experience"):
    fact_id = uuid.uuid4()
    metadata = "{}" if attempts is None else f'{{"{CONSOLIDATION_AUTO_RECOVER_KEY}": "{attempts}"}}'
    await conn.execute(
        """
        INSERT INTO memory_units (id, bank_id, text, fact_type, created_at, metadata,
                                  consolidated_at, consolidation_failed_at)
        VALUES ($1, $2, 'a fictional fact', $3, now(), $4::jsonb,
                CASE WHEN $5 THEN now() ELSE NULL END,
                CASE WHEN $6::float8 IS NULL THEN NULL ELSE now() - make_interval(secs => $6::float8 * 3600) END)
        """,
        fact_id,
        bank_id,
        fact_type,
        metadata,
        consolidated,
        failed_hours_ago,
    )
    return fact_id


async def _state(conn, fact_id):
    return await conn.fetchrow(
        f"SELECT consolidation_failed_at, metadata->>'{CONSOLIDATION_AUTO_RECOVER_KEY}' AS attempts "
        "FROM memory_units WHERE id = $1",
        fact_id,
    )


@pytest.mark.asyncio
async def test_old_failures_return_to_the_pending_pool(memory: MemoryEngine, request_context, monkeypatch):
    monkeypatch.setenv(ENV_CONSOLIDATION_FAILED_AUTO_RECOVER_HOURS, "6")
    monkeypatch.setenv(ENV_CONSOLIDATION_FAILED_AUTO_RECOVER_MAX, "2")
    bank = await _bank(memory, request_context)
    async with memory._pool.acquire() as conn:
        old = await _fact(conn, bank, failed_hours_ago=7)
        old_world = await _fact(conn, bank, failed_hours_ago=7, fact_type="world")
        recent = await _fact(conn, bank, failed_hours_ago=1)
        exhausted = await _fact(conn, bank, failed_hours_ago=48, attempts=2)
        retried_once = await _fact(conn, bank, failed_hours_ago=48, attempts=1)

    recovered = await MaintenanceLoop(memory)._run_failed_consolidation_recover()

    assert recovered >= 3
    async with memory._pool.acquire() as conn:
        for fact_id, attempts in ((old, "1"), (old_world, "1"), (retried_once, "2")):
            row = await _state(conn, fact_id)
            assert row["consolidation_failed_at"] is None
            assert row["attempts"] == attempts
        assert (await _state(conn, recent))["consolidation_failed_at"] is not None
        assert (await _state(conn, exhausted))["consolidation_failed_at"] is not None
        assert (await _state(conn, exhausted))["attempts"] == "2"
        rows = await conn.fetch("SELECT bank_id FROM public.banks_needing_consolidation()")
    assert bank in {r["bank_id"] for r in rows}


@pytest.mark.asyncio
@pytest.mark.parametrize("hours,limit", [("0", "2"), ("6", "0")])
async def test_switch_off_leaves_failures_untouched(memory: MemoryEngine, request_context, monkeypatch, hours, limit):
    monkeypatch.setenv(ENV_CONSOLIDATION_FAILED_AUTO_RECOVER_HOURS, hours)
    monkeypatch.setenv(ENV_CONSOLIDATION_FAILED_AUTO_RECOVER_MAX, limit)
    bank = await _bank(memory, request_context)
    async with memory._pool.acquire() as conn:
        old = await _fact(conn, bank, failed_hours_ago=72)

    assert await MaintenanceLoop(memory)._run_failed_consolidation_recover() == 0

    async with memory._pool.acquire() as conn:
        row = await _state(conn, old)
    assert row["consolidation_failed_at"] is not None
    assert row["attempts"] is None


@pytest.mark.asyncio
async def test_tick_runs_recover_before_reconcile(monkeypatch):
    calls = []
    loop = MaintenanceLoop(None)

    async def recover():
        calls.append("recover")
        return 0

    async def reconcile():
        calls.append("reconcile")

    monkeypatch.setattr(loop, "_run_failed_consolidation_recover", recover)
    monkeypatch.setattr(loop, "_run_reconcile", reconcile)
    monkeypatch.setattr(loop, "_run_scheduled_mm_refresh", lambda: _noop())
    monkeypatch.setattr(loop, "_run_retention", lambda cfg: _noop())
    monkeypatch.setattr(loop, "_run_operation_cleanup", lambda cfg: _noop())
    monkeypatch.setattr(MaintenanceLoop, "_cross_store_recovery_enabled", staticmethod(lambda: False))
    from types import SimpleNamespace

    import evolving_profile_api.engine.maintenance as maintenance

    monkeypatch.setattr(
        maintenance,
        "get_config",
        lambda: SimpleNamespace(
            retention_sweep_interval_seconds=0,
            consolidation_reconcile_interval_seconds=300,
            mental_model_refresh_tick_seconds=0,
            operation_cleanup_interval_seconds=0,
            operation_retention_days=0,
        ),
    )

    await loop._tick()

    assert calls[:2] == ["recover", "reconcile"]


async def _noop():
    return None
