"""Dense arms must not hold a pooled connection while encoding, and queries go before the sync."""

import asyncio
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

from evolving_profile_api.engine import db_utils
from evolving_profile_api.engine.memories.postgres import PostgresMemories
from evolving_profile_api.engine.search import dense_v2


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
        try:
            dense_v2.encode_query("q")
        except RuntimeError:
            pass


async def test_no_connection_is_held_while_encoding(monkeypatch):
    held = 0
    held_while_encoding: list[int] = []
    received: list[list[float]] = []

    @asynccontextmanager
    async def fake_acquire(pool, *args, **kwargs):
        nonlocal held
        held += 1
        try:
            yield object()
        finally:
            held -= 1

    def fake_encode(text, spec):
        held_while_encoding.append(held)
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
