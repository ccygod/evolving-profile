"""Write-side embedding-model guard: a stamped bank whose stamp differs gets memories without vectors."""

import uuid

import pytest

from evolving_profile_api.engine.search import embedding_guard as eg
from evolving_profile_api.engine.task_backend import fq_table


async def _units(memory, bank):
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT embedding IS NOT NULL AS has_vec, metadata FROM {fq_table('memory_units')} WHERE bank_id = $1", bank
        )
    return rows


async def _retain(memory, request_context, bank, text):
    await memory.retain_batch_async(
        bank_id=bank, contents=[{"content": text, "context": "test"}], request_context=request_context
    )


async def _cleanup(memory, bank):
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"DELETE FROM {fq_table('memory_units')} WHERE bank_id = $1", bank)


@pytest.mark.asyncio
async def test_retain_writes_without_vectors_only_when_guard_on_and_stamp_differs(memory, request_context, monkeypatch):
    bank = f"test_retain_guard_{uuid.uuid4().hex[:6]}"
    await memory._ensure_bank_exists(bank, request_context)
    pool = await memory._get_pool()

    # switch off, stamp differs: unchanged behaviour
    monkeypatch.delenv(eg.ENV_RETAIN_GUARD, raising=False)
    async with pool.acquire() as conn:
        await eg.write_stamp(conn, fq_table("banks"), bank, "onnx:other/model:d384:deadbeef", 384)
    eg.reset_cache()
    await _retain(memory, request_context, bank, "The orchid dashboard refresh happens on Mondays.")
    rows = await _units(memory, bank)
    assert rows and all(r["has_vec"] for r in rows)
    await _cleanup(memory, bank)

    # switch on, stamp differs: rows are kept, vectors are not
    monkeypatch.setenv(eg.ENV_RETAIN_GUARD, "1")
    eg.reset_cache()
    await _retain(memory, request_context, bank, "The zephyr gadget ships in the third quarter.")
    rows = await _units(memory, bank)
    assert rows and not any(r["has_vec"] for r in rows)
    assert all("model_mismatch" in str(r["metadata"]) for r in rows)
    assert eg.write_vectors_disabled() is False  # does not leak out of the retain
    await _cleanup(memory, bank)

    # switch on, stamp matches: vectors written
    async with pool.acquire() as conn:
        await eg.write_stamp(conn, fq_table("banks"), bank, eg.embedding_model_id(memory.embeddings), 384)
    eg.reset_cache()
    await _retain(memory, request_context, bank, "The quartz report is due every Friday afternoon.")
    rows = await _units(memory, bank)
    assert rows and all(r["has_vec"] for r in rows)
    await _cleanup(memory, bank)

    # switch on, unstamped bank: unchanged
    async with pool.acquire() as conn:
        await conn.execute(f"UPDATE {fq_table('banks')} SET config = config - 'ep_embedding_model' WHERE bank_id = $1", bank)
    eg.reset_cache()
    await _retain(memory, request_context, bank, "The basalt meeting moves to the east wing.")
    rows = await _units(memory, bank)
    assert rows and all(r["has_vec"] for r in rows)
    await _cleanup(memory, bank)
