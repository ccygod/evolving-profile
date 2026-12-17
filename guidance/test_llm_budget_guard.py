"""Scripts that call the model endpoint themselves share the daily token budget with the API."""
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import llm_budget_guard as guard  # noqa: E402


class FakeResponse(io.BytesIO):
    def __init__(self, payload):
        super().__init__(json.dumps(payload).encode())


@pytest.fixture(autouse=True)
def fresh_cache():
    guard._tier_cache.update(at=0.0, tier=None)
    yield
    guard._tier_cache.update(at=0.0, tier=None)


def test_background_call_pauses_at_downgrade_and_hard_cap():
    for tier in ("downgrade", "hard_cap"):
        guard._tier_cache.update(at=0.0, tier=None)
        with pytest.raises(guard.BudgetPaused) as raised:
            guard.ensure_background_allowed(fetch=lambda tier=tier: {"effective_tier": tier})
        assert raised.value.tier == tier


def test_ok_and_warn_tiers_let_work_through():
    for tier in ("ok", "warn"):
        guard._tier_cache.update(at=0.0, tier=None)
        guard.ensure_background_allowed(fetch=lambda tier=tier: {"effective_tier": tier})


def test_unreachable_budget_api_fails_open():
    def broken():
        raise ConnectionError("api down")
    guard.ensure_background_allowed(fetch=broken)  # monitoring trouble must not stop the work


def test_disabled_guard_never_pauses():
    guard.ensure_background_allowed(fetch=lambda: {"enabled": False, "effective_tier": "hard_cap"})


def test_tier_is_cached_between_calls():
    calls = []
    def fetch():
        calls.append(1)
        return {"effective_tier": "ok"}
    guard.budget_tier(fetch=fetch)
    guard.budget_tier(fetch=fetch)
    assert len(calls) == 1


def test_guarded_call_records_usage_and_returns_the_body(tmp_path):
    log = tmp_path / "usage.jsonl"
    guard._tier_cache.update(at=guard.time.monotonic(), tier="ok")
    body = {"model": "m1", "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}, "choices": []}
    with guard.guarded_urlopen("req", timeout=5, scope="test_scope", path=log, opener=lambda r, timeout: FakeResponse(body)) as response:
        assert json.loads(response.read())["model"] == "m1"
    row = json.loads(log.read_text().splitlines()[0])
    assert row["scope"] == "test_scope" and row["total_tokens"] == 120 and row["status"] == "ok"


def test_failed_call_is_counted_as_an_error_row(tmp_path):
    log = tmp_path / "usage.jsonl"
    guard._tier_cache.update(at=guard.time.monotonic(), tier="ok")
    def refuse(request, timeout):
        raise TimeoutError("slow")
    with pytest.raises(TimeoutError):
        guard.guarded_urlopen("req", scope="s", path=log, opener=refuse, sleep=lambda seconds: None)
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert rows and all(row["status"] == "error" and row["caller"] == "s" for row in rows)


def test_paused_background_call_never_reaches_the_network(tmp_path):
    guard._tier_cache.update(at=guard.time.monotonic(), tier="hard_cap")
    def must_not_run(request, timeout):
        raise AssertionError("network used while paused")
    with pytest.raises(guard.BudgetPaused):
        guard.guarded_urlopen("req", scope="s", path=tmp_path / "u.jsonl", opener=must_not_run)


def test_interactive_call_is_counted_but_never_paused(tmp_path):
    log = tmp_path / "usage.jsonl"
    guard._tier_cache.update(at=guard.time.monotonic(), tier="hard_cap")
    body = {"usage": {"total_tokens": 7}}
    with guard.guarded_urlopen("req", scope="live", background=False, path=log, opener=lambda r, timeout: FakeResponse(body)) as response:
        response.read()
    assert json.loads(log.read_text())["total_tokens"] == 7


def test_usage_is_recorded_once_per_response(tmp_path):
    log = tmp_path / "usage.jsonl"
    guard._tier_cache.update(at=guard.time.monotonic(), tier="ok")
    with guard.guarded_urlopen("req", scope="s", path=log, opener=lambda r, timeout: FakeResponse({"usage": {"total_tokens": 5}})) as response:
        response.read()
        response.read()
    assert len(log.read_text().splitlines()) == 1


def test_recording_never_raises_even_if_the_log_cannot_be_written(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    guard.record_usage("s", "m", {"total_tokens": 1}, path=blocker / "child" / "usage.jsonl")  # parent is a file
