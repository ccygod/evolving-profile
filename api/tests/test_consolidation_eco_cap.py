"""EP 7.0 M2 E8: a single memory that overruns the eco-mode output cap gets one retry at the
configured cap instead of being stamped ``consolidation_failed_at`` for good."""

from types import SimpleNamespace

import pytest

from evolving_profile_api.engine import daily_token_budget as budget
from evolving_profile_api.engine.consolidation.consolidator import _consolidate_batch_with_llm
from evolving_profile_api.engine.llm_interface import OutputTooLongError


def _config(max_attempts=1):
    return SimpleNamespace(
        observations_mission=None,
        llm_output_language=None,
        llm_supports_max_items=True,
        consolidation_max_attempts=max_attempts,
        consolidation_llm_max_retries=0,
        consolidation_max_completion_tokens=4096,
        llm_strict_schema_consolidation=True,
        llm_temperature_consolidation=0.0,
        max_observations_per_scope=-1,
        observation_scope_limits=[],
        consolidation_dedup_threshold=1.0,
    )


def _llm(caps):
    async def call(**kwargs):
        caps.append(kwargs.get("max_completion_tokens"))
        if kwargs.get("max_completion_tokens") == 1536:
            raise OutputTooLongError("finish_reason=length")
        return kwargs["response_format"].model_validate({"creates": [], "updates": [], "deletes": []})

    return SimpleNamespace(call=call)


@pytest.mark.asyncio
async def test_single_memory_retries_once_without_eco_clamp():
    token = budget.set_eco_mode_active(True)
    try:
        caps: list = []
        result = await _consolidate_batch_with_llm(_llm(caps), [{"id": "fact-a", "text": "示例事实"}], [], {}, _config())
    finally:
        budget.reset_eco_mode_active(token)
    assert not result.failed
    assert caps == [1536, 4096]  # the extra attempt does not use up the single configured one


@pytest.mark.asyncio
async def test_multi_memory_batch_still_bisects_and_no_eco_is_unchanged():
    token = budget.set_eco_mode_active(True)
    try:
        caps: list = []
        result = await _consolidate_batch_with_llm(
            _llm(caps), [{"id": "fact-a", "text": "甲"}, {"id": "fact-b", "text": "乙"}], [], {}, _config()
        )
    finally:
        budget.reset_eco_mode_active(token)
    assert result.failed and caps == [1536]  # the caller bisects; no unclamped spend on a batch

    caps2: list = []
    result2 = await _consolidate_batch_with_llm(_llm(caps2), [{"id": "fact-a", "text": "示例事实"}], [], {}, _config())
    assert not result2.failed and caps2 == [4096]
