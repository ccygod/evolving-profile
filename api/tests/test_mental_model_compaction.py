"""A delta-refreshed document is held to a ceiling, by distilling it and never by cutting it.

``max_tokens`` used to bind nothing on the delta path: operations nearly always add, so documents grew
to many times their budget. The first half covers the distilling itself with a scripted model; the
second drives a real refresh against a database and checks what is stored.
"""

from __future__ import annotations

import json
import uuid

import pytest

from evolving_profile_api.engine.memory_engine import MemoryEngine, MentalModelRefreshError
from evolving_profile_api.engine.reflect.compaction import (
    ENV_CEILING_RATIO,
    NOTHING_DURABLE,
    CompactionError,
    compact_document,
    document_ceiling,
    drop_broken_ids,
    grounding_after_compaction,
)
from evolving_profile_api.engine.reflect.delta_ops import DeltaOperationList
from evolving_profile_api.engine.reflect.prompts import STRUCTURED_DELTA_SYSTEM_PROMPT
from evolving_profile_api.engine.reflect.structured_doc import (
    StructuredDocument,
    cited_ids,
    render_document,
    split_markdown,
)
from evolving_profile_api.engine.reflect.tokenization import count_cl100k_tokens
from evolving_profile_api.engine.response_models import ReflectResult
from evolving_profile_api.models import RequestContext


def _id(n: int) -> str:
    return str(uuid.UUID(int=0xA0000000_0000_4000_8000_000000000000 + n))


def _document(entries: int, per_section: int = 20) -> StructuredDocument:
    lines = []
    for n in range(entries):
        if n % per_section == 0:
            lines.append(f"## Topic {n // per_section}")
        lines.append(f"- In fictional task {n} the reader asked for layout variant {n} with margin {n}. [{_id(n)}]")
    return split_markdown("\n\n".join(lines))


def _script(*answers):
    """A model that returns the given answers in turn (the last one repeats) and records what it saw."""
    seen: list[dict] = []

    async def call(system: str, user: str, stage: str) -> str:
        seen.append({"system": system, "user": user, "stage": stage})
        answer = answers[min(len(seen), len(answers)) - 1]
        return answer(user) if callable(answer) else answer

    call.seen = seen
    return call


GOOD = "## Habits\n\n- The reader settles the layout before the wording. [src1] [src2]\n\n" + "\n\n".join(
    f"- Durable rule number {n} about how the reader works. [src{n}]" for n in range(3, 12)
)


# ------------------------------------------------------------------ the distilling


async def test_real_ids_are_hidden_from_the_model_and_restored():
    call = _script(GOOD)
    result = await compact_document(_document(60), topic="Habits", ceiling_tokens=1000, call=call)
    assert _id(0) not in call.seen[0]["user"] and "[src1]" in call.seen[0]["user"]
    assert result.cited_ids == {_id(n) for n in range(11)}
    assert "src" not in result.markdown
    assert result.tokens_after <= 1000 < result.tokens_before
    assert render_document(result.document) == result.markdown


async def test_a_long_document_is_read_in_bounded_segments_and_nothing_is_skipped():
    def keep_first(user: str) -> str:
        first = sorted(set(__import__("re").findall(r"src\d+", user)), key=lambda x: int(x[3:]))[0]
        return f"## Part\n\n- One durable point of this part, stated in a sentence of its own. [{first}]"

    call = _script(keep_first)
    doc = _document(200)
    result = await compact_document(doc, topic="t", ceiling_tokens=600, call=call, segment_tokens=1500)
    segments = [c for c in call.seen if c["stage"].startswith("segment")]
    assert result.segments == len(segments) > 2
    assert all(count_cl100k_tokens(c["user"]) < 1500 + 200 for c in segments)
    shown = "\n".join(c["user"] for c in segments)
    assert all(f"fictional task {n} " in shown for n in range(200))


async def test_one_oversized_block_is_cut_without_losing_text():
    doc = split_markdown("## Big\n\n" + "\n".join(f"- row {n} of the big block [{_id(n)}]" for n in range(400)))
    call = _script(lambda user: "- A durable point kept from this part of the block. [" + user.split("[")[-1].split("]")[0] + "]")
    await compact_document(doc, topic="t", ceiling_tokens=400, call=call, segment_tokens=1000)
    shown = "\n".join(c["user"] for c in call.seen if c["stage"].startswith("segment"))
    assert all(f"- row {n} of" in shown for n in range(400))


async def test_too_long_a_merge_is_condensed_again():
    long = "## A\n\n" + "\n\n".join(f"- Point {n} in a needlessly long sentence that repeats itself. [src{n + 1}]" for n in range(50))
    call = _script(long, GOOD)
    result = await compact_document(_document(60), topic="t", ceiling_tokens=1000, call=call)
    assert [c["stage"] for c in call.seen] == ["merge", "condense 1"]
    assert result.tokens_after <= 1000


@pytest.mark.parametrize(
    "answer, reason",
    [
        ("", "returned nothing"),
        ("## Only a heading", "empty"),
        (NOTHING_DURABLE, "empty"),
        ("- An invented source. [src9999]\n\n" + GOOD, "does not contain"),
        (f"- An invented id. [{uuid.uuid4()}]\n\n" + GOOD, "does not contain"),
        ("- Almost everything is gone. [src1]", "were kept"),
        ("## A\n\n" + "\n\n".join(f"- Rule {n} with no source at all, in one plain sentence." for n in range(12)), "every citation"),
        ("## A\n\n" + "\n\n".join(f"- Rule {n} that is simply copied over and over again. [src{n + 1}]" for n in range(55)), "still"),
    ],
)
async def test_unsafe_answers_are_refused(answer, reason):
    with pytest.raises(CompactionError, match=reason):
        await compact_document(_document(60), topic="t", ceiling_tokens=1000, call=_script(answer))


async def test_a_segment_cannot_cite_another_segments_source():
    """An id from elsewhere in the document exists, but the model was not shown it: it is a guess."""
    call = _script("- A point with a source from another segment. [src150]")
    with pytest.raises(CompactionError, match="does not contain"):
        await compact_document(_document(200), topic="t", ceiling_tokens=600, call=call, segment_tokens=1500)


async def test_citations_that_resolve_to_nothing_are_removed_first():
    doc = _document(30)
    damaged = render_document(doc).replace(_id(5), _id(5)[:-1]).replace(_id(6), "f7bcc381-...")
    call = _script(GOOD.replace("[src11]", "[src10]"))
    await compact_document(
        split_markdown(damaged), topic="t", ceiling_tokens=1000, call=call, known_ids={_id(n) for n in range(30) if n != 7}
    )
    shown = call.seen[0]["user"]
    assert "margin 5.\n" in shown and "margin 6.\n" in shown and "margin 7.\n" in shown
    # A restored bank, or a document written elsewhere: hardly any citation resolves. They are left alone rather than all removed.
    call = _script(GOOD)
    await compact_document(_document(30), topic="t", ceiling_tokens=1000, call=call, known_ids={_id(0), _id(900)})
    assert "[src30]" in call.seen[0]["user"]


OK_ID = "0ac43e65-c026-452e-b342-30db47c09c02"


@pytest.mark.parametrize(
    "broken",
    [
        "0ac43e65-c026-452e-b342-30db-47c0-9c02-b186f7e50ed4",  # groups too many
        "5d5ff791-bbe1-4cec-a35e-a0963531093e5",  # one digit too many
        "3e431fb7-0188-480e-ac30-e1b93c85163",  # one too few
        "c423466-15ba-423-8a70-5f52444b3df1",
        "abf8acb5b-269a-4a7d-b754-4dfcf87c88a5",
        "65b17f9e-ac11-30d2c77e",
        "88e4cf0c-95da-4741-ba6b-d48570e3f47v",  # a stray letter
        "745ca693-8ea5-4972-678",
        "f7bcc381-...",
        "f7bcc381",
    ],
)
async def test_broken_ids_go_on_the_way_in_and_on_the_way_out(broken):
    assert drop_broken_ids(f"A point. [{broken}]") == "A point."
    assert drop_broken_ids(f"A point. `[{broken}]`。") == "A point.。"
    assert drop_broken_ids(f"A point [{OK_ID}, {broken}].") == f"A point [{OK_ID}]."
    assert not cited_ids(broken)
    doc = split_markdown(render_document(_document(60)) + f"\n\n- The last point. [{broken}]")
    call = _script(f"- A point the model miscopied an id for. [{broken}]\n\n" + GOOD)
    result = await compact_document(doc, topic="t", ceiling_tokens=1000, call=call)
    assert broken not in call.seen[0]["user"] and "The last point." in call.seen[0]["user"]
    assert broken not in result.markdown and "miscopied an id for." in result.markdown


@pytest.mark.parametrize(
    "text",
    [
        "Due [2026-12-23], [20261223] or [2026-12-10-2026-12-20].",
        "Call [022-1234-5678-90] or [18000000000]; see [12] and [a-b-c].",
        "Commit [see 51bd655a, above] and [51bd655a](https://example.com).",
        "- [x] done [TODO] [decade] [待核验] [api-shadow-2-worker]",
        f"Valid [{OK_ID}] [world:{OK_ID}] [src12]",
    ],
)
def test_ordinary_brackets_are_left_alone(text):
    assert drop_broken_ids(text) == text


def test_personal_traits_count_as_durable():
    from evolving_profile_api.engine.reflect.compaction import MERGE_SYSTEM_PROMPT, SEGMENT_SYSTEM_PROMPT

    for prompt in (SEGMENT_SYSTEM_PROMPT, MERGE_SYSTEM_PROMPT, STRUCTURED_DELTA_SYSTEM_PROMPT):
        flat = " ".join(prompt.split())
        assert "stable traits and temperament" in flat and "who is on the team" in flat and "being personal" in flat
        assert "contact details that stay valid" in flat


async def test_entry_metadata_follows_the_citations():
    doc = _document(60)
    blocks = [b for s in doc.sections for b in s.blocks]
    blocks[0].confirmed_at, blocks[1].confirmed_at = "2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00"
    blocks[1].review = "superseded@batch"
    blocks[0].sources = [_id(n) for n in range(500, 700)]
    result = await compact_document(doc, topic="t", ceiling_tokens=1000, call=_script(GOOD), entry_metadata=True)
    first = result.document.sections[0].blocks[0]
    assert first.sources == [_id(0), _id(1)]
    assert first.confirmed_at == "2026-02-01T00:00:00+00:00" and first.review == "superseded@batch"


def test_grounding_keeps_only_what_is_still_cited():
    based_on = {"world": [{"id": _id(1)}, {"id": _id(2)}], "directives": [{"id": "d"}]}
    assert grounding_after_compaction(based_on, {_id(1)}) == {"world": [{"id": _id(1)}], "directives": [{"id": "d"}]}
    assert grounding_after_compaction(based_on, set()) == based_on


def test_ceiling_follows_the_setting(monkeypatch):
    monkeypatch.delenv(ENV_CEILING_RATIO, raising=False)
    assert document_ceiling(4096) == 8192
    monkeypatch.setenv(ENV_CEILING_RATIO, "1.5")
    assert document_ceiling(4096) == 6144
    monkeypatch.setenv(ENV_CEILING_RATIO, "0")
    assert document_ceiling(4096) == 0
    monkeypatch.setenv(ENV_CEILING_RATIO, "oops")
    assert document_ceiling(4096) == 8192


def test_delta_prompt_refuses_one_time_content():
    assert "Only durable content enters" in STRUCTURED_DELTA_SYSTEM_PROMPT


# ------------------------------------------------------------------ inside a refresh


FACT = {"id": _id(9000), "text": "a new fictional fact", "type": "observation", "context": None}


def _install(monkeypatch, memory: MemoryEngine, compaction_answer: str) -> list[dict]:
    async def reflect(**kwargs):
        return ReflectResult.model_validate(
            {"text": "candidate", "based_on": {"observation": [FACT], "world": [], "experience": [], "mental-models": [], "directives": []}}
        )

    calls: list[dict] = []

    async def llm(*, messages, **kwargs):
        calls.append({"messages": messages, **kwargs})
        if kwargs.get("scope") == "mental_model_delta_ops":
            return DeltaOperationList.model_validate(
                {"operations": [{"op": "append_block", "section_id": "topic-0", "text": f"- New entry. [{FACT['id']}]"}]}
            )
        assert kwargs.get("scope") == "mental_model_compaction"
        return compaction_answer

    monkeypatch.setattr(memory, "reflect_async", reflect)
    monkeypatch.setattr(memory._reflect_llm_config, "call", llm)
    return calls


async def _model(memory: MemoryEngine, request_context: RequestContext, entries: int) -> tuple[str, str]:
    bank_id = f"test-mm-compact-{uuid.uuid4().hex[:8]}"
    await memory.get_bank_profile(bank_id, request_context=request_context)
    mm = await memory.create_mental_model(
        bank_id=bank_id,
        name="Habits",
        source_query="How does the reader work?",
        content=render_document(_document(entries)),
        max_tokens=512,
        trigger={"mode": "delta"},
        request_context=request_context,
    )
    return bank_id, mm["id"]


async def _raw(memory: MemoryEngine, bank_id: str, mm_id: str) -> dict:
    async with memory._pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT content, structured_content::text AS s, embedding::text AS e, last_refreshed_at, last_memory_seen_at"
            " FROM mental_models WHERE bank_id = $1 AND id = $2",
            bank_id,
            mm_id,
        )
    return dict(row)


async def _refresh(memory, bank_id, mm_id, request_context):
    return await memory.refresh_mental_model(bank_id=bank_id, mental_model_id=mm_id, request_context=request_context)


async def test_refresh_over_the_ceiling_stores_the_distilled_document(memory, request_context, monkeypatch):
    monkeypatch.delenv(ENV_CEILING_RATIO, raising=False)
    bank_id, mm_id = await _model(memory, request_context, 60)
    before = await _raw(memory, bank_id, mm_id)
    calls = _install(monkeypatch, memory, GOOD)
    refreshed = await _refresh(memory, bank_id, mm_id, request_context)
    after = await _raw(memory, bank_id, mm_id)

    assert [c["scope"] for c in calls] == ["mental_model_delta_ops", "mental_model_compaction"]
    assert count_cl100k_tokens(after["content"]) <= 1024 < count_cl100k_tokens(before["content"])
    # The next delta starts from the structure: had only the markdown shrunk, the old text would return.
    assert render_document(StructuredDocument.model_validate(json.loads(after["s"]))) == after["content"]
    assert after["e"] != before["e"]
    rr = refreshed["reflect_response"]
    assert rr["compaction"]["tokens_after"] == rr["document_tokens"] <= 1024
    assert rr["based_on"]["observation"] == []  # the one fact of this run is not cited by the result
    history = await memory.get_mental_model_history(bank_id, mm_id, request_context=request_context)
    assert len(history) == 1
    await memory.delete_bank(bank_id, request_context=request_context)


async def test_without_a_ceiling_the_document_only_grows(memory, request_context, monkeypatch):
    """The behaviour this replaces, kept behind ratio 0: the control for the test above."""
    monkeypatch.setenv(ENV_CEILING_RATIO, "0")
    bank_id, mm_id = await _model(memory, request_context, 60)
    before = await _raw(memory, bank_id, mm_id)
    calls = _install(monkeypatch, memory, GOOD)
    await _refresh(memory, bank_id, mm_id, request_context)
    after = await _raw(memory, bank_id, mm_id)
    assert [c["scope"] for c in calls] == ["mental_model_delta_ops"]
    assert len(after["content"]) > len(before["content"]) and count_cl100k_tokens(after["content"]) > 1024
    await memory.delete_bank(bank_id, request_context=request_context)


async def test_refresh_under_the_ceiling_is_not_compacted(memory, request_context, monkeypatch):
    monkeypatch.delenv(ENV_CEILING_RATIO, raising=False)
    bank_id, mm_id = await _model(memory, request_context, 5)
    calls = _install(monkeypatch, memory, GOOD)
    refreshed = await _refresh(memory, bank_id, mm_id, request_context)
    assert [c["scope"] for c in calls] == ["mental_model_delta_ops"]
    assert "New entry." in refreshed["content"] and "compaction" not in refreshed["reflect_response"]
    await memory.delete_bank(bank_id, request_context=request_context)


@pytest.mark.parametrize("answer", ["", "- Made up. [src9999]\n\n" + GOOD])
async def test_failed_compaction_keeps_the_stored_document_and_the_window(memory, request_context, monkeypatch, answer):
    monkeypatch.delenv(ENV_CEILING_RATIO, raising=False)
    bank_id, mm_id = await _model(memory, request_context, 60)
    before = await _raw(memory, bank_id, mm_id)
    _install(monkeypatch, memory, answer)
    with pytest.raises(MentalModelRefreshError) as failure:
        await _refresh(memory, bank_id, mm_id, request_context)
    assert failure.value.reason == "compaction_failed"
    assert await _raw(memory, bank_id, mm_id) == before
    await memory.delete_bank(bank_id, request_context=request_context)


async def test_preview_writes_nothing(memory, request_context, monkeypatch):
    bank_id, mm_id = await _model(memory, request_context, 60)
    before = await _raw(memory, bank_id, mm_id)
    _install(monkeypatch, memory, GOOD)
    result = await memory.preview_mental_model_compaction(bank_id, mm_id, request_context=request_context)
    assert result.tokens_after <= 1024 and cited_ids(result.markdown)
    assert await _raw(memory, bank_id, mm_id) == before
    await memory.delete_bank(bank_id, request_context=request_context)


# ------------------------------------------------------------------ once a day


@pytest.mark.parametrize("hours_ago, automatic, runs", [(20, True, False), (25, True, True), (20, False, True)])
async def test_a_daily_interval_holds_automatic_refreshes_only(
    memory, request_context, monkeypatch, hours_ago, automatic, runs
):
    from evolving_profile_api.engine.memory_engine import _REFRESH_AUTOMATIC_KEY
    from evolving_profile_api.worker.exceptions import DeferOperation

    bank_id, mm_id = await _model(memory, request_context, 1)
    await memory.update_mental_model(
        bank_id, mm_id, trigger={"min_refresh_interval_seconds": 86400}, request_context=request_context
    )
    async with memory._pool.acquire() as conn:
        await conn.execute(
            "UPDATE mental_models SET last_refreshed_at = now() - make_interval(hours => $3) WHERE bank_id = $1 AND id = $2",
            bank_id,
            mm_id,
            hours_ago,
        )
    refreshed: list[str] = []

    async def refresh(**kwargs):
        refreshed.append(kwargs["mental_model_id"])
        return {"id": mm_id, "content": "body", "reflect_response": {}, "source_query": "q"}

    monkeypatch.setattr(memory, "refresh_mental_model", refresh)
    task = {"bank_id": bank_id, "mental_model_id": mm_id, "operation_id": str(uuid.uuid4())}
    if automatic:
        task[_REFRESH_AUTOMATIC_KEY] = True
    if runs:
        await memory._handle_refresh_mental_model(task)
    else:
        with pytest.raises(DeferOperation):
            await memory._handle_refresh_mental_model(task)
    assert refreshed == ([mm_id] if runs else [])
    await memory.delete_bank(bank_id, request_context=request_context)


# ------------------------------------------------------------------ scripts/slim-mental-models.py


def _script_module():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "slim-mental-models.py"
    spec = importlib.util.spec_from_file_location("slim_mental_models", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _target(module, memory, mm_id: str) -> dict:
    async with memory._pool.acquire() as conn:
        return (await module.targets(conn, [mm_id]))[0]


async def test_script_previews_applies_and_rolls_back(memory, request_context, monkeypatch, tmp_path):
    module = _script_module()
    bank_id, mm_id = await _model(memory, request_context, 60)
    # As a refresh leaves it: the vector is over the content alone, at creation the name is in it too.
    await memory.update_mental_model(
        bank_id, mm_id, content=render_document(_document(60)), request_context=request_context
    )
    before = await _raw(memory, bank_id, mm_id)
    calls = _install(monkeypatch, memory, GOOD)

    assert await module.preview(memory, request_context, await _target(module, memory, mm_id), tmp_path)
    assert await _raw(memory, bank_id, mm_id) == before
    assert (tmp_path / f"{mm_id}.preview.json").stat().st_mode & 0o077 == 0

    assert await module.apply(memory, request_context, await _target(module, memory, mm_id), tmp_path)
    assert len(calls) == 1, "what was reviewed is what is stored; nothing is generated again"
    after = await _raw(memory, bank_id, mm_id)
    assert after["content"] == (tmp_path / f"{mm_id}.preview.md").read_text()
    assert render_document(StructuredDocument.model_validate(json.loads(after["s"]))) == after["content"]
    assert after["e"] != before["e"]

    [backup] = tmp_path.glob(f"{mm_id}.backup-*.json")
    assert await module.rollback(memory, request_context, backup)
    restored = await _raw(memory, bank_id, mm_id)
    for column in ("content", "s", "e", "last_memory_seen_at"):
        assert restored[column] == before[column], column
    await memory.delete_bank(bank_id, request_context=request_context)


async def test_script_does_not_store_a_stale_preview_or_a_refused_result(memory, request_context, monkeypatch, tmp_path):
    module = _script_module()
    bank_id, mm_id = await _model(memory, request_context, 60)
    calls = _install(monkeypatch, memory, GOOD)
    await module.preview(memory, request_context, await _target(module, memory, mm_id), tmp_path)
    await memory.update_mental_model(
        bank_id, mm_id, content=render_document(_document(70)), request_context=request_context
    )
    changed = await _raw(memory, bank_id, mm_id)
    stale = await _target(module, memory, mm_id)
    assert module.saved_preview(stale, tmp_path) is None

    _install(monkeypatch, memory, "")
    assert not await module.apply(memory, request_context, stale, tmp_path)
    assert await _raw(memory, bank_id, mm_id) == changed
    assert not list(tmp_path.glob("*.backup-*")) and len(calls) == 1
    await memory.delete_bank(bank_id, request_context=request_context)
