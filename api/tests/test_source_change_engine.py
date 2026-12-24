"""Source changes through the engine: the consolidation batch that rewrites an outdated observation, and the
on-demand mental model refresh. Real database, scripted model answers. All texts are fictional.
"""

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest

from evolving_profile_api.engine import mental_model_freshness as mmf
from evolving_profile_api.engine.consolidation import consolidator as cons
from evolving_profile_api.engine.consolidation import outdated_observations as oo
from evolving_profile_api.engine.memories import lifecycle
from evolving_profile_api.engine.memories.supersession_store import apply_supersession
from evolving_profile_api.engine.task_backend import fq_table

from .test_mental_model_retractions import _create_page, _ensure_bank, _fact, _insert_memory, patch_reflect  # noqa: F401
from .test_mental_model_retractions import _patch_op_calls, _remove_first_block_of
from .test_supersession_db import T0, _insert


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(lifecycle, "supersession_enabled", lambda: True)
    monkeypatch.setenv(mmf.ENV_POLICY, "on_demand")
    monkeypatch.setenv(oo.ENV_SWITCH, "1")


async def _supersede(conn, bank, old, new):
    result = await apply_supersession(
        conn, fq_table, bank_id=bank, old_id=str(old), new_id=str(new), new_known_at=T0 + timedelta(days=1),
        reason="r", basis="b", decided_by="test", batch_id="b1",
    )  # fmt: skip
    assert result.applied


@pytest.mark.asyncio
@pytest.mark.parametrize("answers", [True, False])
async def test_consolidation_rewrites_the_observation_a_replaced_fact_was_in(
    memory, request_context, on, monkeypatch, answers
):
    bank = f"test-outdated-{uuid.uuid4().hex[:8]}"
    await _ensure_bank(memory, bank, request_context)
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        old = await _insert(conn, bank, "The depot opens at eight")
        kept = await _insert(conn, bank, "The depot has two gates")
        new = await _insert(conn, bank, "The depot opens at nine")
        obs = await _insert(
            conn, bank, "The depot opens at eight and has two gates", fact_type="observation", sources=[old, kept]
        )
        await conn.execute(f"UPDATE {fq_table('memory_units')} SET consolidated_at = now() WHERE bank_id = $1", bank)
        await _supersede(conn, bank, old, new)

    prompts, batches = [], []

    async def nothing_related(**kwargs):
        return SimpleNamespace(results=[], source_facts=None)

    async def scripted(*, memories, union_observations, outdated, **kwargs):
        codes = {str(m["id"]): "f1" for m in memories}, {str(o.id): "o1" for o in union_observations}
        batches.append(list(codes[0]))
        prompts.append(oo.prompt_note(outdated, *codes))
        update = cons._UpdateAction(
            text="The depot opens at nine and has two gates", observation_id=obs, source_fact_ids=[new]
        )
        return cons._BatchLLMResult(updates=[update] if answers else [])

    monkeypatch.setattr(cons, "_find_related_observations", nothing_related)
    monkeypatch.setattr(cons, "_consolidate_batch_with_llm", scripted)
    await memory.run_consolidation(bank, request_context=request_context)
    assert batches == [[new]]  # only the replacement came back, not the other source
    assert 'rested on: "The depot opens at eight" -> replaced by [f1]' in prompts[0]

    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT * FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(obs))
    meta = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else row["metadata"]
    if answers:
        assert row["text"].startswith("The depot opens at nine")
        assert {str(s) for s in row["source_memory_ids"]} == {kept, new}
        assert "ep_needs_review" not in meta and meta["ep_sources_replaced_at"]
    else:
        assert meta["ep_needs_review"] == "true"  # readers stay warned
    # and nothing is paid for twice
    await memory.run_consolidation(bank, request_context=request_context)
    assert len(batches) == 1
    await memory.delete_bank(bank, request_context=request_context)


async def _page_on_replaced_fact(memory, request_context):
    bank = f"test-ondemand-{uuid.uuid4().hex[:8]}"
    await _ensure_bank(memory, bank, request_context)
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        old = await _insert(conn, bank, "Autocommit is disabled.")
        new = await _insert(conn, bank, "Autocommit is enabled.")
        live = await _insert(conn, bank, "Tests run on every push.")
        await conn.execute(f"UPDATE {fq_table('memory_units')} SET consolidated_at = now() WHERE bank_id = $1", bank)
        based_on = {"world": [_fact(str(old), "Autocommit is disabled.", "world"), _fact(str(live), "Tests.", "world")]}
        page = await _create_page(memory, conn, bank, request_context, based_on=based_on)
        await _supersede(conn, bank, old, new)
    return bank, page, str(old), str(live)


@pytest.mark.asyncio
async def test_page_warns_then_is_corrected(memory, request_context, on, monkeypatch, patch_reflect):  # noqa: F811
    bank, page, old, live = await _page_on_replaced_fact(memory, request_context)
    before = await memory.get_mental_model(bank, page, request_context=request_context)
    assert before["is_stale"] is True and "来源已变" in before["freshness"]["notice"]
    listed = await memory.list_mental_models(bank, with_staleness=True, request_context=request_context)
    assert listed.items[0]["is_stale"] is True

    patch_reflect(memory, text="", facts=[])
    correction = {**_remove_first_block_of("conventions"), "op": "replace_block", "text": "Autocommit is enabled."}
    calls = _patch_op_calls(monkeypatch, memory, retraction_ops=[correction], delta_ops=[])
    await memory.refresh_mental_model(bank, page, request_context=request_context)
    assert [c["kind"] for c in calls] == ["retraction"]
    assert "[REPLACED BY: Autocommit is enabled.]" in json.dumps(calls[0], ensure_ascii=False, default=str)

    after = await memory.get_mental_model(bank, page, request_context=request_context)
    assert [f["id"] for f in after["reflect_response"]["based_on"]["world"]] == [live]
    assert after["is_stale"] is False and after["freshness"]["notice"] is None
    await memory.delete_bank(bank, request_context=request_context)


@pytest.mark.asyncio
async def test_new_memories_alone_no_longer_make_a_page_stale(memory, request_context, on, monkeypatch):
    bank = f"test-ondemand-{uuid.uuid4().hex[:8]}"
    await _ensure_bank(memory, bank, request_context)
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        live = await _insert_memory(memory, conn, bank, "Tests run on every push.")
        page = await _create_page(memory, conn, bank, request_context, based_on={"world": [_fact(str(live), "t")]})
        await _insert_memory(memory, conn, bank, "The cat sleeps on the windowsill.")
        assert await memory.mental_model_refresh_due(conn, bank, {"id": page}) is False
        row = await conn.fetchrow(f"SELECT * FROM {fq_table('mental_models')} WHERE id = $1", page)
        assert await memory.compute_mental_model_is_stale(conn, bank, row) is True
        monkeypatch.delenv(mmf.ENV_POLICY)
        assert await memory.mental_model_refresh_due(conn, bank, row) is True  # the original rule
    await memory.delete_bank(bank, request_context=request_context)


@pytest.mark.asyncio
async def test_queued_automatic_refresh_that_is_no_longer_due_costs_nothing(memory, request_context, on, monkeypatch):
    bank, page, *_ = await _page_on_replaced_fact(memory, request_context)
    ran = []

    async def refresh(**kwargs):
        ran.append(kwargs["mental_model_id"])
        raise RuntimeError("stop here")

    monkeypatch.setattr(memory, "refresh_mental_model", refresh)
    task = {"bank_id": bank, "mental_model_id": page, "operation_id": None}
    await memory._handle_refresh_mental_model({**task, "_automatic": True})  # changed, but unread and recent
    assert ran == []
    with pytest.raises(RuntimeError):
        await memory._handle_refresh_mental_model(task)  # somebody asked: always runs
    assert ran == [page]
    await memory.delete_bank(bank, request_context=request_context)
