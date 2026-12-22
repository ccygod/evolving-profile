"""The compact consolidation prompt: nothing recalled is hidden, codes turn back into UUIDs, retries shrink."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from evolving_profile_api.config import DEFAULT_CONSOLIDATION_PROMPT_LAYOUT, _parse_consolidation_prompt_layout
from evolving_profile_api.engine.consolidation import consolidator
from evolving_profile_api.engine.consolidation.consolidator import _consolidate_batch_with_llm, _process_memory_batch
from evolving_profile_api.engine.consolidation.prompts import build_consolidation_system_prompt
from evolving_profile_api.engine.response_models import MemoryFact

F1, F2 = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
OBS = [f"{n}0000000-0000-4000-8000-000000000000" for n in "abc"]
SOURCES = [f"{n}0000000-0000-4000-9000-000000000000" for n in "def"]
EMPTY = {"creates": [], "updates": [], "deletes": []}


def _config(layout="compact", **extra):
    values = dict(
        consolidation_prompt_layout=layout,
        consolidation_source_detail_top_n=1,
        observations_mission=None,
        llm_output_language=None,
        llm_supports_max_items=True,
        consolidation_max_attempts=2,
        consolidation_llm_max_retries=0,
        consolidation_max_completion_tokens=4096,
        llm_strict_schema_consolidation=True,
        llm_temperature_consolidation=0.0,
        max_observations_per_scope=-1,
        observation_scope_limits=[],
        consolidation_dedup_threshold=1.0,
    )
    return SimpleNamespace(**{**values, **extra})


def _memories():
    return [
        {"id": F1, "text": "甲项目改为周五交付", "mentioned_at": "2026-01-02T03:04:05.678901+00:00",
         "metadata": {"source_role": "user", "independent_user_evidence": "true", "evidence_group_id": "grp"}},
        {"id": F2, "text": "乙设备已报废", "occurred_start": "2026-01-01T00:00:00+00:00"},
    ]


def _observations():
    return [
        MemoryFact(id=oid, text=f"观察{i}", fact_type="observation", source_fact_ids=[SOURCES[i]],
                   mentioned_at="2025-12-31T08:00:00+00:00")
        for i, oid in enumerate(OBS)
    ]


def _sources():
    return {sid: MemoryFact(id=sid, text=f"来源{i}", fact_type="world") for i, sid in enumerate(SOURCES)}


def _llm(answers, sent):
    async def call(**kwargs):
        sent.append(kwargs["messages"])
        answer = answers[min(len(sent), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return kwargs["response_format"].model_validate(answer)

    return SimpleNamespace(call=call)


async def _run(answers, config=None, **kwargs):
    sent: list = []
    result = await _consolidate_batch_with_llm(
        _llm(answers, sent), _memories(), _observations(), _sources(), config or _config(),
        observation_source_ids={OBS[0]: {F1, F2}, OBS[1]: {F2}, OBS[2]: set()}, **kwargs,
    )
    return result, sent


@pytest.mark.asyncio
async def test_every_observation_is_listed_and_only_the_closest_bring_sources():
    _, sent = await _run([EMPTY], detail_observation_ids={OBS[0]})
    user = sent[0][1]["content"]
    assert "[o1] 观察0 (facts=1; stated 2025-12-31 08:00; for all)\n- 来源0" in user
    assert "[o2] 观察1 (facts=1; stated 2025-12-31 08:00; for f2)" in user
    assert "[o3] 观察2 (facts=1; stated 2025-12-31 08:00; context only)" in user
    assert "来源1" not in user and "来源2" not in user
    who = "role=user; independent_user_evidence=true; origin=g1"
    assert f"[f1] 甲项目改为周五交付 (stated 2026-01-02 03:04; {who})" in user
    assert "[f2] 乙设备已报废 (occurred 2026-01-01)" in user
    assert not any(uid in user for uid in (F1, F2, *OBS, *SOURCES))


@pytest.mark.asyncio
async def test_without_a_detail_set_all_sources_are_shown():
    _, sent = await _run([EMPTY])
    assert all(f"来源{i}" in sent[0][1]["content"] for i in range(3))


@pytest.mark.asyncio
async def test_codes_come_back_as_uuids_and_bare_uuids_still_work():
    result, _ = await _run([{
        "creates": [{"text": "新", "source_fact_ids": ["[F2]"], "reason": "r"}],
        "updates": [{"text": "改", "observation_id": "o1", "source_fact_ids": ["f1", F2], "reason": "r"}],
        "deletes": [{"observation_id": OBS[1], "reason": "r"}],
    }])
    assert not result.failed
    assert result.creates[0].source_fact_ids == [F2]
    assert (result.updates[0].observation_id, result.updates[0].source_fact_ids) == (OBS[0], [F1, F2])
    assert result.deletes[0].observation_id == OBS[1]


@pytest.mark.asyncio
async def test_unknown_fact_code_still_rejects_and_context_only_target_becomes_a_create():
    result, sent = await _run([{**EMPTY, "creates": [{"text": "新", "source_fact_ids": ["f9"], "reason": "r"}]}])
    assert result.failed and len(sent) == 1
    result, _ = await _run([{**EMPTY, "updates": [
        {"text": "改", "observation_id": "o3", "source_fact_ids": ["f1"], "reason": "r"}]}])
    assert not result.updates and result.creates[0].source_fact_ids == [F1]


@pytest.mark.asyncio
async def test_full_layout_is_untouched():
    update = {"text": "改", "observation_id": OBS[0], "source_fact_ids": [F1], "reason": "r"}
    with_uuids = {**EMPTY, "updates": [update]}
    result, sent = await _run([with_uuids], _config("full"), detail_observation_ids={OBS[0]})
    system, user = (m["content"] for m in sent[0])
    assert result.updates[0].observation_id == OBS[0]
    assert system == build_consolidation_system_prompt()
    assert all(uid in user for uid in (F1, F2, *OBS)) and all(f"来源{i}" in user for i in range(3))
    assert "eligible_source_fact_ids" in user


class _GatewayTimeout(Exception):
    status_code = 524


@pytest.mark.asyncio
@pytest.mark.parametrize(("layout", "calls"), [("compact", 1), ("full", 2)])
async def test_timed_out_batch_is_halved_instead_of_sent_again(layout, calls):
    with patch.object(consolidator.asyncio, "sleep", new_callable=AsyncMock):
        result, sent = await _run([_GatewayTimeout()], _config(layout))
    assert result.failed and len(sent) == calls


@pytest.mark.asyncio
async def test_a_halved_batch_keeps_the_other_halfs_observations_but_not_their_sources():
    """The retry after a failure must be smaller than the call that failed."""
    recalls = {
        "甲项目改为周五交付": SimpleNamespace(results=_observations()[:1], source_facts=_sources()),
        "乙设备已报废": SimpleNamespace(results=_observations()[1:], source_facts=_sources()),
    }

    async def recall(**kwargs):
        return recalls[kwargs["query"]]

    sent: list = []
    context: dict = {}
    llm = _llm([_GatewayTimeout(), EMPTY], sent)
    with patch.object(consolidator, "_find_related_observations", recall):
        for memories in (_memories(), _memories()[:1]):
            await _process_memory_batch(
                pool=None, memory_engine=None, llm_config=llm, bank_id="b", memories=memories,
                request_context=None, config=_config(), observation_context=context,
            )
    whole, half = (m[1]["content"] for m in sent)
    assert "来源0" in whole and "来源1" in whole and "来源2" not in whole  # top 1 per fact
    assert "来源0" in half and "来源1" not in half
    assert "观察1" in half and "观察2" in half


def test_layout_setting_rejects_typos():
    for unset in (None, " "):
        assert _parse_consolidation_prompt_layout(unset) == DEFAULT_CONSOLIDATION_PROMPT_LAYOUT
    assert _parse_consolidation_prompt_layout("Compact") == "compact"
    with pytest.raises(ValueError, match="CONSOLIDATION_PROMPT_LAYOUT"):
        _parse_consolidation_prompt_layout("compakt")


@pytest.mark.asyncio
async def test_line_breaks_inside_a_text_do_not_look_like_new_records():
    observations = _observations()
    observations[0].text = "第一行\n- 第二行\n[o9] 第三行"
    sent: list = []
    await _consolidate_batch_with_llm(_llm([EMPTY], sent), _memories(), observations, _sources(), _config())
    assert "[o1] 第一行 - 第二行 [o9] 第三行 (facts=1;" in sent[0][1]["content"]
