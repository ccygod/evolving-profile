"""EP 7.0 M2 (E4): mental models as an entry-level, paged review view.

The refresh failures this targets (output-cap overruns and timeouts on the largest documents)
came from the delta prompt embedding the *whole* document: a page that only grows ended up at
~100k characters, all of it sent to the model on every refresh. With entries on, the model sees
a bounded view (related sections in full + an outline), answers with entry-level operations,
and new or changed entries record their source memory ids and confirmation time.
"""

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from evolving_profile_api import MemoryEngine, RequestContext
from evolving_profile_api.engine.reflect.delta_ops import DeltaOperationList
from evolving_profile_api.engine.reflect.mm_pages import (
    ENV_FLAG,
    PAGE_MAX_CHARS,
    attribute_entries,
    count_entries,
    focused_document_json,
    mark_entries_for_review,
    paginate,
    table_of_contents,
)
from evolving_profile_api.engine.reflect.structured_doc import (
    Block,
    StructuredDocument,
    render_document,
    split_markdown,
)
from evolving_profile_api.engine.response_models import ReflectResult


def _big_markdown(sections: int = 60, items: int = 18) -> str:
    """A fictional ~100k-character reference page, shaped like the largest real ones."""
    out = []
    for s in range(sections):
        out.append(f"## Topic {s}\n")
        out.append("\n".join(f"- Fictional point {s}.{i}: " + "lorem ipsum dolor sit amet " * 3 for i in range(items)))
        out.append("")
    return "\n".join(out)


# ----------------------------------------------------------------------------- pure


def test_pages_never_exceed_the_limit_and_cover_every_section():
    doc = split_markdown(_big_markdown())
    assert len(render_document(doc)) > 90_000
    pages = paginate(doc)
    assert all(p.chars <= PAGE_MAX_CHARS for p in pages)
    covered = [sid for p in pages for sid in p.section_ids]
    assert set(covered) == {s.id for s in doc.sections}
    toc = table_of_contents(doc, pages)
    assert [t["page"] for t in toc] == list(range(1, len(pages) + 1))


def test_a_section_larger_than_a_page_is_split_with_continuation_headings():
    doc = split_markdown("## Huge\n\n" + "\n".join("- " + "y" * 300 for _ in range(200)))
    pages = paginate(doc)
    assert len(pages) > 1 and all(p.chars <= PAGE_MAX_CHARS for p in pages)
    assert pages[1].continued and pages[1].markdown.startswith("## Huge (cont.)")


def test_unset_entry_metadata_keeps_the_stored_json_byte_identical():
    doc = split_markdown("# A\n\npara\n\n- x\n- y\n")
    before = doc.model_dump_json()
    assert "sources" not in before and "review" not in before
    doc.sections[0].blocks[0].sources = ["m-1"]
    again = StructuredDocument.model_validate_json(doc.model_dump_json())
    assert again.sections[0].blocks[0].sources == ["m-1"]
    assert render_document(again) == render_document(doc)


def test_focused_view_is_bounded_and_keeps_every_id_addressable():
    doc = split_markdown(_big_markdown())
    view = focused_document_json(doc, "Fictional point 7.3")
    payload = json.loads(view.document_json)
    assert view.chars < 25_000, view.chars  # vs. the >90k whole document
    assert "topic-7" in view.focus_section_ids
    listed = {s["id"] for s in payload["sections"]} | {s["id"] for s in payload["outline"]}
    assert listed == {s.id for s in doc.sections}


def test_entries_citing_a_superseded_memory_are_flagged_for_review():
    doc = split_markdown("## A\n\none\n\ntwo\n")
    doc.sections[0].blocks[0].sources = ["old-1"]
    flagged = mark_entries_for_review(doc, {"old-1"}, "source superseded@b1")
    assert flagged == [doc.sections[0].blocks[0].id]
    assert count_entries(doc)["needs_review"] == 1


# ----------------------------------------------------------------------------- engine


def _attributed(text: str, facts: list[str]) -> list[str]:
    before = split_markdown("## A\n\n- Old.\n")
    after = before.model_copy(deep=True)
    after.sections[0].blocks.append(Block(id="new", text=text))
    assert attribute_entries(before, after, facts) == 1
    assert after.sections[0].blocks[0].sources == []
    return after.sections[0].blocks[1].sources


def test_a_changed_entry_is_attributed_to_what_it_cites():
    facts = [str(uuid.UUID(int=n)) for n in range(1, 151)]
    older = str(uuid.UUID(int=999))
    # Before, every changed entry was attributed to all 150, and superseding any of them flagged it.
    assert _attributed(f"- A point. [{facts[3]}] [{older}]", facts) == [facts[3], older]
    # Without a citation of this refresh's facts, nothing may go missing from the evidence.
    assert _attributed("- A point without a source.", facts) == facts
    assert set(_attributed(f"- An old entry reworded. [{older}]", facts)) == {*facts, older}
    assert len(_attributed(f"- A point. [{older}]", [str(uuid.UUID(int=n)) for n in range(1, 400)])) == 200


async def _seed_fact(memory: MemoryEngine, bank_id: str, text: str) -> str:
    from evolving_profile_api.engine.memories import get_memories

    store = get_memories()
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        ids = await store.insert_facts(
            conn=conn,
            ops=memory._backend.ops,
            bank_id=bank_id,
            facts=[
                SimpleNamespace(
                    fact_text=text,
                    embedding=memory.embeddings.encode([text])[0],
                    fact_type="observation",
                    tags=[],
                    context=None,
                    document_id=None,
                    chunk_id=None,
                    metadata=None,
                    observation_scopes=None,
                    entities=[],
                    causal_relations=[],
                    occurred_start=None,
                    occurred_end=None,
                    mentioned_at=None,
                )
            ],
            document_id=None,
        )
    return str(ids[0])


def _install_fakes(monkeypatch, memory: MemoryEngine, facts: list[dict], ops: list[dict]) -> list[dict]:
    async def fake_reflect_async(**kwargs):
        return ReflectResult.model_validate(
            {
                "text": "candidate",
                "based_on": {"observation": facts, "world": [], "experience": [], "mental-models": [], "directives": []},
            }
        )

    calls: list[dict] = []

    async def fake_call(*, messages, **kwargs):
        calls.append({"messages": messages, **kwargs})
        if kwargs.get("scope") == "mental_model_delta_ops":
            return DeltaOperationList.model_validate({"operations": ops})
        return DeltaOperationList()

    monkeypatch.setattr(memory, "reflect_async", fake_reflect_async)
    monkeypatch.setattr(memory._reflect_llm_config, "call", fake_call)
    return calls


def _delta_prompt(calls: list[dict]) -> str:
    delta = [c for c in calls if c.get("scope") == "mental_model_delta_ops"]
    assert delta, "the delta call must fire"
    return "\n".join(str(m.get("content")) for m in delta[-1]["messages"])


@pytest.mark.parametrize("entries_on", [False, True])
async def test_large_document_refresh_prompt_is_bounded_only_with_entries(
    memory: MemoryEngine, request_context: RequestContext, monkeypatch, entries_on
):
    if entries_on:
        monkeypatch.setenv(ENV_FLAG, "1")
    else:
        monkeypatch.delenv(ENV_FLAG, raising=False)
    # What the prompt shows of a large document; keeping it from getting large is test_mental_model_compaction.
    monkeypatch.setenv("EVOLVING_PROFILE_API_MENTAL_MODEL_DELTA_CEILING_RATIO", "0")
    bank_id = f"test-mm-entries-{uuid.uuid4().hex[:8]}"
    await memory.get_bank_profile(bank_id, request_context=request_context)
    content = _big_markdown()
    mm = await memory.create_mental_model(
        bank_id=bank_id,
        name="Reference",
        source_query="Summarise the fictional topics",
        content=content,
        trigger={"mode": "delta"},
        request_context=request_context,
    )
    fact_id = await _seed_fact(memory, bank_id, "Fictional point 41.2 changed to a new value")
    facts = [{"id": fact_id, "text": "Fictional point 41.2 changed to a new value", "type": "observation", "context": None}]
    # The model edits a section that is NOT among the focused ones (Topic 3), by id only.
    calls = _install_fakes(
        monkeypatch, memory, facts, [{"op": "append_block", "section_id": "topic-3", "text": "- New fictional entry"}]
    )
    refreshed = await memory.refresh_mental_model(bank_id=bank_id, mental_model_id=mm["id"], request_context=request_context)
    assert refreshed is not None
    prompt = _delta_prompt(calls)

    if not entries_on:
        # Before: the ~100k document is cut to the input cap (its tail sections are simply
        # missing, so the model cannot address them) and the model is told the page is over
        # budget and must "make room" within a ~3k-token answer.
        assert "Document budget (EXCEEDED)" in prompt
        assert "were truncated to fit" in prompt
        assert '"topic-59"' not in prompt
    else:
        assert len(prompt) < 40_000, len(prompt)
        assert "EXCEEDED" not in prompt and "were truncated to fit" not in prompt
        assert '"topic-59"' in prompt  # every section stays addressable via the outline
        stored = await memory.get_mental_model(bank_id=bank_id, mental_model_id=mm["id"], request_context=request_context)
        doc = StructuredDocument.model_validate(stored["structured_content"])
        topic3 = next(s for s in doc.sections if s.id == "topic-3")
        new = topic3.blocks[-1]
        assert new.text == "- New fictional entry"
        assert new.sources == [fact_id] and new.confirmed_at
        # untouched entries carry no attribution and are unchanged
        assert doc.sections[0].blocks[0].sources == []
        assert "- New fictional entry" in stored["content"]

        pages = await memory.get_mental_model_pages(bank_id, mm["id"], request_context=request_context)
        assert pages["total_pages"] >= 10 and pages["toc"][0]["page"] == 1
        page1 = await memory.get_mental_model_pages(bank_id, mm["id"], page=1, request_context=request_context)
        assert len(page1["markdown"]) <= PAGE_MAX_CHARS and page1["page_entries"]
        with pytest.raises(ValueError):
            await memory.get_mental_model_pages(bank_id, mm["id"], page=999, request_context=request_context)

    await memory.delete_bank(bank_id, request_context=request_context)


async def test_superseding_a_source_flags_entries_and_rollback_clears(
    memory: MemoryEngine, request_context: RequestContext
):
    from evolving_profile_api.engine.memories.supersession_store import (
        mark_mental_model_entries_for_review,
        rollback_batch,
    )
    from evolving_profile_api.engine.memory_engine import fq_table

    bank_id = f"test-mm-review-{uuid.uuid4().hex[:8]}"
    await memory.get_bank_profile(bank_id, request_context=request_context)
    mm = await memory.create_mental_model(
        bank_id=bank_id, name="R", source_query="q", content="## A\n\none\n\ntwo\n", request_context=request_context
    )
    stored = await memory.get_mental_model(bank_id=bank_id, mental_model_id=mm["id"], request_context=request_context)
    doc = StructuredDocument.model_validate(stored["structured_content"])
    old = str(uuid.uuid4())
    doc.sections[0].blocks[0].sources = [old]
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            f"UPDATE {fq_table('mental_models')} SET structured_content = $3::jsonb WHERE bank_id = $1 AND id = $2",
            bank_id,
            mm["id"],
            doc.model_dump_json(),
        )
        async with conn.transaction():
            n = await mark_mental_model_entries_for_review(
                conn, fq_table, bank_id=bank_id, superseded_ids=[old], batch_id="test-batch-1"
            )
        assert n == 1
        raw = await conn.fetchval(
            f"SELECT structured_content FROM {fq_table('mental_models')} WHERE bank_id = $1 AND id = $2", bank_id, mm["id"]
        )
        flagged = StructuredDocument.model_validate(json.loads(raw) if isinstance(raw, str) else raw)
        assert flagged.sections[0].blocks[0].review.endswith("@test-batch-1")
        async with conn.transaction():
            rep = await rollback_batch(conn, fq_table, bank_id=bank_id, batch_id="test-batch-1")
        assert rep.mm_entries_cleared == 1
        raw = await conn.fetchval(
            f"SELECT structured_content FROM {fq_table('mental_models')} WHERE bank_id = $1 AND id = $2", bank_id, mm["id"]
        )
        cleared = StructuredDocument.model_validate(json.loads(raw) if isinstance(raw, str) else raw)
        assert cleared.sections[0].blocks[0].review is None
    await memory.delete_bank(bank_id, request_context=request_context)


async def test_paginate_tool_dry_run_is_read_only(memory: MemoryEngine, request_context: RequestContext, pg0_db_url):
    import importlib.util
    import sys
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "mental_model_paginate_tool", Path(__file__).resolve().parents[1] / "tools" / "mental_model_paginate.py"
    )
    tool = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = tool
    spec.loader.exec_module(tool)

    bank_id = f"test-mm-tool-{uuid.uuid4().hex[:8]}"
    await memory.get_bank_profile(bank_id, request_context=request_context)
    mm = await memory.create_mental_model(
        bank_id=bank_id, name="R", source_query="q", content=_big_markdown(30), request_context=request_context
    )
    before = await memory.get_mental_model(bank_id=bank_id, mental_model_id=mm["id"], request_context=request_context)
    report = await tool.run(tool.parse_args(["--dsn", pg0_db_url, "--bank-id", bank_id]))
    assert report["mode"] == "dry-run" and report["totals"]["models"] == 1
    m = report["models"][0]
    assert m["pages"] >= 5 and m["over_limit_pages"] == 0 and m["renders_to_stored_markdown"]
    after = await memory.get_mental_model(bank_id=bank_id, mental_model_id=mm["id"], request_context=request_context)
    assert after["structured_content"] == before["structured_content"]
    await memory.delete_bank(bank_id, request_context=request_context)
