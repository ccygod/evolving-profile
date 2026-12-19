"""Each model call in the ledger says which chain member served it (primary / n-th fallback), whether it
was a fallback after an earlier member failed, and whether its token counts are an estimate."""

import json

import pytest

from evolving_profile_api.config import LLMStrategyConfig
from evolving_profile_api.engine.llm_trace import LLMRequestRecord, LLMTraceRecorder, current_member_context, estimate_usage
from evolving_profile_api.engine.multi_llm import MultiLLMProvider
from evolving_profile_api.engine.offledger_usage import OffLedgerRecorder


class _Capture(LLMTraceRecorder):
    def __init__(self):
        super().__init__(pool_getter=lambda: None, schema_getter=lambda: "public", enabled=True, allowed_scopes=[])
        self.records: list[LLMRequestRecord] = []

    def _record_fire_and_forget(self, record):
        self.records.append(record)


class _Member:
    """Behaves like a provider: records its own call in the ledger, then returns or raises."""

    def __init__(self, name, recorder, fail=False, usage=(10, 5)):
        self.provider = "openai"
        self.model = f"{name}-model"
        self._provider_impl = object()
        self.recorder, self.fail, self.usage = recorder, fail, usage

    async def call(self, **kwargs):
        self.recorder.record_llm_call(
            provider=self.provider, model=self.model, scope="memory",
            messages=[{"role": "user", "content": "hello"}],
            response_content=None if self.fail else "answer text",
            input_tokens=0 if self.fail else self.usage[0], output_tokens=0 if self.fail else self.usage[1],
            error=RuntimeError("down") if self.fail else None,
        )
        if self.fail:
            raise RuntimeError("down")
        return "ok"

    async def verify_connection(self):
        pass

    async def cleanup(self):
        pass


def _chain(*members):
    return MultiLLMProvider(list(members), LLMStrategyConfig(mode="failover"))


@pytest.mark.asyncio
async def test_primary_success_is_recorded_for_the_primary_only():
    rec = _Capture()
    await _chain(_Member("a", rec), _Member("b", rec)).call(messages=[])
    assert len(rec.records) == 1
    only = rec.records[0]
    assert only.model == "a-model" and only.status == "success"
    assert (only.metadata["member_slot"], only.metadata["member_role"], only.metadata["via_fallback"]) == (0, "primary", False)
    assert (only.input_tokens, only.output_tokens, only.total_tokens) == (10, 5, 15)
    assert "usage_estimated" not in only.metadata


@pytest.mark.asyncio
async def test_failed_primary_and_serving_fallback_each_get_their_own_row():
    rec = _Capture()
    await _chain(_Member("a", rec, fail=True), _Member("b", rec, usage=(30, 4))).call(messages=[])
    first, second = rec.records
    assert (first.model, first.status, first.metadata["member_slot"], first.metadata["via_fallback"]) == ("a-model", "error", 0, False)
    assert (second.model, second.status, second.metadata["member_slot"], second.metadata["member_role"], second.metadata["via_fallback"]) == (
        "b-model", "success", 1, "fallback", True)
    assert second.total_tokens == 34 and first.total_tokens is None


@pytest.mark.asyncio
async def test_member_context_is_cleared_after_the_call():
    rec = _Capture()
    await _chain(_Member("a", rec)).call(messages=[])
    assert current_member_context() is None


def test_success_without_usage_is_estimated_and_flagged():
    rec = _Capture()
    rec.record_llm_call(provider="openai", model="m", scope="memory", messages=[{"role": "user", "content": "x" * 300}],
                        response_content="y" * 30, input_tokens=0, output_tokens=0)
    r = rec.records[0]
    assert r.metadata["usage_estimated"] is True
    assert (r.input_tokens, r.output_tokens) == estimate_usage([{"role": "user", "content": "x" * 300}], "y" * 30)
    assert r.input_tokens > 100 and r.output_tokens == 10


def test_failure_without_usage_is_never_estimated():
    rec = _Capture()
    rec.record_llm_call(provider="openai", model="m", scope="memory", messages=[{"role": "user", "content": "x" * 300}],
                        error=RuntimeError("down"))
    r = rec.records[0]
    assert r.input_tokens is None and "usage_estimated" not in r.metadata


def test_reported_usage_is_left_alone():
    rec = _Capture()
    rec.record_llm_call(provider="openai", model="m", scope="memory", messages=[{"role": "user", "content": "x" * 300}],
                        response_content="y", input_tokens=7, output_tokens=3)
    r = rec.records[0]
    assert (r.input_tokens, r.output_tokens) == (7, 3) and "usage_estimated" not in r.metadata


@pytest.mark.asyncio
async def test_offledger_recorder_carries_the_member_fields(tmp_path):
    log = tmp_path / "usage.jsonl"
    recorder = OffLedgerRecorder("tool_x", path=log)

    class Member(_Member):
        async def call(self, **kwargs):
            recorder.record_llm_call(model=self.model, scope="memory", input_tokens=4, output_tokens=2)
            return "ok"

    await _chain(Member("a", None)).call(messages=[])
    row = json.loads(log.read_text().splitlines()[0])
    assert (row["slot"], row["role"], row["via_fallback"], row["total_tokens"]) == (0, "primary", False, 6)


def test_estimate_switch_off_keeps_the_old_zero_record(monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_API_LLM_ESTIMATE_MISSING_USAGE", "0")
    rec = _Capture()
    rec.record_llm_call(provider="openai", model="m", scope="memory", messages=[{"role": "user", "content": "x" * 300}],
                        response_content="y" * 30, input_tokens=0, output_tokens=0)
    r = rec.records[0]
    assert r.input_tokens is None and r.total_tokens is None and "usage_estimated" not in r.metadata


def test_empty_call_is_not_estimated():
    from evolving_profile_api.engine.llm_trace import estimate_usage

    assert estimate_usage([], None) == (0, 0)
    assert estimate_usage({}, "") == (0, 0)
    assert estimate_usage([{"role": "user", "content": "hello there"}], "ok")[0] > 0
