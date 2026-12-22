"""An UPDATE that would throw away what an observation says is checked before it is written."""

import types
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from evolving_profile_api.engine.consolidation import consolidator, detail_guard
from evolving_profile_api.engine.consolidation.consolidator import (
    _BatchLLMResult,
    _CreateAction,
    _guard_lossy_updates,
    _UpdateAction,
)
from evolving_profile_api.engine.consolidation.detail_guard import DetailReview
from evolving_profile_api.engine.llm_interface import ProviderRateLimitResetError

OLD = "刘老师的讲座定在 2026-10-12，地点是图书馆 301 室，主题为《科研选题》，预计 80 人参加，由 Alice 主持。"
OTHER = "刘老师偏好用深色背景做课件，字号不小于二十四，并且每页只放一个重点内容。"


def test_only_updates_that_lose_much_are_suspicious():
    assert detail_guard.suspicious(OLD, OTHER)
    assert not detail_guard.suspicious(OLD, OLD + "已有 65 人报名。")
    assert not detail_guard.suspicious(OLD, OLD.replace("301", "402"))
    assert not detail_guard.suspicious("讲座在 301 室。", OTHER)  # too short to hold much
    assert "alice" in detail_guard.lost_details(OLD, OTHER)


async def _guard(verdict, *, free_slots=None, creates=(), new=OTHER):
    result = _BatchLLMResult(
        updates=[_UpdateAction(text=new, observation_id="o", source_fact_ids=["f"])], creates=list(creates)
    )
    llm = MagicMock()
    llm.call = AsyncMock(**({"side_effect": verdict} if isinstance(verdict, Exception) else {"return_value": verdict}))
    engine = MagicMock()
    engine._consolidation_llm_config.with_config.return_value = llm
    await _guard_lossy_updates(
        result, engine, "bank", types.SimpleNamespace(llm_temperature_consolidation=None),
        observations=[types.SimpleNamespace(id="o", text=OLD)], memories=[{"id": "f", "text": OTHER}],
        free_slots=free_slots,
    )
    return result, llm


@pytest.mark.asyncio
async def test_verdicts_are_applied():
    result, llm = await _guard(DetailReview(action="accept"))
    assert [u.text for u in result.updates] == [OTHER] and not result.creates
    prompt = llm.call.await_args.kwargs["messages"][0]["content"]
    assert OLD in prompt and OTHER in prompt

    result, _ = await _guard('{"action": "merge", "text": "合并后的内容", "reason": ""}')
    assert [u.text for u in result.updates] == ["合并后的内容"]

    result, _ = await _guard({"action": "split", "text": "新的一条", "reason": ""})
    assert not result.updates
    assert [(c.text, c.source_fact_ids) for c in result.creates] == [("新的一条", ["f"])]


@pytest.mark.asyncio
async def test_no_call_for_a_normal_update():
    result, llm = await _guard(DetailReview(action="split", text="x"), new=OLD + "已有 65 人报名。")
    llm.call.assert_not_awaited()
    assert len(result.updates) == 1


@pytest.mark.asyncio
async def test_the_update_stands_when_the_check_cannot_help():
    for verdict in (RuntimeError("down"), "not json", DetailReview(action="merge", text=" ")):
        result, _ = await _guard(verdict)
        assert [u.text for u in result.updates] == [OTHER] and not result.creates
    full = [_CreateAction(text="a", source_fact_ids=["f"])]
    result, _ = await _guard(DetailReview(action="split", text="x"), free_slots=1, creates=full)
    assert len(result.updates) == 1 and len(result.creates) == 1


@pytest.mark.asyncio
async def test_a_provider_pause_reaches_the_job():
    with pytest.raises(ProviderRateLimitResetError):
        await _guard(ProviderRateLimitResetError(datetime.now(timezone.utc)))


def test_switch(monkeypatch):
    assert detail_guard.enabled()
    monkeypatch.setenv(detail_guard.ENV_SWITCH, "false")
    assert not detail_guard.enabled()
    assert consolidator.detail_guard is detail_guard
