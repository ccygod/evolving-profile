"""A1: a superseded value is not re-imported by an overlapping batch.

Review / acceptance fixes, 2026-12-17. Fictional data; test pg0 instance.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from evolving_profile_api.engine.memories import exact_dedup
from evolving_profile_api.engine.task_backend import fq_table

from .test_supersession_db import T0, _clean, _insert, flag  # noqa: F401
from .review_fix_helpers import sup, sup_write


# --------------------------------------------------------------------------- A1


@pytest.mark.asyncio
async def test_a1_superseded_value_is_not_reimported_by_an_overlapping_batch(memory, flag, monkeypatch):
    from evolving_profile_api.engine.retain.orchestrator import _drop_exact_reimports

    bank = "test_review_a1"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        a = await _insert(conn, bank, "示例项目预算为45万元", when=T0, metadata={"session_ids": "s1"})
        b = await _insert(conn, bank, "示例项目预算改为50万元", when=T0 + timedelta(hours=1), metadata={"session_ids": "s1"})
        assert (await sup_write(conn, bank, a, b, "A1")).applied

    def batch():
        processed = [
            SimpleNamespace(fact_text=t, fact_type="world", metadata={"session_ids": "s1"}, document_id=None, causal_relations=[])
            for t in ("示例项目预算为45万元", "示例项目预算改为50万元", "示例项目另一条新事实")
        ]
        return [SimpleNamespace(causal_relations=[]) for _ in processed], processed

    flag(True)
    monkeypatch.delenv(exact_dedup.ENV_INCLUDE_SUPERSEDED, raising=False)
    ex, pr = batch()
    _, kept = await _drop_exact_reimports(pool, bank, ex, pr, [])
    assert [p.fact_text for p in kept] == ["示例项目另一条新事实"]  # neither A nor B comes back
    async with pool.acquire() as conn:
        live_a = await conn.fetchval(
            f"SELECT count(*) FROM {fq_table('memory_units')} WHERE bank_id = $1 AND text = $2 AND superseded_by_id IS NULL",
            bank,
            "示例项目预算为45万元",
        )
        assert live_a == 0 and await sup(conn, b) is None  # B stays current

    # another session saying 45 again is an independent statement: kept
    ex, pr = batch()
    pr[0].metadata = {"session_ids": "s7"}
    _, kept = await _drop_exact_reimports(pool, bank, ex, pr, [])
    assert "示例项目预算为45万元" in [p.fact_text for p in kept]

    # switch off: the old live-only lookup (A would be re-inserted)
    monkeypatch.setenv(exact_dedup.ENV_INCLUDE_SUPERSEDED, "0")
    ex, pr = batch()
    _, kept = await _drop_exact_reimports(pool, bank, ex, pr, [])
    assert "示例项目预算为45万元" in [p.fact_text for p in kept]
    async with pool.acquire() as conn:
        await _clean(conn, bank)
