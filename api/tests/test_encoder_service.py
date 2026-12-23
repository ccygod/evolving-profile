"""Shared encoder: the API holds the models, other EP processes ask it."""

import threading
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from evolving_profile_api.engine import encoder_service as es
from evolving_profile_api.engine.search import dense_v2


class _E5:
    def encode_query(self, texts):
        if "bad" in texts:
            raise ValueError("cannot encode")
        return [[1.0, float(len(t))] for t in texts]

    def encode_documents(self, texts):
        return [[2.0, float(len(t))] for t in texts]


@pytest.fixture
def served(monkeypatch):
    app = FastAPI()
    holder = {"e5": _E5()}
    es.register(app, lambda: holder["e5"])
    client = TestClient(app)
    monkeypatch.setenv(es.ENV_URL, "http://testserver")
    monkeypatch.setattr(es, "_client", client)
    monkeypatch.setattr(es.time, "sleep", lambda _s: None)
    return holder


def test_vectors_come_back_unchanged_and_in_order(served):
    assert es.encode_remote("e5", "query", ["a", "bbb"]) == [[1.0, 1.0], [1.0, 3.0]]
    assert es.encode_remote("e5", "document", ["cc"]) == [[2.0, 2.0]]


def test_text_the_model_cannot_encode_is_an_ordinary_error_not_an_outage(served):
    with pytest.raises(RuntimeError) as caught:
        es.encode_remote("e5", "query", ["bad"])
    assert not es.is_unavailable(caught.value)


def test_a_service_that_is_not_ready_or_not_there_is_an_outage(served, monkeypatch):
    monkeypatch.setenv(es.ENV_WAIT, "0.01")
    served["e5"] = None
    with pytest.raises(es.EncoderUnavailable):
        es.encode_remote("e5", "query", ["a"])

    class Down:
        def post(self, *_a, **_k):
            raise httpx.ConnectError("refused")

    monkeypatch.setattr(es, "_client", Down())
    with pytest.raises(es.EncoderUnavailable):
        es.encode_remote("e5", "query", ["a"])


def test_outage_is_recognised_through_wrapping_exceptions():
    try:
        try:
            raise es.EncoderUnavailable("down")
        except es.EncoderUnavailable as exc:
            raise ValueError("recall failed") from exc
    except ValueError as exc:
        assert es.is_unavailable(exc)
    assert not es.is_unavailable(ValueError("other"))


def test_dense_arms_ask_the_service_with_unframed_text(monkeypatch):
    calls = []
    monkeypatch.setenv(es.ENV_URL, "http://127.0.0.1:1")
    monkeypatch.setattr(es, "encode_remote", lambda *a: calls.append(a) or [[0.5]])
    monkeypatch.setattr(dense_v2, "_query_cache", type(dense_v2._query_cache)())
    assert dense_v2.encode_query("hello", dense_v2.GEMMA) == [0.5]
    assert dense_v2.encode_documents(["doc"], dense_v2.QWEN3) == [[0.5]]
    assert calls == [("semantic_v2", "query", ["hello"]), ("semantic_v3", "document", ["doc"])]


def test_gate_serves_recall_then_other_processes_then_sync():
    gate, order = dense_v2._ModelGate(), []

    def work(priority):
        with gate.hold(priority):
            order.append(priority)

    threads = [threading.Thread(target=work, args=(p,)) for p in (2, 1, 0)]
    with gate.hold(dense_v2.PRIORITY_QUERY):
        for t in threads:
            t.start()
        deadline = time.monotonic() + 5
        while sum(gate._waiting) < 3 and time.monotonic() < deadline:
            time.sleep(0.005)
    for t in threads:
        t.join(5)
    assert order == [0, 1, 2]


def test_idle_model_is_closed_and_loaded_again(monkeypatch):
    closed, loads = [], []

    class Model:
        def embed(self, _text, normalize=True):
            return [1.0]

        def close(self):
            closed.append(1)

    monkeypatch.setenv(dense_v2.ENV_IDLE_UNLOAD, "1")
    monkeypatch.setattr(dense_v2, "_models", {})
    monkeypatch.setattr(dense_v2, "_idle_timers", {})
    monkeypatch.setattr(dense_v2, "_last_used", {})
    monkeypatch.setattr(dense_v2, "_schedule_idle_check", lambda arm, delay: dense_v2._idle_timers.update({arm: delay}))
    monkeypatch.setattr(dense_v2, "_load", lambda _spec: loads.append(1) or Model())
    arm = dense_v2.GEMMA.arm
    dense_v2._embed(["a"])
    dense_v2._idle_check(arm)  # just used: stays
    assert arm in dense_v2._models and not closed
    dense_v2._last_used[arm] -= 120
    dense_v2._idle_check(arm)
    assert arm not in dense_v2._models and closed == [1]
    dense_v2._embed(["b"])
    assert len(loads) == 2


def test_relevance_route_returns_scores_or_none(served, monkeypatch):
    from evolving_profile_api.engine.search import head_rerank

    monkeypatch.setattr(head_rerank, "score_texts", lambda query, texts, timeout: [0.5] * len(texts) if query == "q" else None)
    post = lambda **body: es._client.post(es.RELEVANCE_ROUTE, json=body)  # noqa: E731
    assert post(query="q", texts=["a", "b"]).json() == {"scores": [0.5, 0.5]}
    assert post(query="busy", texts=["a"]).json() == {"scores": None}
    assert post(query="q", texts=[]).status_code == 422
