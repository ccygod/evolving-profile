"""An endpoint that is strict about request shape must not fail every call.

Gateways in front of other vendors' models answer HTTP 400 for things the OpenAI schema allows:
"<model> does not support non-default temperature", a leading ``system`` message, a forced
``tool_choice`` (reported as an invalid tool schema). The provider adjusts the request as described,
retries, and remembers the adjustment per (endpoint, model) only after the retry has worked.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import openai
import pytest

from evolving_profile_api.engine.providers import openai_compatible_llm as mod
from evolving_profile_api.engine.providers.openai_compatible_llm import OpenAICompatibleLLM

TEMPERATURE = "claude-test does not support non-default temperature (request id: x)"
SYSTEM = "messages.0: use the top-level 'system' parameter for the initial system prompt"
SCHEMA = "工具 schema 无效，请检查工具定义后重试。"


def _status_error(status: int, message: str) -> openai.APIStatusError:
    request = httpx.Request("POST", "http://gateway.test/v1/chat/completions")
    response = httpx.Response(status, request=request, json={"error": {"message": message}})
    cls = openai.BadRequestError if status == 400 else openai.RateLimitError
    return cls(message, response=response, body={"error": {"message": message}})


def _llm(model: str, create: AsyncMock) -> OpenAICompatibleLLM:
    llm = OpenAICompatibleLLM(provider="openai", api_key="test", base_url="http://gateway.test/v1", model=model)
    llm._client = SimpleNamespace(
        base_url="http://gateway.test/v1",
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
    )
    return llm


def _messages():
    return [{"role": "system", "content": "你是检索助手"}, {"role": "user", "content": "问题"}]


@pytest.fixture(autouse=True)
def _forget():
    mod._ENDPOINT_ADAPTATIONS.clear()
    yield
    mod._ENDPOINT_ADAPTATIONS.clear()


def _key(model="claude-test"):
    return ("http://gateway.test/v1", model)


# ---- temperature ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_refused_temperature_is_dropped_retried_and_remembered():
    create = AsyncMock(side_effect=[_status_error(400, TEMPERATURE), "ok-1", "ok-2"])
    llm = _llm("claude-test", create)

    assert await llm._create_completion({"temperature": 0.1, "messages": []}) == "ok-1"
    assert create.await_count == 2 and "temperature" not in create.await_args_list[1].kwargs
    assert mod._ENDPOINT_ADAPTATIONS[_key()] == {"drop:temperature"}

    # Next call: removed before sending, so there is no wasted 400.
    assert await llm._create_completion({"temperature": 0.1, "messages": []}) == "ok-2"
    assert create.await_count == 3 and "temperature" not in create.await_args_list[2].kwargs


@pytest.mark.asyncio
async def test_nothing_is_remembered_when_the_retry_also_fails():
    create = AsyncMock(side_effect=[_status_error(400, TEMPERATURE), _status_error(400, "something else is wrong")])
    with pytest.raises(openai.BadRequestError):
        await _llm("claude-test", create)._create_completion({"temperature": 0.1, "messages": []})
    assert mod._ENDPOINT_ADAPTATIONS == {}


@pytest.mark.asyncio
async def test_other_models_on_the_same_endpoint_are_left_alone():
    await _llm("claude-test", AsyncMock(side_effect=[_status_error(400, TEMPERATURE), "ok"]))._create_completion(
        {"temperature": 0.3, "messages": []})
    other = AsyncMock(return_value="fine")
    await _llm("another-model", other)._create_completion({"temperature": 0.3, "messages": []})
    assert other.await_args.kwargs["temperature"] == 0.3


# ---- system message ------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_rejected_system_message_is_folded_into_the_first_user_message():
    create = AsyncMock(side_effect=[_status_error(400, SYSTEM), "ok", "ok"])
    llm = _llm("claude-test", create)
    assert await llm._create_completion({"messages": _messages()}) == "ok"
    sent = create.await_args_list[1].kwargs["messages"]
    assert [m["role"] for m in sent] == ["user"]
    assert sent[0]["content"].startswith("你是检索助手") and sent[0]["content"].endswith("问题")
    assert mod._ENDPOINT_ADAPTATIONS[_key()] == {"system_to_user"}

    await llm._create_completion({"messages": _messages()})  # remembered: no failed attempt first
    assert create.await_count == 3 and [m["role"] for m in create.await_args_list[2].kwargs["messages"]] == ["user"]


@pytest.mark.asyncio
async def test_system_adaptation_needs_a_leading_system_message():
    create = AsyncMock(side_effect=_status_error(400, SYSTEM))
    with pytest.raises(openai.BadRequestError):
        await _llm("claude-test", create)._create_completion({"messages": [{"role": "user", "content": "x"}]})
    assert create.await_count == 1


def test_system_fold_handles_list_content_and_a_system_only_prompt():
    params = {"messages": [{"role": "system", "content": "S"}, {"role": "user", "content": [{"type": "text", "text": "Q"}]}]}
    mod._system_to_user(params)
    assert params["messages"][0]["content"][0] == {"type": "text", "text": "S"} and len(params["messages"]) == 1
    only = {"messages": [{"role": "system", "content": "S"}]}
    mod._system_to_user(only)
    assert only["messages"] == [{"role": "user", "content": "S"}]


# ---- forced tool selection -----------------------------------------------------------------
@pytest.mark.asyncio
async def test_forced_tool_choice_the_server_cannot_explain_falls_back_to_auto():
    create = AsyncMock(side_effect=[_status_error(400, SCHEMA), "ok", "ok"])
    llm = _llm("claude-test", create)
    assert await llm._create_completion({"messages": [], "tools": [{}], "tool_choice": "required"}) == "ok"
    assert "tool_choice" not in create.await_args_list[1].kwargs
    assert mod._ENDPOINT_ADAPTATIONS[_key()] == {"auto_tool_choice"}
    await llm._create_completion({"messages": [], "tools": [{}], "tool_choice": "required"})
    assert create.await_count == 3 and "tool_choice" not in create.await_args_list[2].kwargs


@pytest.mark.asyncio
async def test_a_tool_schema_error_without_a_forced_choice_is_not_swallowed():
    create = AsyncMock(side_effect=_status_error(400, SCHEMA))
    with pytest.raises(openai.BadRequestError):
        await _llm("claude-test", create)._create_completion({"messages": [], "tools": [{}]})
    assert create.await_count == 1 and mod._ENDPOINT_ADAPTATIONS == {}


@pytest.mark.asyncio
async def test_tool_choice_none_is_never_turned_into_auto():
    create = AsyncMock(side_effect=_status_error(400, SCHEMA))
    with pytest.raises(openai.BadRequestError):
        await _llm("claude-test", create)._create_completion({"messages": [], "tools": [{}], "tool_choice": "none"})
    assert create.await_count == 1


@pytest.mark.asyncio
async def test_a_context_too_long_error_is_not_retried_as_auto():
    create = AsyncMock(side_effect=_status_error(400, "prompt exceeds maximum context length"))
    with pytest.raises(openai.BadRequestError):
        await _llm("claude-test", create)._create_completion({"messages": [], "tools": [{}], "tool_choice": "required"})
    assert create.await_count == 1


# ---- several at once, as seen on a real gateway --------------------------------------------
@pytest.mark.asyncio
async def test_a_strict_endpoint_needing_three_adjustments_is_adapted_step_by_step():
    create = AsyncMock(side_effect=[_status_error(400, SCHEMA), _status_error(400, SYSTEM),
                                    _status_error(400, TEMPERATURE), "ok", "ok"])
    llm = _llm("claude-test", create)
    params = {"messages": _messages(), "tools": [{}], "tool_choice": "required", "temperature": 0.2}
    assert await llm._create_completion(params) == "ok"
    final = create.await_args_list[3].kwargs
    assert "tool_choice" not in final and "temperature" not in final and [m["role"] for m in final["messages"]] == ["user"]
    assert mod._ENDPOINT_ADAPTATIONS[_key()] == {"auto_tool_choice", "system_to_user", "drop:temperature"}

    await llm._create_completion({"messages": _messages(), "tools": [{}], "tool_choice": "required", "temperature": 0.2})
    assert create.await_count == 5  # the second call needed no failed attempts at all


@pytest.mark.asyncio
async def test_adjustments_per_call_are_bounded():
    create = AsyncMock(side_effect=_status_error(400, SCHEMA + " " + SYSTEM + " " + TEMPERATURE))
    with pytest.raises(openai.BadRequestError):
        await _llm("claude-test", create)._create_completion(
            {"messages": _messages(), "tools": [{}], "tool_choice": "required", "temperature": 0.2})
    assert create.await_count <= mod._MAX_ADAPTATIONS_PER_CALL + 1
    assert mod._ENDPOINT_ADAPTATIONS == {}


# ---- things that are not about request shape -----------------------------------------------
@pytest.mark.asyncio
async def test_rate_limits_are_never_adapted():
    create = AsyncMock(side_effect=_status_error(429, "does not support non-default temperature but rate limited"))
    with pytest.raises(openai.RateLimitError):
        await _llm("claude-test", create)._create_completion({"temperature": 0.1, "messages": _messages()})
    assert create.await_count == 1


@pytest.mark.asyncio
async def test_refusal_naming_a_parameter_we_did_not_send_is_raised():
    create = AsyncMock(side_effect=_status_error(400, "model does not support top_p"))
    with pytest.raises(openai.BadRequestError):
        await _llm("claude-test", create)._create_completion({"temperature": 0.1, "messages": []})
    assert create.await_count == 1


def test_refusal_parser_only_names_droppable_sampling_parameters():
    parse = mod._refused_sampling_param
    assert parse(_status_error(400, "Unsupported value: 'temperature' does not support 0.2")) == "temperature"
    assert parse(_status_error(400, "this model does not support top_p")) == "top_p"
    assert parse(_status_error(400, "max_tokens is too large")) is None
    assert parse(_status_error(400, "invalid temperature range")) is None  # no refusal wording
    assert parse(ValueError("does not support temperature")) is None
