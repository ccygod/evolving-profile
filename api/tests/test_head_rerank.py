"""Head rerank: reorders only the top of the fused list and never fails recall."""

import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from pathlib import Path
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


@pytest.fixture(autouse=True)
def closed_breaker(monkeypatch):
    monkeypatch.setattr(head_rerank, "_consecutive_skips", {"live": 0, "synthetic": 0})
    monkeypatch.setattr(head_rerank, "_breaker_until", {"live": 0.0, "synthetic": 0.0})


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


def test_skip_reason_is_reported_to_the_caller(monkeypatch, fake_model):
    results = [_sr("a 1", 0.9), _sr("b 3", 0.8)]
    status = {}
    assert head_rerank.score_head("q", results, None, status) == [0, 1]
    assert status == {}
    with head_rerank._predict_lock:
        assert head_rerank.score_head("q", results, 0.01, status) is None
    assert status == {"reason": "busy"}
    monkeypatch.setattr(head_rerank, "_model", None)
    with head_rerank._lock:  # another thread is loading: do not queue behind it
        assert head_rerank.score_head("q", results, 0.01, status) is None
    assert status == {"reason": "loading"}
    status = {}
    assert head_rerank.score_head("q", results[:1], None, status) is None
    assert status == {}  # one result: nothing to rerank, not a skip


def test_outcome_log_lines_match_what_the_health_watch_parses(caplog):
    with caplog.at_level("INFO", logger=head_rerank.logger.name):
        head_rerank.record_outcome(None, 0.8)
        head_rerank.record_outcome("timeout", 1.5)
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("INFO", "head rerank outcome=applied seconds=0.800"),
        ("WARNING", "head rerank outcome=skipped reason=timeout seconds=1.500"),
    ]


@pytest.fixture
def idle_clock(monkeypatch, fake_model):
    scheduled = []
    monkeypatch.setattr(head_rerank, "_idle_timer", None)
    monkeypatch.setattr(head_rerank, "_last_used", 0.0)

    def schedule(delay):
        scheduled.append(delay)
        monkeypatch.setattr(head_rerank, "_idle_timer", object())

    monkeypatch.setattr(head_rerank, "_schedule_idle_check", schedule)
    now = [1000.0]
    monkeypatch.setattr(head_rerank.time, "monotonic", lambda: now[0])
    return now, scheduled


def test_model_stays_loaded_by_default(monkeypatch, idle_clock):
    monkeypatch.delenv(head_rerank.ENV_IDLE_UNLOAD_MINUTES, raising=False)
    head_rerank.score_head("q", [_sr("a 1", 0.9), _sr("b 3", 0.8)])
    assert idle_clock[1] == []


def test_model_is_unloaded_only_after_the_idle_time(monkeypatch, idle_clock):
    now, scheduled = idle_clock
    monkeypatch.setenv(head_rerank.ENV_IDLE_UNLOAD_MINUTES, "15")
    results = [_sr("a 1", 0.9), _sr("b 3", 0.8)]
    head_rerank.score_head("q", results)
    assert scheduled == [900.0]
    now[0] += 600
    head_rerank.score_head("q", results)  # used again: one timer is enough
    assert scheduled == [900.0]
    now[0] += 300
    head_rerank._idle_check()  # 5 minutes idle: look again in 10
    assert head_rerank._model is not None and scheduled[-1] == 600.0
    now[0] += 600
    with head_rerank._predict_lock:  # in use right now: never unloaded under a running inference
        head_rerank._idle_check()
    assert head_rerank._model is not None
    head_rerank._idle_check()
    assert head_rerank._model is None and head_rerank._idle_timer is None
    assert head_rerank._load_failed is False  # the next use may load it again


def test_inference_is_not_started_when_the_caller_is_about_to_give_up(monkeypatch, fake_model):
    results = [_sr("a 1", 0.9), _sr("b 3", 0.8)]
    now = [100.0]
    monkeypatch.setattr(head_rerank.time, "monotonic", lambda: now[0])

    class SlowLock:
        released = 0

        def acquire(self, timeout=None):
            assert timeout == pytest.approx(0.75)  # keeps half of the 1.5 s for the inference
            now[0] += 1.0
            return True

        def release(self):
            self.released += 1

    lock = SlowLock()
    monkeypatch.setattr(head_rerank, "_predict_lock", lock)
    status = {}
    assert head_rerank.score_head("q", results, None, status, deadline_at=101.5) is None
    assert status == {"reason": "no_time_left"} and fake_model.calls == [] and lock.released == 1


def test_enough_time_left_still_reranks(fake_model):
    results = [_sr("a 1", 0.9), _sr("b 3", 0.8)]
    assert head_rerank.score_head("q", results, None, {}, deadline_at=head_rerank.time.monotonic() + 1.5) == [0, 1]


def test_breaker_opens_after_three_skips_in_a_row_and_closes_by_itself(monkeypatch, fake_model, caplog):
    now = [100.0]
    monkeypatch.setattr(head_rerank.time, "monotonic", lambda: now[0])
    results = [_sr("a 1", 0.9), _sr("b 3", 0.8)]
    head_rerank.record_outcome("timeout", 1.5)
    head_rerank.record_outcome("busy", 1.5)
    head_rerank.record_outcome(None, 0.5)  # a success in between starts the count again
    for reason in ("timeout", "busy"):
        head_rerank.record_outcome(reason, 1.5)
    assert not head_rerank.breaker_open()
    head_rerank.record_outcome("no_time_left", 0.7)
    status = {}
    assert head_rerank.score_head("q", results, None, status) is None
    assert status == {"reason": "breaker_open"} and fake_model.calls == []
    assert "breaker open" in caplog.text
    head_rerank.record_outcome("breaker_open", 0.0)  # skips while open must not extend it
    now[0] += head_rerank.BREAKER_SECONDS + 1
    assert head_rerank.score_head("q", results) == [0, 1]


def test_half_precision_copy_is_made_once_and_never_blocks_loading(monkeypatch, tmp_path):
    model = tmp_path / "model"
    model.mkdir()
    monkeypatch.setenv(head_rerank.ENV_CACHE_DIR, str(tmp_path / "cache"))
    assert head_rerank.half_precision_copy(str(model)) == str(model)  # no weights file

    (model / "model.safetensors").write_bytes(b"x")
    (model / "config.json").write_text("{}")
    assert head_rerank.half_precision_copy(str(model)) == str(model)  # broken weights
    assert list((tmp_path / "cache").iterdir()) == []

    runs = []

    def halve(cmd, **_):
        runs.append(cmd)
        open(cmd[-1], "wb").close()

    monkeypatch.setattr(head_rerank.subprocess, "run", halve)
    copy = head_rerank.half_precision_copy(str(model))
    assert copy != str(model) and head_rerank.half_precision_copy(str(model)) == copy
    assert len(runs) == 1 and sorted(p.name for p in Path(copy).iterdir()) == ["config.json", "model.safetensors"]


def test_gpu_pool_is_emptied_only_when_buffers_pile_up(monkeypatch):
    import types

    emptied = []
    held = {"bytes": 1100 << 20}
    mps = types.SimpleNamespace(
        driver_allocated_memory=lambda: held["bytes"],
        current_allocated_memory=lambda: 1000 << 20,
        empty_cache=lambda: emptied.append(1),
    )
    backends = types.SimpleNamespace(mps=types.SimpleNamespace(is_available=lambda: True))
    monkeypatch.setitem(__import__("sys").modules, "torch", types.SimpleNamespace(mps=mps, backends=backends))
    head_rerank._trim_gpu_pool()
    assert not emptied
    held["bytes"] = 2300 << 20
    head_rerank._trim_gpu_pool()
    assert emptied == [1]


def test_model_closed_by_the_idle_check_is_loaded_again_under_the_lock(monkeypatch):
    """The idle check can close the model between a query's first look at it and its turn at the lock."""
    from types import SimpleNamespace

    class Closed:
        def predict(self, *_a, **_k):
            raise AssertionError("used after close")

    class Fresh:
        def predict(self, pairs, **_k):
            return [float(i) for i in range(len(pairs))]

    answers = iter([Closed(), Fresh()])
    monkeypatch.setattr(head_rerank, "_load", lambda: next(answers))
    monkeypatch.setattr(head_rerank, "document_text", lambda _r: "d")
    monkeypatch.setattr(head_rerank, "breaker_open", lambda: False)
    monkeypatch.setenv(head_rerank.ENV_MODE, "replace")
    results = [SimpleNamespace(candidate=SimpleNamespace(retrieval=None)) for _ in range(3)]
    assert head_rerank.score_head("q", results) == [2, 1, 0]


def test_a_recall_waits_for_the_model_only_while_it_can_still_use_it(monkeypatch, fake_model):
    results = [_sr("a 1", 0.9), _sr("b 3", 0.8)]
    monkeypatch.setattr(head_rerank, "_model", None)
    head_rerank._lock.acquire()  # another thread is loading

    def loaded():
        head_rerank._model = fake_model
        head_rerank._lock.release()

    timer = threading.Timer(0.1, loaded)
    timer.start()
    status = {}
    scores = head_rerank.score_head("q", results, None, status, deadline_at=time.monotonic() + 5)
    timer.join()
    assert scores == [0, 1] and status == {}


def test_load_ahead_returns_at_once_and_loads_only_an_unloaded_model(monkeypatch, fake_model):
    loads = []
    monkeypatch.setattr(head_rerank, "_prepare", lambda: loads.append(1))
    monkeypatch.setattr(head_rerank, "enabled", lambda: True)
    monkeypatch.setattr(head_rerank, "_load_failed", False)
    head_rerank.load_ahead()
    assert loads == []
    monkeypatch.setattr(head_rerank, "_model", None)
    head_rerank.load_ahead()
    for thread in threading.enumerate():
        if thread.name == "head-rerank-load":
            thread.join()
    assert loads == [1]


def test_score_texts_scores_in_tens_and_gives_up_as_a_whole(monkeypatch, fake_model):
    monkeypatch.setenv(head_rerank.ENV_SWITCH, "true")
    texts = [f"text {n}" for n in range(23)]
    scores = head_rerank.score_texts("q", texts, 5.0)
    assert len(scores) == 23 and [len(c) for c in fake_model.calls] == [10, 10, 3]
    with head_rerank._predict_lock:  # another query holds the model
        assert head_rerank.score_texts("q", texts, 0.01) is None
    monkeypatch.setenv(head_rerank.ENV_SWITCH, "false")
    assert head_rerank.score_texts("q", texts, 5.0) is None


def test_an_evaluation_neither_opens_nor_meets_the_breaker_of_people(monkeypatch):
    from evolving_profile_api.engine import request_origin

    monkeypatch.setenv(head_rerank.ENV_TIMEOUT_MS, "1500")
    token = request_origin._synthetic_ctx.set("eval")
    try:
        for _ in range(head_rerank.BREAKER_SKIPS):
            head_rerank.record_outcome("busy", 0.1)
        assert head_rerank.breaker_open()
        assert head_rerank.timeout_seconds() == 1.5 * head_rerank.EVAL_TIMEOUT_FACTOR
    finally:
        request_origin._synthetic_ctx.reset(token)
    assert not head_rerank.breaker_open() and head_rerank.timeout_seconds() == 1.5
    for _ in range(head_rerank.BREAKER_SKIPS):
        head_rerank.record_outcome("timeout", 0.1)
    assert head_rerank.breaker_open()
