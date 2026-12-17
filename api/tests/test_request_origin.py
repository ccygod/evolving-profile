"""Host attribution and synthetic-traffic origin (X-EP-Host, X-EP-Host-Model, X-EP-Synthetic)."""

import asyncio

import pytest

from evolving_profile_api.engine import request_origin as ro
from evolving_profile_api.engine.llm_trace import LLMRequestRecord, LLMTraceContext, LLMTraceRecorder
from evolving_profile_api.engine import llm_trace


class _Rec(LLMTraceRecorder):
    def __init__(self):
        super().__init__(pool_getter=lambda: None, schema_getter=lambda: "public", enabled=True, allowed_scopes=[])
        self.records: list[LLMRequestRecord] = []

    def _record_fire_and_forget(self, record):
        self.records.append(record)


def _call(rec):
    rec.record_llm_call(provider="p", model="m", scope="reflect", messages=[], duration=0.1)
    return rec.records[-1].metadata


def test_no_origin_leaves_metadata_untouched():
    assert _call(_Rec()) == {}


def test_origin_goes_into_metadata():
    tok = ro.set_origin("claude-code", "claude-x-1")
    try:
        assert _call(_Rec()) == {"host_id": "claude-code", "host_model_id": "claude-x-1"}
    finally:
        ro.reset_origin(tok)


def test_missing_model_header_is_fine_and_values_are_sanitized():
    tok = ro.set_origin("co<d>ex\n", None)
    try:
        assert _call(_Rec()) == {"host_id": "codex"}
    finally:
        ro.reset_origin(tok)


def test_switch_off_writes_nothing(monkeypatch):
    monkeypatch.setenv(ro.ENV_FLAG, "0")
    tok = ro.set_origin("claude-code", "m")
    try:
        assert _call(_Rec()) == {}
    finally:
        ro.reset_origin(tok)


def test_explicit_call_metadata_is_not_overridden():
    tok = ro.set_origin("claude-code", None)
    t2 = llm_trace.set_trace_context(LLMTraceContext(metadata={"host_id": "explicit"}))
    try:
        assert _call(_Rec())["host_id"] == "explicit"
    finally:
        llm_trace.reset_trace_context(t2)
        ro.reset_origin(tok)


def test_payload_carries_origin_and_task_binds_it():
    tok = ro.set_origin("codex", "gpt-x")
    ts = ro.set_synthetic("eval")
    try:
        payload = ro.stamp_payload({"type": "consolidation"})
    finally:
        ro.reset_synthetic(ts)
        ro.reset_origin(tok)
    assert payload[ro.PAYLOAD_KEY] == {"host_id": "codex", "host_model_id": "gpt-x", "synthetic": "eval"}
    with ro.bind_for_task(payload, "consolidation"):
        assert ro.PAYLOAD_KEY not in payload
        assert ro.current_origin() == {"host_id": "codex", "host_model_id": "gpt-x"}
        assert ro.current_synthetic() == "eval"
    assert ro.current_origin() is None and ro.current_synthetic() is None


def test_task_without_origin_is_labelled_background():
    with ro.bind_for_task({"type": "refresh_mental_model"}, "refresh_mental_model"):
        assert ro.current_origin() == {"host_id": "background:refresh_mental_model"}


def test_stamp_without_origin_adds_nothing():
    assert ro.stamp_payload({"type": "x"}) == {"type": "x"}


def test_synthetic_values_are_whitelisted():
    assert ro.normalize_synthetic("EVAL") == "eval"
    assert ro.normalize_synthetic("hook_probe") == "hook_probe"
    assert ro.normalize_synthetic("whatever") is None


@pytest.mark.asyncio
async def test_middleware_binds_headers_and_resets():
    seen = {}

    async def app(scope, receive, send):
        seen["origin"] = ro.current_origin()
        seen["synthetic"] = ro.current_synthetic()

    mw = ro.RequestOriginMiddleware(app)
    scope = {
        "type": "http",
        "headers": [(b"x-ep-host", b"claude-code"), (b"x-ep-host-model", b"m1"), (b"x-ep-synthetic", b"eval")],
    }
    await mw(scope, None, None)
    assert seen == {"origin": {"host_id": "claude-code", "host_model_id": "m1"}, "synthetic": "eval"}
    assert ro.current_origin() is None

    await mw({"type": "http", "headers": []}, None, None)
    assert seen == {"origin": None, "synthetic": None}
