"""A replaced fact reaches what was built on it: observations are rewritten, mental models are corrected,
readers are told in between, and a page nobody reads is not rewritten for nothing.

The database tests need a disposable PostgreSQL with pgvector in ``EP_TEST_PG_DSN`` and skip without one;
they create and drop their own schema. All memory texts are fictional.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import asyncpg
import pytest
import pytest_asyncio

from evolving_profile_api.engine import mental_model_freshness as mmf
from evolving_profile_api.engine.consolidation import outdated_observations as oo
from evolving_profile_api.engine.memories import source_changes as sc
from evolving_profile_api.engine.memories import supersession_store as store
from evolving_profile_api.engine.reflect.mm_pages import release_entries
from evolving_profile_api.engine.reflect.retractions import partition_retracted
from evolving_profile_api.engine.reflect.structured_doc import Block, Section, StructuredDocument

NOW = datetime(2026, 7, 20, tzinfo=UTC)
BANK = "demo"


def _row(**over):
    base = {"id": "a", "superseded_by_id": None, "supersession_scope": None, "edited_at": None, "metadata": {}}
    return {**base, **over}


@pytest.mark.parametrize(
    ("row", "kind"),
    [
        (None, "removed"),
        (_row(), None),
        (_row(superseded_by_id="b", supersession_scope="value"), "replaced"),
        (_row(superseded_by_id="b", supersession_scope="merged"), "merged"),
        (_row(superseded_by_id="a", supersession_scope="retracted"), "withdrawn"),
        (_row(superseded_by_id="b", supersession_scope="duplicate"), None),
        (_row(edited_at=NOW + timedelta(hours=1)), "edited"),
        (_row(edited_at=NOW - timedelta(hours=1)), None),
        (_row(metadata=json.dumps({"ep_needs_review": "true"})), "outdated"),
        (_row(metadata={"ep_sources_replaced_at": (NOW + timedelta(hours=1)).isoformat()}), "rebuilt"),
        (_row(metadata={"ep_sources_replaced_at": (NOW - timedelta(hours=1)).isoformat()}), None),
    ],
)
def test_what_counts_as_a_changed_source(row, kind):
    assert sc.classify(row, since=NOW) == kind


def _fresh(*, days_old=1.0, changes=(), evidence=0, read_days_ago=None):
    return mmf.Freshness(
        last_refreshed_at=NOW - timedelta(days=days_old),
        changes=[sc.SourceChange(str(i), kind) for i, kind in enumerate(changes)],
        new_evidence=evidence,
        evidence_needed=10,
        last_read_at=None if read_days_ago is None else NOW - timedelta(days=read_days_ago),
    )


@pytest.mark.parametrize(
    ("fresh", "due"),
    [
        (_fresh(), False),
        (_fresh(days_old=90), False),  # nothing changed: age alone is no reason
        (_fresh(evidence=10), False),  # a reason, but nobody reads it
        (_fresh(evidence=10, read_days_ago=2), True),
        (_fresh(evidence=9, read_days_ago=2), False),
        (_fresh(evidence=10, days_old=7), True),
        (_fresh(changes=["replaced"], read_days_ago=2), True),
        (_fresh(changes=["replaced"]), False),
        (_fresh(changes=["replaced"], days_old=8), True),
        (_fresh(changes=["outdated"], days_old=8), False),  # its observation is rewritten first
    ],
)
def test_a_refresh_needs_a_reason_and_a_reader(fresh, due):
    assert fresh.due(NOW) is due


def test_readers_are_told_only_when_a_source_changed():
    assert _fresh(evidence=50).notice() is None
    assert "来源已变" in _fresh(changes=["replaced"]).payload(NOW)["notice"]
    assert _fresh(changes=["outdated"]).payload(NOW)["state"] == "source_changed"


def test_policy_default_is_unchanged(monkeypatch):
    monkeypatch.delenv(mmf.ENV_POLICY, raising=False)
    monkeypatch.delenv(oo.ENV_SWITCH, raising=False)
    assert mmf.on_demand() is False
    assert oo.enabled() is False


def test_a_page_whose_only_source_was_replaced_is_corrected_not_treated_as_a_broken_link():
    based_on = {"world": [{"id": "x", "text": "old"}]}
    assert partition_retracted(based_on, set()).unresolvable is True
    assert partition_retracted(based_on, set(), {"x"}).unresolvable is False


def test_the_correction_prompt_names_the_current_value():
    change = sc.SourceChange("x", "replaced", "y", "The depot\nopens at nine.")
    assert mmf.with_replacement({"id": "x", "text": "Opens at eight."}, change)["text"] == (
        "Opens at eight. [REPLACED BY: The depot opens at nine.]"
    )


def test_corrected_entries_stop_citing_the_replaced_source():
    doc = StructuredDocument(
        sections=[
            Section(
                id="s",
                heading="Depot",
                level=2,
                blocks=[Block(id="b1", text="t", sources=["x", "z"], review="r"), Block(id="b2", text="u", review="r")],
            )
        ]
    )
    assert release_entries(doc, {"x"}) is True
    first, second = doc.sections[0].blocks
    assert (first.sources, first.review) == (["z"], None)
    assert second.review == "r"
    assert release_entries(doc, {"x"}) is False


# ----------------------------------------------------------------------- database

SCHEMA = """
CREATE TABLE {s}.memory_units (id uuid PRIMARY KEY, bank_id text, text text, embedding halfvec(3),
  occurred_start timestamptz, occurred_end timestamptz, mentioned_at timestamptz, fact_type text,
  metadata jsonb NOT NULL DEFAULT '{{}}', created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now(),
  tags varchar[] NOT NULL DEFAULT '{{}}', proof_count int DEFAULT 1, source_memory_ids uuid[],
  consolidated_at timestamptz DEFAULT now(), consolidation_failed_at timestamptz, edited_at timestamptz,
  superseded_by_id uuid, supersession_scope text);
CREATE TABLE {s}.memory_unit_warm (unit_id uuid PRIMARY KEY, bank_id text, embedding halfvec(3));
CREATE TABLE {s}.mental_models (id text, bank_id text, embedding vector(3), tags varchar[], trigger jsonb,
  last_refreshed_at timestamptz, last_memory_seen_at timestamptz, reflect_response jsonb, structured_content jsonb);
CREATE TABLE {s}.audit_log (action text, bank_id text, started_at timestamptz DEFAULT now(), metadata jsonb DEFAULT '{{}}');
"""


@pytest_asyncio.fixture
async def db():
    try:
        conn = await asyncpg.connect(os.environ.get("EP_TEST_PG_DSN", ""), timeout=3)
    except Exception as exc:
        pytest.skip(f"no disposable PostgreSQL: {type(exc).__name__}")
    schema = f"t_{uuid.uuid4().hex[:10]}"
    await conn.execute(f"CREATE SCHEMA {schema}")
    await conn.execute(SCHEMA.format(s=schema))
    try:
        yield SimpleNamespace(conn=conn, fq=lambda table: f"{schema}.{table}")
    finally:
        await conn.execute(f"DROP SCHEMA {schema} CASCADE")
        await conn.close()


async def _add(db, text, *, kind="world", sources=None, vec="[1,0,0]", tags=(), warm=False, at=None):
    unit = uuid.uuid4()
    await db.conn.execute(
        f"INSERT INTO {db.fq('memory_units')} (id, bank_id, text, fact_type, source_memory_ids, embedding, tags, updated_at) "
        "VALUES ($1, $2, $3, $4, $5, $6::halfvec, $7, COALESCE($8, now()))",
        unit, BANK, text, kind, sources or [], None if warm else vec, list(tags), at,
    )
    if warm:
        await db.conn.execute(f"INSERT INTO {db.fq('memory_unit_warm')} VALUES ($1, $2, $3::halfvec)", unit, BANK, vec)
    return unit


async def _replace(db, old, new, batch="b1", scope="value"):
    result = await store.apply_supersession(
        db.conn, db.fq, bank_id=BANK, old_id=str(old), new_id=str(new), new_known_at=NOW, reason="r", basis="b",
        decided_by="test", batch_id=batch, scope=scope,
    )
    assert result.applied


async def _unit(db, unit):
    row = await db.conn.fetchrow(f"SELECT * FROM {db.fq('memory_units')} WHERE id = $1", unit)
    return row, sc.metadata_dict(row["metadata"])


@pytest.mark.asyncio
async def test_successor_is_the_current_end_of_the_chain(db):
    a, b, c = [await _add(db, t) for t in ("opens at eight", "opens at nine", "opens at ten")]
    await _replace(db, a, b)
    await _replace(db, b, c)
    found = await sc.find_source_changes(db.conn, db.fq, BANK, {"page": ([str(a), str(uuid.uuid4())], None)})
    assert [(x.kind, x.successor_text) for x in found["page"]] == [("replaced", "opens at ten"), ("removed", None)]


@pytest.mark.asyncio
async def test_replaced_source_is_handed_back_once_and_reaches_its_observation(db):
    old, new, other = [await _add(db, t) for t in ("opens at eight", "opens at nine", "has two gates")]
    obs = await _add(db, "The depot opens at eight and has two gates", kind="observation", sources=[old, other])
    untouched = await _add(db, "The depot has two gates", kind="observation", sources=[other])
    await _replace(db, old, new)  # no mark written: the scan has to find the dependent itself

    assert await oo.hand_back_replacements(db.conn, db.fq, BANK) == 1
    assert (await _unit(db, new))[0]["consolidated_at"] is None
    assert (await _unit(db, other))[0]["consolidated_at"] is not None
    assert (await _unit(db, obs))[1]["ep_needs_review"] == "true"
    assert "ep_needs_review" not in (await _unit(db, untouched))[1]
    assert await oo.hand_back_replacements(db.conn, db.fq, BANK) == 0

    outdated = await oo.outdated_for_facts(db.conn, db.fq, BANK, [str(new)], [])
    recall = SimpleNamespace(results=[])
    oo.add_to_recalls(outdated, [str(new)], [recall])
    assert [o.id for o in recall.results] == [str(obs)]
    note = oo.prompt_note(outdated, {str(new): "f1"}, {str(obs): "o1"})
    assert '[o1] rested on: "opens at eight" -> replaced by [f1]' in note

    item = outdated[str(obs)]
    dropped = oo.dropped_by_update(item, [str(new)])
    assert dropped == {str(old)}
    meta = oo.metadata_after_rewrite((await _unit(db, obs))[1], item, dropped)
    assert "ep_needs_review" not in meta and meta["ep_replaced_sources"] == str(old)
    assert oo.dropped_by_update(item, [str(other)]) == set()


@pytest.mark.asyncio
async def test_a_later_replacement_is_handed_back_again_and_rollback_unmarks(db):
    a, b, c = [await _add(db, t) for t in ("v1", "v2", "v3")]
    obs = await _add(db, "about v1", kind="observation", sources=[a])
    await _replace(db, a, b, batch="first")
    assert await oo.hand_back_replacements(db.conn, db.fq, BANK) == 1
    await _replace(db, b, c, batch="second")
    assert await oo.hand_back_replacements(db.conn, db.fq, BANK) == 1
    assert (await _unit(db, c))[0]["consolidated_at"] is None
    for batch in ("second", "first"):
        await store.rollback_batch(db.conn, db.fq, bank_id=BANK, batch_id=batch)
    assert "ep_needs_review" not in (await _unit(db, obs))[1]
    assert await oo.outdated_for_facts(db.conn, db.fq, BANK, [str(c)], []) == {}


@pytest.mark.asyncio
async def test_exact_duplicates_change_nothing(db):
    old, new = await _add(db, "has two gates"), await _add(db, "has two gates")
    obs = await _add(db, "The depot has two gates", kind="observation", sources=[old])
    await _replace(db, old, new, scope="duplicate")
    assert await oo.hand_back_replacements(db.conn, db.fq, BANK) == 0
    assert "ep_needs_review" not in (await _unit(db, obs))[1]


@pytest.mark.asyncio
async def test_an_observation_of_another_scope_is_not_shown(db):
    old, new = await _add(db, "v1", tags=["x"]), await _add(db, "v2", tags=["x"])
    await _add(db, "about v1", kind="observation", sources=[old], tags=["y"])
    await _replace(db, old, new)
    await oo.hand_back_replacements(db.conn, db.fq, BANK)
    assert await oo.outdated_for_facts(db.conn, db.fq, BANK, [str(new)], ["x"]) == {}


async def _model(db, model_id, cited, *, refreshed):
    await db.conn.execute(
        f"INSERT INTO {db.fq('mental_models')} VALUES ($1, $2, '[1,0,0]', '{{}}', '{{}}', $3, $3, $4, NULL)",
        model_id, BANK, refreshed, json.dumps({"based_on": {"world": [{"id": str(i), "text": "t"} for i in cited]}}),
    )


async def _assess(db):
    rows = await db.conn.fetch(f"SELECT * FROM {db.fq('mental_models')}")
    scope = SimpleNamespace(where=["bank_id = $1"], params=[BANK])
    return await mmf.assess(db.conn, db.fq, BANK, rows, lambda row: scope)


@pytest.mark.asyncio
async def test_evidence_counts_related_memories_only_wherever_their_vector_is_kept(db):
    refreshed = datetime.now(UTC) - timedelta(days=2)
    early = refreshed - timedelta(days=1)
    cited = [await _add(db, "c", vec=v, at=early) for v in ("[1,0,0]", "[1,0.2,0]", "[1,0.4,0]")]
    await _model(db, "page", cited, refreshed=refreshed)
    await _add(db, "near", vec="[1,0.1,0]")
    await _add(db, "near but warm", vec="[1,0.1,0]", warm=True)
    await _add(db, "unrelated", vec="[0,0,1]")
    fresh = (await _assess(db))["page"]
    assert (fresh.new_evidence, fresh.state, fresh.last_read_at) == (2, "current", None)


@pytest.mark.asyncio
async def test_a_replaced_source_marks_the_page_and_a_read_makes_it_due(db):
    old, new = await _add(db, "opens at eight"), await _add(db, "opens at nine")
    await _model(db, "page", [old], refreshed=datetime.now(UTC) - timedelta(days=2))
    assert (await _assess(db))["page"].state == "current"
    await _replace(db, old, new)
    fresh = (await _assess(db))["page"]
    assert fresh.state == "source_changed" and not fresh.due(datetime.now(UTC))
    insert = f"INSERT INTO {db.fq('audit_log')} (action, bank_id, metadata) VALUES ($1, $2, $3)"
    await db.conn.execute(insert, mmf.READ_ACTION, BANK, json.dumps({"mental_model_id": "page", "synthetic": "eval"}))
    assert not (await _assess(db))["page"].due(datetime.now(UTC))
    await db.conn.execute(insert, mmf.READ_ACTION, BANK, json.dumps({"mental_model_id": "page"}))
    assert (await _assess(db))["page"].due(datetime.now(UTC))
