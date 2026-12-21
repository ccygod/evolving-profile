"""Head rerank: reorders only the top of the fused list and never fails recall."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from evolving_profile_api.engine.search import head_rerank


def _sr(text, weight, when=None):
    retrieval = SimpleNamespace(text=text, occurred_start=when, mentioned_at=None)
    return SimpleNamespace(candidate=SimpleNamespace(retrieval=retrieval), weight=weight, cross_encoder_score=0.0)


class _FakeModel:
    """Scores a pair by the number in the document text, so the expected order is obvious."""

    def __init__(self):
        self.calls = []

    def predict(self, pairs, **_):
        self.calls.append(pairs)
        return [float(doc.split()[-1]) for _, doc in pairs]


@pytest.fixture
def fake_model(monkeypatch):
    model = _FakeModel()
    monkeypatch.setattr(head_rerank, "_model", model)
    monkeypatch.setattr(head_rerank, "_load_failed", False)
    return model


def test_switch_is_off_by_default(monkeypatch):
    monkeypatch.delenv(head_rerank.ENV_SWITCH, raising=False)
    assert head_rerank.enabled() is False
    monkeypatch.setenv(head_rerank.ENV_SWITCH, "true")
    assert head_rerank.enabled() is True


def test_replace_mode_sorts_head_by_score_and_leaves_tail(monkeypatch, fake_model):
    monkeypatch.setenv(head_rerank.ENV_TOP_N, "3")
    monkeypatch.setenv(head_rerank.ENV_MODE, "replace")
    results = [_sr("a 1", 0.9), _sr("b 3", 0.8), _sr("c 2", 0.7), _sr("d 9", 0.1)]
    report = head_rerank.rerank_head("q", results)
    assert [r.candidate.retrieval.text for r in results] == ["b 3", "c 2", "a 1", "d 9"]
    # Weights are re-dealt in the new order, so later weight sorts keep it; the tail is untouched.
    assert [r.weight for r in results] == [0.9, 0.8, 0.7, 0.1]
    assert report == {"head": 3, "moved": 3, "mode": "replace"}
    assert len(fake_model.calls[0]) == 3


def test_fuse_mode_needs_agreement_to_move_far():
    # Full agreement keeps the incoming order.
    assert head_rerank.reorder(list(range(5)), [4.0, 3.0, 2.0, 1.0, 0.0], "fuse") == [0, 1, 2, 3, 4]
    order = head_rerank.reorder(list(range(5)), [0.0, 9.0, 1.0, 2.0, 3.0], "fuse")
    assert sorted(order) == [0, 1, 2, 3, 4]
    assert order[0] == 1  # second in fusion and first for the reranker wins


def test_document_text_carries_the_date():
    when = datetime(2026, 3, 4, tzinfo=timezone.utc)
    retrieval = SimpleNamespace(text="x" * 2000, occurred_start=when, mentioned_at=None)
    text = head_rerank.document_text(retrieval)
    assert text.startswith("[2026-03-04] ")
    assert len(text) == len("[2026-03-04] ") + head_rerank.DOC_CHAR_LIMIT


def test_load_failure_is_remembered_and_order_kept(monkeypatch):
    monkeypatch.setattr(head_rerank, "_model", None)
    monkeypatch.setattr(head_rerank, "_load_failed", False)
    monkeypatch.setenv(head_rerank.ENV_MODEL_PATH, "/nonexistent/reranker-model")
    results = [_sr("a 1", 0.9), _sr("b 3", 0.8)]
    assert head_rerank.rerank_head("q", results) is None
    assert head_rerank._load_failed is True
    assert [r.candidate.retrieval.text for r in results] == ["a 1", "b 3"]
    monkeypatch.setattr(head_rerank, "_load_failed", False)


def test_score_head_never_mutates_so_a_late_answer_can_be_dropped(monkeypatch, fake_model):
    monkeypatch.setenv(head_rerank.ENV_TOP_N, "3")
    monkeypatch.setenv(head_rerank.ENV_MODE, "replace")
    results = [_sr("a 1", 0.9), _sr("b 3", 0.8), _sr("c 2", 0.7)]
    before = [(r.candidate.retrieval.text, r.weight) for r in results]
    order = head_rerank.score_head("q", results)
    assert order == [1, 2, 0]
    assert [(r.candidate.retrieval.text, r.weight) for r in results] == before


def test_busy_model_is_skipped_instead_of_queued(monkeypatch, fake_model):
    results = [_sr("a 1", 0.9), _sr("b 3", 0.8)]
    assert head_rerank._predict_lock.acquire()
    try:
        assert head_rerank.score_head("q", results, lock_wait=0.05) is None
    finally:
        head_rerank._predict_lock.release()
    assert fake_model.calls == []


def test_timeout_comes_from_env(monkeypatch):
    monkeypatch.delenv(head_rerank.ENV_TIMEOUT_MS, raising=False)
    assert head_rerank.timeout_seconds() == 1.5
    monkeypatch.setenv(head_rerank.ENV_TIMEOUT_MS, "800")
    assert head_rerank.timeout_seconds() == 0.8


def test_half_precision_only_on_gpu_and_switchable(monkeypatch):
    monkeypatch.delenv(head_rerank.ENV_FP16, raising=False)
    assert head_rerank.half_precision("mps") is True
    assert head_rerank.half_precision("cpu") is False
    monkeypatch.setenv(head_rerank.ENV_FP16, "false")
    assert head_rerank.half_precision("mps") is False
