"""mental_model_history keeps one full based_on per model; older versions are differences that read back exactly."""

import json
import random
import uuid

import pytest

from evolving_profile_api.engine.mental_model_history import as_difference, full_content, restore_contents


def _fact(i, text=None):
    return {"id": f"fact-{i}", "text": text or f"虚构事实 {i}" * 8, "type": "world", "context": None}


def _chain(versions):
    """Rows as the engine leaves them after storing ``versions`` (oldest first). Newest first, like the query."""
    rows = []
    for number, based_on in enumerate(versions, start=1):
        content = full_content(f"v{number}", {"based_on": based_on, "trace": {"n": number}})
        if rows:
            difference = as_difference(json.dumps(rows[0][1]), based_on, number)
            if difference is not None:
                rows[0] = (rows[0][0], json.loads(json.dumps(difference)))
        rows.insert(0, (number, json.loads(json.dumps(content))))
    return rows


def test_every_version_reads_back_exactly_and_only_the_newest_is_full():
    rng = random.Random(7)
    facts = [_fact(i) for i in range(200)]
    versions = []
    for _ in range(12):
        for _ in range(5):
            facts.insert(rng.randrange(len(facts)), _fact(rng.randrange(10_000, 99_999)))  # added in the middle
        facts.pop(rng.randrange(len(facts)))  # removed
        at = rng.randrange(len(facts))
        facts[at] = {**facts[at], "text": "改写后的虚构事实"}  # same id, other text
        a, b = rng.sample(range(len(facts)), 2)
        facts[a], facts[b] = facts[b], facts[a]  # reordered
        versions.append({"world": list(facts), "observation": [_fact(1), _fact(1)], "directives": []})
    rows = _chain(versions)
    assert ["based_on" in r[1]["previous_reflect_response"] for r in rows] == [True] + [False] * 11
    restored = restore_contents(rows)
    assert [c["previous_reflect_response"]["based_on"] for c in restored] == versions[::-1]
    assert [c["previous_content"] for c in restored] == [f"v{n}" for n in range(12, 0, -1)]
    assert restored[-1]["previous_reflect_response"]["trace"] == {"n": 1}
    assert len(json.dumps([r[1] for r in rows[1:]])) < 0.25 * len(json.dumps(versions[:-1]))
    # trimming the oldest rows leaves the rest readable
    assert [c["previous_reflect_response"]["based_on"] for c in restore_contents(rows[:4])] == versions[::-1][:4]


def test_old_full_rows_are_read_as_they_are_and_never_rewritten():
    legacy = {"previous_content": "old", "previous_reflect_response": {"based_on": {"world": [_fact(1), _fact(2)]}}}
    assert as_difference(legacy, {"world": [_fact(1), _fact(2), _fact(3)]}, 9) is None
    assert restore_contents([(2, json.dumps(legacy)), (1, legacy)]) == [legacy, legacy]
    empty = {"previous_content": "x", "previous_reflect_response": None}
    assert restore_contents([(1, empty), (0, None)]) == [empty, {}]


def test_a_missing_or_mismatched_base_loses_only_based_on(caplog):
    rows = _chain([{"world": [_fact(i) for i in range(20)]}, {"world": [_fact(i) for i in range(21)]}])
    for broken in (rows[1:], [(rows[0][0], {"previous_reflect_response": {"based_on": {"world": []}}}), rows[1]]):
        caplog.clear()
        last = restore_contents(broken)[-1]
        assert last["previous_content"] == "v1"
        assert last["previous_reflect_response"] == {"trace": {"n": 1}}
        assert "cannot be restored" in caplog.text


def test_unrelated_versions_and_odd_shapes_stay_full():
    content = full_content("v1", {"based_on": {"world": [_fact(1)]}})
    assert as_difference(content, {"world": [_fact(2)]}, 2) is None  # nothing shared, nothing saved
    assert as_difference(content, None, 2) is None
    odd = full_content("v1", {"based_on": {"world": ["not-a-fact"] * 9}})
    assert as_difference(odd, {"world": ["not-a-fact"] * 9}, 2) is None


@pytest.mark.asyncio
@pytest.mark.memory_backend_incompatible
async def test_refreshes_store_differences_and_history_reads_in_full(memory, request_context, monkeypatch):
    from evolving_profile_api.config import clear_config_cache

    monkeypatch.setenv("EVOLVING_PROFILE_API_MENTAL_MODEL_HISTORY_MAX_ENTRIES", "4")
    clear_config_cache()
    bank_id = f"test-mm-history-delta-{uuid.uuid4().hex[:8]}"
    await memory.get_bank_profile(bank_id, request_context=request_context)
    try:
        mm = await memory.create_mental_model(
            bank_id=bank_id, name="Test", source_query="?", content="v0", request_context=request_context
        )
        legacy = {"previous_content": "legacy\n", "previous_reflect_response": {"based_on": {"world": [_fact(0)]}}}
        async with memory._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO mental_model_history (mental_model_id, bank_id, content) VALUES ($1, $2, $3::jsonb)",
                mm["id"], bank_id, json.dumps(legacy),
            )
        versions = [{"world": [_fact(i) for i in range(30 + n)], "observation": []} for n in range(5)]

        async def refresh(n):
            await memory.update_mental_model(
                bank_id=bank_id, mental_model_id=mm["id"], content=f"v{n + 1}",
                reflect_response={"text": "t", "based_on": versions[n]}, request_context=request_context,
            )

        async def stored():
            async with memory._pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT content FROM mental_model_history WHERE bank_id = $1 ORDER BY changed_at DESC, id DESC", bank_id
                )
            return [json.loads(r["content"]) if isinstance(r["content"], str) else r["content"] for r in rows]

        async def read():
            history = await memory.get_mental_model_history(bank_id, mm["id"], request_context=request_context)
            return [(h["previous_reflect_response"] or {}).get("based_on") for h in history]

        for n in range(3):
            await refresh(n)
        assert await read() == [versions[1], versions[0], None, legacy["previous_reflect_response"]["based_on"]]
        assert (await stored())[3] == legacy  # the old row was not converted

        for n in (3, 4):
            await refresh(n)
        assert await read() == [versions[3], versions[2], versions[1], versions[0]]
        kinds = [set(c["previous_reflect_response"]) for c in await stored()]
        assert kinds == [{"based_on"}, {"based_on_delta"}, {"based_on_delta"}, {"based_on_delta"}]
    finally:
        await memory.delete_bank(bank_id, request_context=request_context)
        clear_config_cache()
