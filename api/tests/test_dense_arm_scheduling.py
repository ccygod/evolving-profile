"""Dense arms must not hold a pooled connection while encoding, and queries go before the sync."""

import asyncio
import contextvars
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from evolving_profile_api.engine import db_utils
from evolving_profile_api.engine.memories.postgres import PostgresMemories
from evolving_profile_api.engine.search import dense_v2


@pytest.fixture(autouse=True)
def _empty_query_cache():
    dense_v2._query_cache.clear()
    yield
    dense_v2._query_cache.clear()


def test_query_goes_before_the_documents_still_queued(monkeypatch):
    order: list[str] = []
    first_document_running = threading.Event()

    class SlowModel:
        def embed(self, text, normalize=True):
            order.append(text)
            first_document_running.set()
            time.sleep(0.02)
            return [1.0]

    monkeypatch.setitem(dense_v2._models, dense_v2.GEMMA.arm, SlowModel())
    sync = threading.Thread(target=dense_v2.encode_documents, args=([f"d{i}" for i in range(30)],))
    sync.start()
    assert first_document_running.wait(5)
    dense_v2.encode_query("q")
    done_before_query = len([t for t in order if t.startswith(dense_v2.DOC_PREFIX)])
    sync.join(10)
    assert not sync.is_alive()
    assert done_before_query <= 2  # the one running plus at most one that slipped in before the query queued
    assert len(order) == 31  # the sync still finishes every document


def test_gate_is_released_when_the_model_raises(monkeypatch):
    class Broken:
        def embed(self, text, normalize=True):
            raise RuntimeError("boom")

    monkeypatch.setitem(dense_v2._models, dense_v2.GEMMA.arm, Broken())
    for _ in range(2):  # a gate left busy would hang the second round
        with pytest.raises(RuntimeError):  # and a failure is never cached
            dense_v2.encode_query("q")


async def test_no_connection_is_held_while_encoding(monkeypatch):
    # Per task (to_thread copies the context): the dense+BM25 query holds its own connection meanwhile.
    held: contextvars.ContextVar[int] = contextvars.ContextVar("held", default=0)
    held_while_encoding: list[int] = []
    received: list[list[float]] = []

    @asynccontextmanager
    async def fake_acquire(pool, *args, **kwargs):
        held.set(held.get() + 1)
        try:
            yield object()
        finally:
            held.set(held.get() - 1)

    def fake_encode(text, spec):
        held_while_encoding.append(held.get())
        return [0.5]

    async def fake_retrieve(spec, conn, query_text, bank_id, fact_types, limit, **kwargs):
        received.append(kwargs["query_vector"])
        return {ft: [] for ft in fact_types}

    async def fake_search(self, **kwargs):
        return {
            ft: SimpleNamespace(semantic=[], bm25=[], graph_seeds=[])
            for ft in kwargs["fact_types"]
        }

    monkeypatch.setenv(dense_v2.GEMMA.env_switch, "1")
    monkeypatch.setenv(dense_v2.QWEN3.env_switch, "1")
    monkeypatch.setattr(db_utils, "acquire_with_retry", fake_acquire)
    monkeypatch.setattr(dense_v2, "encode_query", fake_encode)
    monkeypatch.setattr(dense_v2, "retrieve_dense_sql", fake_retrieve)
    monkeypatch.setattr(PostgresMemories, "search", fake_search)
    store = PostgresMemories.__new__(PostgresMemories)

    async def recall(query_text):
        return await store.recall_unified(conn=object(), bank_id="b", fact_types=["world"], query_embedding="[0]",
                                          query_text=query_text, limit=5, enable_graph=False)

    await recall("我的问题")
    assert held_while_encoding == [0, 0]
    assert received == [[0.5], [0.5]]
    await recall("   ")  # nothing to encode: neither the model nor the pool is touched
    assert len(held_while_encoding) == 2 and len(received) == 2


def _stub_store(monkeypatch, *, encode, search):
    @asynccontextmanager
    async def fake_acquire(pool, *args, **kwargs):
        yield object()

    async def fake_retrieve(spec, conn, query_text, bank_id, fact_types, limit, **kwargs):
        return {ft: [] for ft in fact_types}

    monkeypatch.setenv(dense_v2.GEMMA.env_switch, "1")
    monkeypatch.setenv(dense_v2.QWEN3.env_switch, "1")
    monkeypatch.setattr(db_utils, "acquire_with_retry", fake_acquire)
    monkeypatch.setattr(dense_v2, "encode_query", encode)
    monkeypatch.setattr(dense_v2, "retrieve_dense_sql", fake_retrieve)
    monkeypatch.setattr(PostgresMemories, "search", search)
    return PostgresMemories.__new__(PostgresMemories)


async def test_dense_arms_overlap_the_first_query(monkeypatch):
    """They need nothing from it, so its time and theirs must not add up."""
    encoded = threading.Event()

    async def search(self, **kwargs):
        assert await asyncio.to_thread(encoded.wait, 5)  # would time out if the arms started after this query
        return {ft: SimpleNamespace(semantic=[], bm25=[], graph_seeds=[]) for ft in kwargs["fact_types"]}

    def encode(text, spec):
        encoded.set()
        return [0.5]

    store = _stub_store(monkeypatch, encode=encode, search=search)
    out = await store.recall_unified(conn=object(), bank_id="b", fact_types=["world"], query_embedding="[0]",
                                     query_text="我的问题", limit=5, enable_graph=False)
    assert set(out) == {"world"}


async def test_failed_first_query_leaves_no_arm_running(monkeypatch):
    release = threading.Event()

    async def search(self, **kwargs):
        await asyncio.sleep(0.01)
        raise RuntimeError("db down")

    def encode(text, spec):
        release.wait(5)
        return [0.5]

    store = _stub_store(monkeypatch, encode=encode, search=search)
    before = asyncio.all_tasks()
    try:
        await store.recall_unified(conn=object(), bank_id="b", fact_types=["world"], query_embedding="[0]",
                                   query_text="我的问题", limit=5, enable_graph=False)
        raise AssertionError("the failure must reach the caller")
    except RuntimeError as exc:
        assert "db down" in str(exc)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    release.set()
    assert asyncio.all_tasks() <= before


def test_same_question_is_encoded_once_per_model_and_the_cache_is_bounded(monkeypatch):
    calls: list[str] = []

    class Model:
        def embed(self, text, normalize=True):
            calls.append(text)
            return [float(len(calls))]

    for spec in dense_v2.ARMS:
        monkeypatch.setitem(dense_v2._models, spec.arm, Model())
    first = dense_v2.encode_query("同一个问题")
    assert dense_v2.encode_query("同一个问题") == first and len(calls) == 1
    assert dense_v2.encode_query("同一个问题", dense_v2.QWEN3) != first and len(calls) == 2
    monkeypatch.setenv(dense_v2.ENV_MODEL_PATH, "/models/other.gguf")  # another model: not the same vector
    dense_v2.encode_query("同一个问题")
    assert len(calls) == 3
    for i in range(dense_v2.QUERY_CACHE_SIZE + 5):
        dense_v2.encode_query(f"q{i}")
    assert len(dense_v2._query_cache) == dense_v2.QUERY_CACHE_SIZE
