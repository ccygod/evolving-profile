"""Every model call outside the API process goes through ``llm_budget_guard.call_model``.

* Guard test: no source file other than the entry (and the listed exceptions) may spell out a model endpoint.
* Fault injection: budget past the hard cap, 429 storms, Retry-After, foreground priority. Nothing sleeps for real
  and no model is ever contacted; openers, sleep and clock are fakes.
"""
import email.message
import io
import json
import os
import urllib.error
from pathlib import Path

import pytest

import llm_budget_guard as guard

REPO = Path(__file__).resolve().parents[1]
ENDPOINT_MARKERS = ("chat/completions", "/v1/messages", "generateContent", "v1/responses")
CODE_SUFFIXES = {".py", ".ts", ".tsx", ".js", ".mjs", ".cjs"}
SKIP_DIRS = {".git", "node_modules", "backups", "__pycache__", ".next", "dist", "build", ".venv", "venv", "site-packages"}

# Files that may mention a model endpoint, each with the reason it is not a call that needs the entry.
ALLOWED = {
    "guidance/llm_budget_guard.py": "the single entry itself",
    "guidance/test_llm_single_entry.py": "this test names the markers it searches for",
    "api/evolving_profile_api/engine/llm_interface.py": "API process model layer (docstring of the batch interface); metered by the API itself",
    "api/evolving_profile_api/engine/llm_wrapper.py": "API process model layer (comment only); metered by the API itself",
    "api/evolving_profile_api/engine/retain/fact_extraction.py": "builds a provider batch request line inside the API process; metered by the API itself",
    "v6/model_router.py": "the local model router / failover proxy is itself the provider layer that forwards calls; it has its own breaker and telemetry",
    "benchmarks/run_longmemeval.py": "offline benchmark run by hand against an arbitrary endpoint, never part of the running system",
    "benchmarks/run_personamem.py": "offline benchmark run by hand against an arbitrary endpoint, never part of the running system",
    "console/src/app/api/evolving-profile/provider-test/route.ts": "TypeScript console button that tests a provider connection on demand; cannot use the Python entry",
}


def _is_test_file(rel: Path) -> bool:
    return rel.name.startswith("test_") or rel.name == "conftest.py" or "tests" in rel.parts


def _scan():
    hits = {}
    for root, dirs, files in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            path = Path(root) / name
            rel = path.relative_to(REPO)
            if path.suffix not in CODE_SUFFIXES or _is_test_file(rel):
                continue
            if rel.parts[:4] == ("api", "evolving_profile_api", "engine", "providers"):
                continue  # provider implementations are the calls
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            found = [m for m in ENDPOINT_MARKERS if m in text]
            if found:
                hits[rel.as_posix()] = found
    return hits


def test_no_source_file_calls_a_model_endpoint_outside_the_entry():
    stray = {rel: found for rel, found in _scan().items() if rel not in ALLOWED}
    assert not stray, (
        "These files spell out a model endpoint. Send the request through llm_budget_guard.call_model "
        "(use chat_completions_url for the address), or add the file to ALLOWED with the reason: " + json.dumps(stray))


def test_every_allowed_exception_still_exists_and_has_a_reason():
    if not (REPO / "v6").is_dir():
        pytest.skip("allow-list paths only exist in a source checkout, not in an installed runtime")
    for rel, reason in ALLOWED.items():
        assert reason.strip(), rel
        assert (REPO / rel).is_file(), f"{rel} is allow-listed but missing; remove it from ALLOWED"


# ---------------------------------------------------------------- fakes
class FakeResponse(io.BytesIO):
    def __init__(self, payload=None):
        super().__init__(json.dumps(payload or {"usage": {"total_tokens": 7}, "model": "m"}).encode())


def http_error(code, retry_after=None):
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return urllib.error.HTTPError("http://model.invalid", code, "x", headers, io.BytesIO(b""))


class Script:
    """An opener that plays a list of outcomes (exceptions are raised, anything else returned)."""

    def __init__(self, *outcomes):
        self.outcomes, self.calls = list(outcomes), 0

    def __call__(self, request, timeout=None):
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else FakeResponse()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class Sleeper:
    def __init__(self, on_sleep=None):
        self.waits, self.on_sleep = [], on_sleep

    def __call__(self, seconds):
        self.waits.append(seconds)
        if self.on_sleep:
            self.on_sleep(len(self.waits))


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_LLM_PRIORITY_DIR", str(tmp_path / "priority"))
    guard._tier_cache.update(at=guard.time.monotonic(), tier="ok")
    yield
    guard._tier_cache.update(at=0.0, tier=None)


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


# ---------------------------------------------------------------- budget fault injection
def over_the_hard_cap(monkeypatch):
    """Today's usage is above the hard cap: the API's budget endpoint reports effective_tier hard_cap."""
    body = {"enabled": True, "today_tokens": 26_000_000, "hard_cap_tokens": 25_000_000, "effective_tier": "hard_cap"}
    real = guard.budget_tier

    def tier(**kw):
        guard._tier_cache.update(at=0.0, tier=None)
        return real(force=True, fetch=lambda: body)
    monkeypatch.setattr(guard, "budget_tier", tier)


def test_over_hard_cap_no_background_call_is_let_through(tmp_path, monkeypatch):
    over_the_hard_cap(monkeypatch)
    opener = Script()
    refused = 0
    for number in range(20):
        with pytest.raises(guard.BudgetPaused) as raised:
            guard.call_model("req", 5, caller=f"job{number}", priority="background", opener=opener,
                             path=tmp_path / "u.jsonl", sleep=Sleeper())
        assert raised.value.tier == "hard_cap" and f"job{number}" in str(raised.value)
        refused += 1
    assert refused == 20 and opener.calls == 0
    assert not (tmp_path / "u.jsonl").exists()  # a refused call is not a model call


def test_over_hard_cap_foreground_still_works_and_is_recorded_with_its_caller(tmp_path, monkeypatch):
    over_the_hard_cap(monkeypatch)
    opener = Script()
    log = tmp_path / "u.jsonl"
    with guard.call_model("req", 5, caller="recall.full_prompt_resolver", priority="foreground", opener=opener, path=log) as response:
        response.read()
    assert opener.calls == 1
    (row,) = rows(log)
    assert row["caller"] == "recall.full_prompt_resolver" and row["priority"] == "foreground" and row["total_tokens"] == 7


def test_budget_is_checked_before_the_call_and_usage_is_recorded_after(tmp_path):
    order = []
    log = tmp_path / "u.jsonl"

    def opener(request, timeout=None):
        order.append("send")
        return FakeResponse()
    original = guard.ensure_background_allowed
    guard.ensure_background_allowed = lambda **kw: order.append("budget")
    try:
        with guard.call_model("req", 5, caller="x", priority="background", opener=opener, path=log) as response:
            response.read()
            order.append("read")
    finally:
        guard.ensure_background_allowed = original
    assert order == ["budget", "send", "read"] and len(rows(log)) == 1


def test_caller_and_priority_are_required(tmp_path):
    with pytest.raises(TypeError):
        guard.call_model("req", 5, opener=Script())
    with pytest.raises(ValueError):
        guard.call_model("req", 5, caller="", priority="background", opener=Script())
    with pytest.raises(ValueError):
        guard.call_model("req", 5, caller="x", priority="whenever", opener=Script())


def test_every_usage_row_carries_a_caller(tmp_path):
    log = tmp_path / "u.jsonl"
    for caller, priority in (("a", "background"), ("b", "foreground")):
        with guard.call_model("req", 5, caller=caller, priority=priority, opener=Script(), path=log) as response:
            response.read()
    with pytest.raises(urllib.error.HTTPError):
        guard.call_model("req", 5, caller="c", priority="foreground", opener=Script(http_error(400)), path=log)
    assert [r["caller"] for r in rows(log)] == ["a", "b", "c"] and all(r["caller"] for r in rows(log))


# ---------------------------------------------------------------- backoff
def test_backoff_consecutive_429_waits_grow_and_stop_after_five_attempts(tmp_path):
    sleeper, opener = Sleeper(), Script(*[http_error(429) for _ in range(10)])
    with pytest.raises(urllib.error.HTTPError) as raised:
        guard.call_model("req", 5, caller="x", priority="background", opener=opener, path=tmp_path / "u.jsonl",
                         sleep=sleeper, rng=lambda: 1.0)
    assert raised.value.code == 429 and opener.calls == 5
    assert sleeper.waits == [5, 10, 20, 40]


def test_backoff_never_exceeds_the_cap_even_after_many_attempts(tmp_path):
    sleeper, opener = Sleeper(), Script(*[http_error(429) for _ in range(30)])
    with pytest.raises(urllib.error.HTTPError):
        guard.call_model("req", 5, caller="x", priority="background", opener=opener, path=tmp_path / "u.jsonl",
                         sleep=sleeper, rng=lambda: 1.0, max_attempts=12)
    assert len(sleeper.waits) == 11 and max(sleeper.waits) == 300
    assert sleeper.waits == sorted(sleeper.waits) and all(w <= 300 for w in sleeper.waits)


def test_backoff_jitter_stays_between_half_and_full_step():
    assert guard.backoff_delay(1, rng=lambda: 0.0) == 2.5
    assert guard.backoff_delay(1, rng=lambda: 1.0) == 5.0
    assert guard.backoff_delay(3, rng=lambda: 0.5) == pytest.approx(15.0)
    assert guard.backoff_delay(20, rng=lambda: 1.0) == 300.0


def test_backoff_follows_retry_after(tmp_path):
    sleeper = Sleeper()
    opener = Script(http_error(429, retry_after=20), FakeResponse())
    with guard.call_model("req", 5, caller="x", priority="background", opener=opener, path=tmp_path / "u.jsonl",
                          sleep=sleeper, rng=lambda: 0.0) as response:
        response.read()
    assert sleeper.waits == [20.0] and opener.calls == 2


def test_backoff_retries_5xx_and_timeouts_but_not_other_4xx(tmp_path):
    for first in (http_error(503), http_error(500), TimeoutError("slow")):
        sleeper, opener = Sleeper(), Script(first, FakeResponse())
        with guard.call_model("req", 5, caller="x", priority="background", opener=opener, path=tmp_path / "u.jsonl",
                              sleep=sleeper, rng=lambda: 1.0) as response:
            response.read()
        assert opener.calls == 2 and sleeper.waits == [5]
    for code in (400, 401, 403, 404, 422):
        sleeper, opener = Sleeper(), Script(http_error(code), FakeResponse())
        with pytest.raises(urllib.error.HTTPError):
            guard.call_model("req", 5, caller="x", priority="background", opener=opener, path=tmp_path / "u.jsonl", sleep=sleeper)
        assert opener.calls == 1 and sleeper.waits == []


def test_backoff_can_leave_timeouts_to_the_caller(tmp_path):
    sleeper, opener = Sleeper(), Script(TimeoutError("slow"), FakeResponse())
    with pytest.raises(TimeoutError):
        guard.call_model("req", 5, caller="x", priority="background", opener=opener, path=tmp_path / "u.jsonl",
                         sleep=sleeper, retry_timeouts=False)
    assert opener.calls == 1 and sleeper.waits == []
    opener = Script(http_error(429), FakeResponse())  # 429 still backs off
    with guard.call_model("req", 5, caller="x", priority="background", opener=opener, path=tmp_path / "u.jsonl",
                          sleep=sleeper, retry_timeouts=False, rng=lambda: 1.0) as response:
        response.read()
    assert sleeper.waits == [5]


def test_backoff_budget_is_rechecked_before_every_retry(tmp_path, monkeypatch):
    tiers = iter(["ok", "hard_cap"])
    monkeypatch.setattr(guard, "budget_tier", lambda **kw: next(tiers))
    opener = Script(http_error(429), FakeResponse())
    with pytest.raises(guard.BudgetPaused):
        guard.call_model("req", 5, caller="x", priority="background", opener=opener, path=tmp_path / "u.jsonl",
                         sleep=Sleeper(), rng=lambda: 1.0)
    assert opener.calls == 1


def test_backoff_foreground_is_not_delayed_by_retries(tmp_path):
    sleeper, opener = Sleeper(), Script(http_error(429), FakeResponse())
    with pytest.raises(urllib.error.HTTPError):
        guard.call_model("req", 5, caller="recall", priority="foreground", opener=opener, path=tmp_path / "u.jsonl", sleep=sleeper)
    assert opener.calls == 1 and sleeper.waits == []


# ---------------------------------------------------------------- foreground first
def test_background_gives_way_while_a_foreground_call_is_in_flight(tmp_path):
    clock = lambda: 1000.0
    seen = {}

    def foreground_opener(request, timeout=None):
        # while this foreground call is "in flight", a background call starts and has to wait
        waits = Sleeper(on_sleep=lambda n: None)
        background_opener = Script()
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 3:  # the foreground call finishes meanwhile
                seen["fg_done"] = True
                for marker in (tmp_path / "priority").glob("fg-[0-9]*"):
                    marker.unlink()
        with guard.call_model("req", 5, caller="bg", priority="background", opener=background_opener,
                              path=tmp_path / "b.jsonl", sleep=sleep, clock=clock) as response:
            response.read()
        seen["bg_waits"], seen["bg_calls"] = sleeps, background_opener.calls
        return FakeResponse()

    with guard.call_model("req", 5, caller="fg", priority="foreground", opener=foreground_opener,
                          path=tmp_path / "f.jsonl", clock=clock) as response:
        response.read()
    assert seen["bg_waits"] == [0.5, 0.5, 0.5] and seen["bg_calls"] == 1


def test_foreground_call_never_waits_for_a_background_call(tmp_path):
    sleeper = Sleeper()
    guard._mark_foreground("limited", lambda: 1000.0)
    with guard.call_model("req", 5, caller="fg", priority="foreground", opener=Script(), path=tmp_path / "u.jsonl",
                          sleep=sleeper, clock=lambda: 1000.0) as response:
        response.read()
    assert sleeper.waits == []


def test_background_yields_after_a_foreground_call_was_rate_limited_then_resumes(tmp_path):
    now = [1000.0]
    clock = lambda: now[0]
    with pytest.raises(urllib.error.HTTPError):
        guard.call_model("req", 5, caller="fg", priority="foreground", opener=Script(http_error(429)),
                         path=tmp_path / "u.jsonl", clock=clock)

    def sleep(seconds):
        now[0] += seconds
    waits = []
    sleep_and_record = lambda s: (waits.append(s), sleep(s))
    with guard.call_model("req", 5, caller="bg", priority="background", opener=Script(), path=tmp_path / "u.jsonl",
                          sleep=sleep_and_record, clock=clock) as response:
        response.read()
    assert waits and sum(waits) == pytest.approx(guard.FOREGROUND_COOLDOWN_SECONDS, abs=guard.YIELD_POLL_SECONDS)


def test_background_giving_way_is_bounded(tmp_path):
    guard._mark_foreground("limited", lambda: 1000.0)
    waits = []
    # the clock never moves, so the foreground marker never expires: the wait must still end
    with guard.call_model("req", 5, caller="bg", priority="background", opener=Script(), path=tmp_path / "u.jsonl",
                          sleep=waits.append, clock=lambda: 1000.0) as response:
        response.read()
    assert sum(waits) == guard.YIELD_MAX_SECONDS


def test_a_crashed_foreground_marker_goes_stale(tmp_path):
    marker = guard._mark_foreground("inflight", lambda: 1000.0)
    assert guard._foreground_busy(lambda: 1000.0 + 10)
    assert not guard._foreground_busy(lambda: 1000.0 + guard.FOREGROUND_STALE_SECONDS + 1)
    marker.unlink()
