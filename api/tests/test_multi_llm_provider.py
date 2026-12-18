"""Unit tests for MultiLLMProvider routing (failover + weighted round-robin).

Deterministic: members are lightweight fakes that record calls and either return
a sentinel or raise a chosen exception. No real providers / network.
"""

import asyncio

import pytest

from evolving_profile_api.config import LLMStrategyConfig
from evolving_profile_api.engine.llm_wrapper import OutputTooLongError
from evolving_profile_api.engine.multi_llm import (
    MultiLLMProvider,
    _should_failover,
    _WeightedRoundRobin,
)


class FakeMember:
    """Stands in for an LLMProvider member.

    ``behavior`` is a value to return, or an exception instance/class to raise.
    Each ``call`` / ``call_with_tools`` is recorded so tests can assert which
    member served (and how many times).
    """

    def __init__(self, name: str, behavior):
        self.provider = name
        self.model = f"{name}-model"
        self._provider_impl = object()
        self.behavior = behavior
        self.calls = 0
        self.verified = 0

    async def call(self, **kwargs):
        self.calls += 1
        return self._resolve()

    async def call_with_tools(self, **kwargs):
        self.calls += 1
        return self._resolve()

    async def verify_connection(self):
        self.verified += 1
        if isinstance(self.behavior, BaseException) or (
            isinstance(self.behavior, type) and issubclass(self.behavior, BaseException)
        ):
            raise self.behavior if isinstance(self.behavior, BaseException) else self.behavior()

    async def cleanup(self):
        pass

    def _resolve(self):
        b = self.behavior
        if isinstance(b, BaseException):
            raise b
        if isinstance(b, type) and issubclass(b, BaseException):
            raise b()
        return b


def _failover(*members):
    return MultiLLMProvider(list(members), LLMStrategyConfig(mode="failover"))


def _round_robin(*members, weights=None):
    return MultiLLMProvider(list(members), LLMStrategyConfig(mode="round-robin", weights=weights))


# ── failover ─────────────────────────────────────────────────────────────────


async def test_failover_uses_primary_on_success():
    a, b = FakeMember("a", "RA"), FakeMember("b", "RB")
    result = await _failover(a, b).call(messages=[])
    assert result == "RA"
    assert (a.calls, b.calls) == (1, 0)  # secondary untouched


async def test_failover_advances_only_after_member_raises():
    a = FakeMember("a", RuntimeError("primary down"))
    b = FakeMember("b", "RB")
    result = await _failover(a, b).call(messages=[])
    assert result == "RB"
    assert (a.calls, b.calls) == (1, 1)


async def test_failover_reraises_last_exception_when_all_fail():
    a = FakeMember("a", RuntimeError("first"))
    b = FakeMember("b", ValueError("last"))
    with pytest.raises(ValueError, match="last"):
        await _failover(a, b).call(messages=[])
    assert (a.calls, b.calls) == (1, 1)


async def test_call_with_tools_fails_over_too():
    a = FakeMember("a", RuntimeError("down"))
    b = FakeMember("b", "tools-ok")
    result = await _failover(a, b).call_with_tools(messages=[], tools=[])
    assert result == "tools-ok"
    assert (a.calls, b.calls) == (1, 1)


# ── error classification ──────────────────────────────────────────────────────


async def test_output_too_long_is_not_failed_over():
    a = FakeMember("a", OutputTooLongError("too long"))
    b = FakeMember("b", "RB")
    with pytest.raises(OutputTooLongError):
        await _failover(a, b).call(messages=[])
    assert b.calls == 0  # never tried the secondary


async def test_cancellation_propagates_without_failover():
    a = FakeMember("a", asyncio.CancelledError())
    b = FakeMember("b", "RB")
    with pytest.raises(asyncio.CancelledError):
        await _failover(a, b).call(messages=[])
    assert b.calls == 0


def test_should_failover_classification():
    assert _should_failover(RuntimeError()) is True
    assert _should_failover(ValueError()) is True
    assert _should_failover(OutputTooLongError("x")) is False
    assert _should_failover(asyncio.CancelledError()) is False
    assert _should_failover(KeyboardInterrupt()) is False
    assert _should_failover(SystemExit()) is False


# ── round-robin ───────────────────────────────────────────────────────────────


async def test_round_robin_rotates_start_member():
    a, b, c = FakeMember("a", "RA"), FakeMember("b", "RB"), FakeMember("c", "RC")
    rr = _round_robin(a, b, c)
    results = [await rr.call(messages=[]) for _ in range(3)]
    # Smooth WRR with uniform weights visits every member once per cycle.
    assert sorted(results) == ["RA", "RB", "RC"]
    assert (a.calls, b.calls, c.calls) == (1, 1, 1)


async def test_round_robin_falls_over_when_selected_member_fails():
    a = FakeMember("a", RuntimeError("a down"))
    b = FakeMember("b", "RB")
    # Two members, uniform weights: whichever is selected first, a failure must
    # still produce a successful result via the other member.
    rr = _round_robin(a, b)
    result = await rr.call(messages=[])
    assert result == "RB"


async def test_weighted_round_robin_honors_ratio():
    a, b = FakeMember("a", "RA"), FakeMember("b", "RB")
    rr = _round_robin(a, b, weights=[3, 1])
    for _ in range(8):
        await rr.call(messages=[])
    # 3:1 over 8 requests → a served 6, b served 2.
    assert (a.calls, b.calls) == (6, 2)


def test_weighted_scheduler_distribution():
    sched = _WeightedRoundRobin([5, 1])
    picks = [sched.next() for _ in range(6)]
    assert picks.count(0) == 5
    assert picks.count(1) == 1


# ── construction / delegation ─────────────────────────────────────────────────


def test_weights_length_must_match_members():
    with pytest.raises(ValueError, match="weights"):
        MultiLLMProvider(
            [FakeMember("a", "x"), FakeMember("b", "y")],
            LLMStrategyConfig(mode="round-robin", weights=[1, 1, 1]),
        )


def test_attribute_passthrough_to_primary():
    a, b = FakeMember("a", "RA"), FakeMember("b", "RB")
    multi = _failover(a, b)
    assert multi.provider == "a"  # primary
    assert multi.model == "a-model"
    assert multi._provider_impl is a._provider_impl


async def test_verify_connection_strict_primary_soft_secondary():
    # Primary down → raises (strict).
    down_primary = _failover(FakeMember("a", RuntimeError("down")), FakeMember("b", "RB"))
    with pytest.raises(RuntimeError):
        await down_primary.verify_connection()

    # Secondary down → swallowed (soft), primary still verified.
    a = FakeMember("a", "RA")
    b = FakeMember("b", RuntimeError("down"))
    await _failover(a, b).verify_connection()
    assert a.verified == 1 and b.verified == 1


# ── fallback guard rails ──────────────────────────────────────────────────────


class _GatewayTimeout(Exception):
    """Shape of an OpenAI-SDK 524: a status_code attribute on a generic error."""

    status_code = 524


@pytest.fixture
def fresh_ledger(monkeypatch, tmp_path):
    import evolving_profile_api.engine.multi_llm as ml

    ledger = ml.TokenLedger(tmp_path / "ledger.json")
    monkeypatch.setattr(ml, "_ledger", ledger)
    return ledger


async def test_consolidation_timeout_is_surfaced_not_failed_over(fresh_ledger):
    a = FakeMember("a", _GatewayTimeout("gateway timeout"))
    b = FakeMember("b", "RB")
    with pytest.raises(_GatewayTimeout):
        await _failover(a, b).call(messages=[], scope="consolidation")
    assert b.calls == 0  # the caller halves the batch instead


async def test_timeout_in_other_scopes_still_fails_over(fresh_ledger):
    a = FakeMember("a", TimeoutError("slow"))
    b = FakeMember("b", "RB")
    assert await _failover(a, b).call(messages=[], scope="retain_extract_facts") == "RB"
    assert (a.calls, b.calls) == (1, 1)


async def test_non_timeout_error_in_consolidation_still_fails_over(fresh_ledger):
    a = FakeMember("a", RuntimeError("502 bad gateway"))
    b = FakeMember("b", "RB")
    assert await _failover(a, b).call(messages=[], scope="consolidation") == "RB"


async def test_timeout_scopes_are_configurable(fresh_ledger, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_API_LLM_NO_FAILOVER_ON_TIMEOUT_SCOPES", "")
    a = FakeMember("a", _GatewayTimeout("gateway timeout"))
    b = FakeMember("b", "RB")
    assert await _failover(a, b).call(messages=[], scope="consolidation") == "RB"


async def test_fallback_is_skipped_once_its_daily_budget_is_spent(fresh_ledger, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_API_LLM_FALLBACK_DAILY_TOKENS", "1000")
    a = FakeMember("a", RuntimeError("primary down"))
    b = FakeMember("b", "RB")
    provider = _failover(a, b)
    assert await provider.call(messages=[], scope="retain") == "RB"
    fresh_ledger.add(b.provider, b.model, 1000)
    with pytest.raises(RuntimeError, match="primary down"):
        await provider.call(messages=[], scope="retain")
    assert b.calls == 1  # not called again after the budget was spent


async def test_primary_is_never_gated_by_the_fallback_budget(fresh_ledger, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_API_LLM_FALLBACK_DAILY_TOKENS", "10")
    a, b = FakeMember("a", "RA"), FakeMember("b", "RB")
    fresh_ledger.add(a.provider, a.model, 10_000)
    assert await _failover(a, b).call(messages=[]) == "RA"


def test_token_ledger_counts_persists_and_rolls_over(tmp_path, monkeypatch):
    import evolving_profile_api.engine.multi_llm as ml

    path = tmp_path / "ledger.json"
    ledger = ml.TokenLedger(path)
    ledger.record_llm_call(provider="openai", model="m", input_tokens=700, output_tokens=300, error=None)
    ledger.record_llm_call(provider="openai", model="m", input_tokens=5, output_tokens=0, error=RuntimeError("x"))
    assert ledger.used("openai", "m") == 1005
    ledger.flush()
    assert ml.TokenLedger(path).used("openai", "m") == 1005  # survives a restart
    monkeypatch.setattr(ml.TokenLedger, "_today", staticmethod(lambda: "2999-01-01"))
    assert ledger.used("openai", "m") == 0  # a new day starts empty
    assert ml.TokenLedger(path).used("openai", "m") == 0  # and so does a restart on that day


def test_two_processes_sharing_a_ledger_file_do_not_overwrite_each_other(tmp_path):
    import evolving_profile_api.engine.multi_llm as ml

    path = tmp_path / "ledger.json"
    api, worker = ml.TokenLedger(path), ml.TokenLedger(path)
    api.add("openai", "m", 400)
    worker.add("openai", "m", 250)
    api.flush()
    worker.flush()
    api.flush()  # a later flush brings the worker's share back in
    assert api.used("openai", "m") == 650
    assert worker.used("openai", "m") == 650
    assert ml.TokenLedger(path).used("openai", "m") == 650


def test_ledger_keeps_counting_when_the_file_cannot_be_written(tmp_path):
    import evolving_profile_api.engine.multi_llm as ml

    blocked = tmp_path / "file-not-dir"
    blocked.write_text("x")
    ledger = ml.TokenLedger(blocked / "ledger.json")  # parent is a file: every write fails
    ledger.add("openai", "m", 123)
    ledger.flush()
    assert ledger.used("openai", "m") == 123


# ── patient primary for background work ───────────────────────────────────────


class _Outage(Exception):
    status_code = 403  # e.g. quota exhausted / account overdue


class _BadRequest(Exception):
    status_code = 400  # about this request; waiting cannot help


@pytest.fixture
def patient(monkeypatch, tmp_path):
    import evolving_profile_api.engine.multi_llm as ml

    state = ml.PrimaryOutageState(tmp_path / "outage.json")
    monkeypatch.setattr(ml, "_outage_state", state)
    monkeypatch.setattr(ml, "_ledger", ml.TokenLedger(tmp_path / "ledger.json"))
    monkeypatch.setenv("EVOLVING_PROFILE_API_LLM_PATIENT_RETRY_SECONDS", "1800")
    monkeypatch.setenv("EVOLVING_PROFILE_API_LLM_PATIENT_MAX_WAIT_SECONDS", "10800")
    return ml, state


async def _patient_call(ml, provider, active=True):
    with ml.patient_background_work(active):
        return await provider.call(messages=[], scope="reflect_tool_call")


async def test_patient_work_waits_for_the_primary_instead_of_using_the_next_member(patient):
    ml, state = patient
    a, b = FakeMember("a", _Outage("quota")), FakeMember("b", "RB")
    with pytest.raises(ml.PrimaryRetryLaterError) as info:
        await _patient_call(ml, _failover(a, b))
    assert b.calls == 0
    wait = (info.value.retry_at - ml.datetime.datetime.now(ml.datetime.timezone.utc)).total_seconds()
    assert 1700 < wait <= 1800
    assert state.get("a/a-model|patient") is not None


async def test_primary_is_not_called_again_before_the_next_probe(patient):
    ml, _ = patient
    a, b = FakeMember("a", _Outage("quota")), FakeMember("b", "RB")
    provider = _failover(a, b)
    with pytest.raises(ml.PrimaryRetryLaterError):
        await _patient_call(ml, provider)
    with pytest.raises(ml.PrimaryRetryLaterError):
        await _patient_call(ml, provider)
    assert a.calls == 1 and b.calls == 0  # the second attempt did not even touch the primary


async def test_interactive_calls_still_fail_over_immediately(patient):
    ml, _ = patient
    a, b = FakeMember("a", _Outage("quota")), FakeMember("b", "RB")
    assert await _failover(a, b).call(messages=[], scope="reflect_tool_call") == "RB"
    a2, b2 = FakeMember("a", _Outage("quota")), FakeMember("b", "RB")
    assert await _patient_call(ml, _failover(a2, b2), active=False) == "RB"


async def test_request_shaped_errors_fail_over_at_once_even_for_patient_work(patient):
    ml, _ = patient
    a, b = FakeMember("a", _BadRequest("schema")), FakeMember("b", "RB")
    assert await _patient_call(ml, _failover(a, b)) == "RB"


async def test_after_the_wait_window_the_next_member_takes_over_and_the_primary_is_probed(patient):
    ml, state = patient
    now = ml.time.time()
    state._update(lambda d: d.update({"a/a-model|patient": {"first_at": now - 11000, "last_at": now - 60}}))
    a, b = FakeMember("a", _Outage("quota")), FakeMember("b", "RB")
    provider = _failover(a, b)
    assert await _patient_call(ml, provider) == "RB"  # waited long enough: aux serves
    assert a.calls == 0  # next probe not due yet, so the primary was skipped
    state._update(lambda d: d.update({"a/a-model|patient": {"first_at": now - 11000, "last_at": now - 2000}}))
    assert await _patient_call(ml, provider) == "RB"
    assert a.calls == 1  # probe was due: tried the primary, it still failed, aux served


async def test_recovered_primary_takes_the_work_back_and_clears_the_outage(patient):
    ml, state = patient
    now = ml.time.time()
    state._update(lambda d: d.update({"a/a-model|patient": {"first_at": now - 11000, "last_at": now - 2000}}))
    a, b = FakeMember("a", "RA"), FakeMember("b", "RB")
    assert await _patient_call(ml, _failover(a, b)) == "RA"
    assert state.get("a/a-model|patient") is None


async def test_timeouts_connection_loss_and_5xx_count_as_primary_outages(patient):
    ml, _ = patient

    class Gateway(Exception):
        status_code = 524

    for exc in (TimeoutError("slow"), ConnectionError("reset"), Gateway("cf")):
        a, b = FakeMember("a", exc), FakeMember("b", "RB")
        with pytest.raises(ml.PrimaryRetryLaterError):
            await _patient_call(ml, _failover(a, b))
        patient[1].clear("a/a-model|patient")
        assert b.calls == 0


def test_the_retry_later_signal_is_the_one_the_task_runner_already_reschedules():
    from evolving_profile_api.engine.llm_interface import ProviderRateLimitResetError
    import evolving_profile_api.engine.multi_llm as ml

    assert issubclass(ml.PrimaryRetryLaterError, ProviderRateLimitResetError)


# ── global daily token guard ──────────────────────────────────────────────────


@pytest.fixture
def budget(monkeypatch, tmp_path):
    """Drive the guard's state and 'is this a background task' flag directly."""
    import evolving_profile_api.engine.daily_token_budget as dtb
    import evolving_profile_api.engine.multi_llm as ml

    monkeypatch.setattr(ml, "_ledger", ml.TokenLedger(tmp_path / "ledger.json"))
    monkeypatch.setattr(ml, "_outage_state", ml.PrimaryOutageState(tmp_path / "outage.json"))
    monkeypatch.delenv("EVOLVING_PROFILE_API_LLM_FALLBACK_DAILY_TOKENS", raising=False)
    holder = {"state": None}

    async def fake_state():
        return holder["state"]

    monkeypatch.setattr(dtb, "current_budget_state", fake_state)
    return dtb, ml, holder


def _state(tier, today=1, **extra):
    return {"enabled": True, "effective_tier": tier, "today_tokens": today, "downgrade_tokens": 15_000_000,
            "hard_cap_tokens": 25_000_000, **extra}


async def test_a_running_background_task_stops_at_the_hard_cap(budget):
    dtb, ml, holder = budget
    holder["state"] = _state("hard_cap", 26_000_000)
    a = FakeMember("a", "RA")
    token = dtb.set_background_work(True)
    try:
        with pytest.raises(ml.DailyBudgetPausedError) as info:
            await _failover(a, FakeMember("b", "RB")).call(messages=[], scope="consolidation")
    finally:
        dtb.reset_background_work(token)
    assert a.calls == 0  # no call was made once the cap was reached
    assert "hard_cap" in str(info.value)


async def test_the_pause_signal_is_the_one_the_task_runner_reschedules(budget):
    from evolving_profile_api.engine.llm_interface import ProviderRateLimitResetError

    _, ml, _ = budget
    assert issubclass(ml.DailyBudgetPausedError, ProviderRateLimitResetError)


async def test_interactive_calls_are_never_paused_by_the_guard(budget):
    _, _, holder = budget
    holder["state"] = _state("hard_cap", 26_000_000)
    a = FakeMember("a", "RA")
    assert await _failover(a, FakeMember("b", "RB")).call(messages=[], scope="recall") == "RA"


async def test_patient_work_also_pauses_at_the_downgrade_line_but_other_background_work_does_not(budget):
    dtb, ml, holder = budget
    holder["state"] = _state("downgrade", 16_000_000)
    token = dtb.set_background_work(True)
    try:
        # mental-model refresh (patient): the guard defers it at this tier
        with ml.patient_background_work(True):
            with pytest.raises(ml.DailyBudgetPausedError):
                await _failover(FakeMember("a", "RA"), FakeMember("b", "RB")).call(messages=[], scope="reflect")
        # consolidation keeps running in eco mode at this tier
        assert await _failover(FakeMember("a", "RA"), FakeMember("b", "RB")).call(messages=[], scope="consolidation") == "RA"
    finally:
        dtb.reset_background_work(token)


async def test_an_unknown_or_disabled_budget_never_blocks_a_call(budget):
    dtb, _, holder = budget
    token = dtb.set_background_work(True)
    try:
        holder["state"] = None
        assert await _failover(FakeMember("a", "RA"), FakeMember("b", "RB")).call(messages=[], scope="x") == "RA"
        holder["state"] = _state("hard_cap", enabled=False)
        assert await _failover(FakeMember("a", "RA"), FakeMember("b", "RB")).call(messages=[], scope="x") == "RA"
    finally:
        dtb.reset_background_work(token)


def test_the_fallback_cap_follows_the_global_guard_settings(monkeypatch):
    import evolving_profile_api.engine.daily_token_budget as dtb

    monkeypatch.delenv("EVOLVING_PROFILE_API_LLM_FALLBACK_DAILY_TOKENS", raising=False)
    monkeypatch.setattr(dtb, "load_daily_budget_settings", lambda *a, **k: ({"enabled": True, "downgrade_tokens": 15_000_000}, None))
    assert dtb.fallback_daily_limit() == 5_000_000  # a third of the downgrade line
    monkeypatch.setattr(dtb, "load_daily_budget_settings", lambda *a, **k: ({"enabled": True, "downgrade_tokens": 30_000_000}, None))
    assert dtb.fallback_daily_limit() == 10_000_000  # changing the guard moves it too
    monkeypatch.setattr(dtb, "load_daily_budget_settings", lambda *a, **k: ({"enabled": False, "downgrade_tokens": 15_000_000}, None))
    assert dtb.fallback_daily_limit() == 0  # guard off => no cap
    monkeypatch.setenv("EVOLVING_PROFILE_API_LLM_FALLBACK_DAILY_TOKENS", "123")
    assert dtb.fallback_daily_limit() == 123  # an explicit override still wins


# ── fallback circuit breaker and endpoint screening ───────────────────────────────

from evolving_profile_api.engine import multi_llm as _ml  # noqa: E402


class _Boom(Exception):
    pass


def test_endpoint_problem_flags_documentation_pages_only():
    assert _ml.endpoint_problem("https://docs.example.com/zh/model-studio/get-api-key")
    assert _ml.endpoint_problem("https://example.com/guide/index.html")
    assert _ml.endpoint_problem("example.com/v1")
    assert _ml.endpoint_problem("") is None
    assert _ml.endpoint_problem("https://api.example.com/v1") is None
    assert _ml.endpoint_problem("https://llm.example.cn/compatible-mode/v1") is None
    assert _ml.endpoint_problem("http://localhost:11434/v1") is None


def test_fallback_with_a_documentation_url_is_never_called():
    primary = FakeMember("p", _Boom("down"))
    bad = FakeMember("bad", "never")
    bad.base_url = "https://docs.example.com/zh/get-api-key"
    good = FakeMember("good", "ok")
    good.base_url = "https://api.example.com/v1"
    router = _failover(primary, bad, good)
    for _ in range(3):
        assert asyncio.run(router.call(messages=[])) == "ok"
    assert bad.calls == 0 and good.calls == 3


def test_breaker_opens_after_consecutive_failures_and_probes_again(monkeypatch):
    monkeypatch.setenv(_ml.ENV_BREAKER_FAILURES, "3")
    monkeypatch.setenv(_ml.ENV_BREAKER_COOLDOWN, "600")
    primary = FakeMember("p", _Boom("down"))
    flaky = FakeMember("flaky", _Boom("401"))
    last = FakeMember("last", "ok")
    router = _failover(primary, flaky, last)
    for _ in range(5):
        assert asyncio.run(router.call(messages=[])) == "ok"
    assert flaky.calls == 3  # opened on the third failure, skipped afterwards
    # cooling-off over: one probe; it fails again, so the pause doubles
    key = "1"
    router._breaker._rows[key]["open_until"] = 0.0
    asyncio.run(router.call(messages=[]))
    assert flaky.calls == 4
    row = router._breaker._rows[key]
    assert row["open_until"] - __import__("time").time() > 600
    # a success closes it
    router._breaker._rows[key]["open_until"] = 0.0
    flaky.behavior = "fine"
    assert asyncio.run(router.call(messages=[])) == "fine"
    assert key not in router._breaker._rows


def test_breaker_can_be_turned_off_and_never_gates_the_primary(monkeypatch):
    monkeypatch.setenv(_ml.ENV_BREAKER_FAILURES, "0")
    primary = FakeMember("p", _Boom("down"))
    flaky = FakeMember("flaky", _Boom("x"))
    last = FakeMember("last", "ok")
    router = _failover(primary, flaky, last)
    for _ in range(6):
        asyncio.run(router.call(messages=[]))
    assert flaky.calls == 6 and primary.calls == 6
