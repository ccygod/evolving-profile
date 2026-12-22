"""Text that yields no memory is still source text: its chunks are stored, so literal search finds it.

An all-0-fact consumer batch used to register the document and return before the chunk write, while a
batch with at least one fact kept its 0-fact chunks. The person's wording then existed only inside
``documents.original_text``, which neither ``find_sources`` nor chunk paging reads.
"""

import uuid
from types import SimpleNamespace

import pytest

from evolving_profile_api.engine.embeddings import Embeddings
from evolving_profile_api.engine.response_models import TokenUsage
from evolving_profile_api.engine.retain import fact_extraction
from evolving_profile_api.engine.retain.fact_extraction import Fact


class _FlatEmbeddings(Embeddings):
    """No model: these tests never rank anything."""

    provider_name = "flat"
    dimension = 384

    async def initialize(self) -> None:
        pass

    def encode(self, texts):
        return [[1.0] + [0.0] * 383 for _ in texts]


@pytest.fixture(scope="session")
def embeddings():
    return _FlatEmbeddings()


@pytest.fixture(scope="session")
def cross_encoder():
    async def initialize():
        pass

    return SimpleNamespace(provider_name="none", blocking_init=False, initialize=initialize)


@pytest.fixture
def extraction(monkeypatch):
    """Facts only for text that contains FACT; an error for text that contains BOOM."""
    seen = []

    async def extract(text, **_kwargs):
        seen.append(text)
        if "BOOM" in text:
            raise RuntimeError("provider down")
        facts = [Fact(fact=text[:40], fact_type="world")] if "FACT" in text else []
        return facts, [(text, len(facts))], TokenUsage()

    monkeypatch.setattr(fact_extraction, "extract_facts_from_text", extract)
    return seen


@pytest.fixture
def one_chunk_per_batch(memory):
    config = memory._config_resolver._global_config
    original = config.retain_chunk_batch_size
    config.retain_chunk_batch_size = 1
    yield
    config.retain_chunk_batch_size = original


async def _retain(memory, request_context, bank_id, *texts):
    return await memory.retain_batch_async(
        bank_id=bank_id,
        contents=[{"content": text, "document_id": "doc"} for text in texts],
        request_context=request_context,
    )


async def _stored(memory, bank_id):
    async with memory._pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT chunk_index, chunk_text FROM chunks WHERE bank_id = $1 ORDER BY chunk_index", bank_id
        )
    return [(row["chunk_index"], row["chunk_text"]) for row in rows]


@pytest.mark.asyncio
async def test_a_document_without_facts_is_found_by_its_wording(memory, request_context, extraction):
    bank_id = f"zero-{uuid.uuid4().hex[:8]}"
    try:
        await _retain(memory, request_context, bank_id, "先把蓝色样板间留到下周再说")
        assert await _stored(memory, bank_id) == [(0, "先把蓝色样板间留到下周再说")]
        found = await memory.search_source_chunks(bank_id, terms=["蓝色样板间"], request_context=request_context)
        assert len(found["items"]) == 1
        # The same text again is already committed: nothing is added and nothing is lost.
        await _retain(memory, request_context, bank_id, "先把蓝色样板间留到下周再说")
        assert len(await _stored(memory, bank_id)) == 1
        # New text for the document replaces the old wording, also when it has no facts either.
        await _retain(memory, request_context, bank_id, "绿色样板间")
        assert await _stored(memory, bank_id) == [(0, "绿色样板间")]
    finally:
        await memory.delete_bank(bank_id, request_context=request_context)


@pytest.mark.asyncio
@pytest.mark.parametrize("texts", [("甲 FACT", "乙", "丙"), ("甲", "乙 FACT", "丙"), ("甲", "乙", "丙")])
async def test_no_batch_leaves_a_gap(memory, request_context, extraction, one_chunk_per_batch, texts):
    bank_id = f"zero-{uuid.uuid4().hex[:8]}"
    try:
        await _retain(memory, request_context, bank_id, *texts)
        assert sorted(text for _i, text in await _stored(memory, bank_id)) == sorted(texts)
        assert [i for i, _t in await _stored(memory, bank_id)] == [0, 1, 2]
    finally:
        await memory.delete_bank(bank_id, request_context=request_context)


@pytest.mark.asyncio
async def test_a_failed_extraction_is_not_recorded_as_done(memory, request_context, extraction):
    """A stored chunk is skipped on retry, so a chunk whose extraction failed must not be stored."""
    bank_id = f"zero-{uuid.uuid4().hex[:8]}"
    try:
        with pytest.raises(Exception, match="provider down"):
            await _retain(memory, request_context, bank_id, "没有事实的一段", "BOOM")
        assert "BOOM" not in [text for _i, text in await _stored(memory, bank_id)]
    finally:
        await memory.delete_bank(bank_id, request_context=request_context)
