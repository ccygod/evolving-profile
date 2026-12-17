"""Bank export/import keeps the EP 7.0 memory lifecycle (supersession chain, warm tier, tombstones).

Before archive schema version 2 a whole-bank export dropped ``superseded_by_id`` /
``supersession_scope``, the retired-unit archive, the tombstones, the warm-tier records and every
observation's metadata, so an import turned each superseded value back into a "current" memory. These
tests build a bank with a chain A->B->C, a duplicate pointing across documents, a pointer to a unit that
is NOT exported, retired observations, warm units, retired-unit archive rows and tombstones, export it,
import it into a new bank id on the same instance, and compare field by field. A version-1 archive must
still import (no chain -> all current), and the switch must restore the old behaviour.

All memory texts are fictional.
"""

import io
import json
import re
import uuid
import zipfile
from datetime import datetime, timezone

import pytest

from evolving_profile_api.engine.consolidation.consolidator import _create_observation_directly
from evolving_profile_api.engine.db_utils import acquire_with_retry
from evolving_profile_api.engine.schema import fq_table
from evolving_profile_api.engine.transfer import export_bank
from evolving_profile_api.engine.transfer.importer import _remap_ids_in_text, parse_archive, parse_bank_archive
from evolving_profile_api.engine.transfer.schema import (
    LEGACY_SCHEMA_VERSION,
    SCHEMA_VERSION,
    SCOPE_SUCCESSOR_MISSING_KEY,
    TransferChunk,
    TransferDocument,
    TransferFact,
    TransferManifest,
)

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

A = "Project Lark budget was set at 450 thousand"
B = "Project Lark budget was raised to 500 thousand"
C = "Project Lark budget was raised to 550 thousand"
DUP = "Harbor Team meets on Mondays at the north office"
DUP_KEEPER = "The Harbor Team meets on Mondays at the north office"
ORPHAN_SUCC = "Cedar Lane shop opens at nine in the morning"
WARM_FACT = "Reed Valley survey covered forty farms"
PLAIN = "Mint Street bakery sells rye bread"
OBS_OLD = "Observation: Lark budget keeps growing (older wording)"
OBS_NEW = "Observation: Lark budget grew twice"
OBS_RETRACTED = "Observation: Lark budget is flat"
OBS_WARM = "Observation: Harbor Team has a fixed weekly slot"
NO_DOC_SUCC = "Cedar Lane shop now opens at eight in the morning"


def _unique_bank(prefix: str) -> str:
    return f"{prefix}_{datetime.now(timezone.utc).timestamp()}".replace(".", "_")


def _doc(doc_id: str, texts: list[str]) -> TransferDocument:
    return TransferDocument(
        id=doc_id,
        original_text=" ".join(texts),
        chunks=[TransferChunk(chunk_index=0, chunk_text=" ".join(texts))],
        facts=[TransferFact(text=t, fact_type="world", chunk_index=0) for t in texts],
    )


def _plain_archive(documents: list[TransferDocument], source: str = "seed") -> bytes:
    manifest = TransferManifest(
        schema_version=LEGACY_SCHEMA_VERSION,
        source_bank_id=source,
        document_count=len(documents),
        fact_count=sum(len(d.facts) for d in documents),
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", manifest.model_dump_json())
        for i, d in enumerate(documents):
            zf.writestr(f"documents/{i:06d}.json", d.model_dump_json())
    return buf.getvalue()


async def _import_docs(memory, bank, archive, request_context):
    submission = await memory.import_documents_async(bank, archive, request_context, "skip")
    status = await memory.get_operation_status(bank, submission["operation_id"], request_context=request_context)
    assert status["status"] == "completed", status
    return status["result_metadata"]


async def _ids(conn, bank) -> dict[str, uuid.UUID]:
    rows = await conn.fetch(f"SELECT id, text FROM {fq_table('memory_units')} WHERE bank_id = $1", bank)
    return {r["text"]: r["id"] for r in rows}


async def _build_source(memory, request_context, bank):
    """A bank whose lifecycle state touches every carried feature. Returns the per-text id map."""
    await _import_docs(
        memory,
        bank,
        _plain_archive([_doc("doc-a", [A, B, C, PLAIN]), _doc("doc-b", [DUP, DUP_KEEPER, WARM_FACT, ORPHAN_SUCC])]),
        request_context,
    )
    backend = await memory._get_backend()
    async with acquire_with_retry(backend) as conn:
        ids = await _ids(conn, bank)
        a, b, c, dup, keeper, warm_fact, orphan = (
            ids[A],
            ids[B],
            ids[C],
            ids[DUP],
            ids[DUP_KEEPER],
            ids[WARM_FACT],
            ids[ORPHAN_SUCC],
        )

        # A unit without a document: never part of a document export (a legitimate successor target).
        no_doc = uuid.uuid4()
        await conn.execute(
            f"INSERT INTO {fq_table('memory_units')} (id, bank_id, text, fact_type, event_date, metadata) "
            f"VALUES ($1, $2, $3, 'world', now(), '{{}}'::jsonb)",
            no_doc,
            bank,
            NO_DOC_SUCC,
        )

        async def mark(unit, succ, scope, meta):
            await conn.execute(
                f"UPDATE {fq_table('memory_units')} SET superseded_by_id = $2, supersession_scope = $3, "
                f"metadata = metadata || $4::jsonb WHERE id = $1",
                unit,
                succ,
                scope,
                json.dumps(meta),
            )

        # chain A -> B -> C; each unit points at its DIRECT successor
        await mark(a, b, "value", {"ep_superseded_by": str(b), "ep_supersession_batch": "batch-1", "ep_valid_to": "2026-03-01T00:00:00+00:00"})
        await mark(b, c, "value", {"ep_superseded_by": str(c), "ep_supersession_batch": "batch-2", "ep_supersedes": str(a), "ep_supersedes_log": f"{a}@batch-1"})
        await conn.execute(
            f"UPDATE {fq_table('memory_units')} SET metadata = metadata || $2::jsonb WHERE id = $1",
            c,
            json.dumps({"ep_supersedes": str(b), "ep_supersedes_log": f"{b}@batch-2", "ep_source_authority": "user_stated"}),
        )
        # duplicate pointing at a unit in ANOTHER document
        await mark(dup, keeper, "duplicate", {"ep_superseded_by": str(keeper), "ep_supersession_decided_by": "rule:exact_duplicate"})
        # successor exists in the source but is not exported (no document)
        await mark(orphan, no_doc, "value", {"ep_superseded_by": str(no_doc)})
        # free-form flat markers on a current unit (re-import guard / backfill batch / embedding skipped)
        await conn.execute(
            f"UPDATE {fq_table('memory_units')} SET metadata = metadata || $2::jsonb WHERE id = $1",
            ids[PLAIN],
            json.dumps({"ep_backfill_batch": "bf-7", "ep_embedding_skipped": "model_mismatch", "ep_reimport_guard": "seen"}),
        )
        # warm fact: vector lives in memory_unit_warm, the row's own vector is NULL
        await conn.execute(
            f"INSERT INTO {fq_table('memory_unit_warm')} (unit_id, bank_id, embedding, reason, merged_into, moved_at, links_removed) "
            f"SELECT id, bank_id, embedding, 'duplicate', $2, '2026-02-03T04:05:06+00:00'::timestamptz, 3 "
            f"FROM {fq_table('memory_units')} WHERE id = $1",
            warm_fact,
            keeper,
        )
        await conn.execute(
            f"UPDATE {fq_table('memory_units')} SET embedding = NULL, "
            f"metadata = metadata || '{{\"memory_tier\":\"warm\",\"warm_reason\":\"duplicate\"}}'::jsonb WHERE id = $1",
            warm_fact,
        )

    # observations, with metadata and a merged / retracted / warm lifecycle
    obs_ids = {}
    for text, sources in ((OBS_OLD, [a, b]), (OBS_NEW, [b, c]), (OBS_RETRACTED, [c]), (OBS_WARM, [dup, keeper])):
        await _create_observation_directly(
            pool=backend, memory_engine=memory, bank_id=bank, source_memory_ids=sources, observation_text=text
        )
    async with acquire_with_retry(backend) as conn:
        ids = await _ids(conn, bank)
        for text in (OBS_OLD, OBS_NEW, OBS_RETRACTED, OBS_WARM):
            obs_ids[text] = ids[text]
        old, new, retracted, warm_obs = (obs_ids[t] for t in (OBS_OLD, OBS_NEW, OBS_RETRACTED, OBS_WARM))
        await conn.execute(
            f"UPDATE {fq_table('memory_units')} SET superseded_by_id = $2, supersession_scope = 'merged', "
            f"metadata = metadata || $3::jsonb WHERE id = $1",
            old,
            new,
            json.dumps({"ep_superseded_by": str(new), "ep_retired_reason": "consolidation merged", "ep_supersession_batch": "consolidation-merged:1"}),
        )
        await conn.execute(
            f"UPDATE {fq_table('memory_units')} SET metadata = metadata || $2::jsonb WHERE id = $1",
            new,
            json.dumps({"ep_supersedes": str(old), "ep_supersedes_log": f"{old}@consolidation-merged:1"}),
        )
        await conn.execute(
            f"UPDATE {fq_table('memory_units')} SET superseded_by_id = id, supersession_scope = 'retracted', "
            f"metadata = metadata || $2::jsonb WHERE id = $1",
            retracted,
            json.dumps({"ep_superseded_by": str(retracted), "ep_retired_reason": "withdrawn"}),
        )
        await conn.execute(
            f"INSERT INTO {fq_table('memory_unit_warm')} (unit_id, bank_id, embedding, reason, moved_at, links_removed) "
            f"SELECT id, bank_id, embedding, 'low_value', '2026-02-04T00:00:00+00:00'::timestamptz, 0 "
            f"FROM {fq_table('memory_units')} WHERE id = $1",
            warm_obs,
        )
        await conn.execute(
            f"UPDATE {fq_table('memory_units')} SET embedding = NULL, metadata = metadata || '{{\"memory_tier\":\"warm\"}}'::jsonb WHERE id = $1",
            warm_obs,
        )

        # retired-unit archive: a retired old value (successor present) and one whose successor is gone
        retired_a, retired_b = uuid.uuid4(), uuid.uuid4()
        for rid, text, succ, scope in (
            (retired_a, "Project Lark budget draft said 400 thousand", c, "value"),
            (retired_b, "Retired note about a closed shop", uuid.uuid4(), "value"),
        ):
            await conn.execute(
                f"INSERT INTO {fq_table('invalidated_memory_units')} "
                f"(id, bank_id, document_id, text, event_date, fact_type, metadata, tags, source_memory_ids, "
                f" invalidation_reason, invalidated_at, entity_ids, causal_links, superseded_by_id, supersession_scope) "
                f"VALUES ($1, $2, 'doc-a', $3, now(), 'world', $4::jsonb, ARRAY[]::text[], ARRAY[]::uuid[], "
                f" 'curation', now(), ARRAY[$5]::uuid[], $6::jsonb, $7, $8)",
                rid,
                bank,
                text,
                json.dumps({"ep_superseded_by": str(succ)}),
                uuid.uuid4(),
                json.dumps([]),
                succ,
                scope,
            )
        # tombstones: one naming live units, one naming ids that exist nowhere
        for old_id, new_id, scope, claim in (
            (a, b, "lark", A),
            (uuid.uuid4(), uuid.uuid4(), "elsewhere", "An overturned claim about nothing here"),
        ):
            await conn.execute(
                f"INSERT INTO public.superseded_claim_tombstones "
                f"(bank_id, old_memory_id, superseded_by_id, scope_key, old_claim_text, reason, effective_from) "
                f"VALUES ($1, $2, $3, $4, $5, 'value changed', '2026-01-02T03:04:05+00:00'::timestamptz)",
                bank,
                old_id,
                new_id,
                scope,
                claim,
            )
        # the embedding-model stamp (carried verbatim; the importer reports it, never rewrites it)
        await conn.execute(
            f"UPDATE {fq_table('banks')} SET config = COALESCE(config, '{{}}'::jsonb) || $2::jsonb WHERE bank_id = $1",
            bank,
            json.dumps({"ep_embedding_model": {"id": "other:model:d384:abc", "dimension": 384, "stamped_at": "2026-01-01T00:00:00+00:00"}}),
        )
    return backend


async def _snapshot(memory, bank):
    """Everything lifecycle-related of a bank, with unit ids replaced by the unit's text."""
    backend = await memory._get_backend()
    async with acquire_with_retry(backend) as conn:
        rows = await conn.fetch(
            f"SELECT id, text, fact_type, superseded_by_id, supersession_scope, metadata, "
            f"(embedding IS NULL) AS no_vec FROM {fq_table('memory_units')} WHERE bank_id = $1",
            bank,
        )
        warm = await conn.fetch(
            f"SELECT unit_id, reason, merged_into, moved_at, links_removed, (embedding IS NULL) AS no_vec "
            f"FROM {fq_table('memory_unit_warm')} WHERE bank_id = $1",
            bank,
        )
        inv = await conn.fetch(
            f"SELECT id, text, superseded_by_id, supersession_scope, metadata, document_id, entity_ids "
            f"FROM {fq_table('invalidated_memory_units')} WHERE bank_id = $1",
            bank,
        )
        tomb = await conn.fetch(
            "SELECT old_memory_id, superseded_by_id, scope_key, old_claim_text, reason, effective_from "
            "FROM public.superseded_claim_tombstones WHERE bank_id = $1",
            bank,
        )
        cfg = await conn.fetchval(f"SELECT config FROM {fq_table('banks')} WHERE bank_id = $1", bank)
    names = {str(r["id"]): r["text"] for r in rows} | {str(r["id"]): "inv:" + r["text"] for r in inv}

    def label(value):
        return None if value is None else names.get(str(value), "<unknown>")

    def meta(value):
        value = json.loads(value) if isinstance(value, str) else value
        return {k: UUID_RE.sub(lambda m: f"<{names.get(m.group(0).lower(), 'unknown')}>", str(v)) for k, v in value.items()}

    cfg = json.loads(cfg) if isinstance(cfg, str) else cfg
    return {
        "units": {
            r["text"]: {
                "type": r["fact_type"],
                "succ": "<self>" if r["superseded_by_id"] == r["id"] else label(r["superseded_by_id"]),
                "scope": r["supersession_scope"],
                "meta": meta(r["metadata"]),
                "no_vec": r["no_vec"],
            }
            for r in rows
            if r["text"] != NO_DOC_SUCC
        },
        "warm": {
            names[str(w["unit_id"])]: (
                w["reason"], label(w["merged_into"]), w["moved_at"], w["links_removed"], w["no_vec"]
            )
            for w in warm
        },
        "invalidated": {
            r["text"]: (label(r["superseded_by_id"]), r["supersession_scope"], meta(r["metadata"]), r["document_id"], list(r["entity_ids"] or []))
            for r in inv
        },
        "tombstones": sorted(
            [
                (label(t["old_memory_id"]), label(t["superseded_by_id"]), t["scope_key"], t["old_claim_text"], t["effective_from"])
                for t in tomb
            ],
            key=lambda t: t[2],
        ),
        "stamp": (cfg or {}).get("ep_embedding_model"),
    }


async def _cleanup(memory, request_context, *banks):
    backend = await memory._get_backend()
    for bank in banks:
        async with acquire_with_retry(backend) as conn:
            await conn.execute("DELETE FROM public.superseded_claim_tombstones WHERE bank_id = $1", bank)
        await memory.delete_bank(bank, request_context=request_context)


@pytest.mark.asyncio
@pytest.mark.memory_backend_incompatible
async def test_bank_roundtrip_keeps_supersession_chain_warm_tier_tombstones(memory, request_context):
    src, dst = _unique_bank("lc_src"), _unique_bank("lc_dst")
    try:
        backend = await _build_source(memory, request_context, src)
        before = await _snapshot(memory, src)
        # Sanity: the source really has every kind of state we claim to carry.
        assert before["units"][A]["succ"] == B and before["units"][B]["succ"] == C
        assert before["units"][C]["succ"] is None
        assert before["units"][OBS_RETRACTED]["succ"] == "<self>"
        assert before["warm"] and before["invalidated"] and before["tombstones"]

        async with acquire_with_retry(backend) as conn:
            archive = await export_bank(conn, src)
        manifest = parse_bank_archive(archive).manifest
        assert manifest.schema_version == SCHEMA_VERSION and manifest.lifecycle_format == 1
        assert manifest.warm_count == 2 and manifest.invalidated_count == 2 and manifest.tombstone_count == 2
        assert manifest.source_embedding_stamp["id"] == "other:model:d384:abc"
        assert manifest.superseded_count >= 5

        result = await memory.import_bank_async(archive, request_context, target_bank_id=dst)
        lc = result.lifecycle
        assert lc.superseded_restored >= 4  # A, B, DUP, OBS_OLD (+ the retracted self pointer)
        assert lc.superseded_successor_missing == 1  # ORPHAN_SUCC -> a unit that was not exported
        assert lc.warm_restored == 2 and lc.warm_merged_into_missing == 0
        assert lc.invalidated_imported == 2 and lc.invalidated_successor_missing == 1
        assert lc.tombstones_imported == 2 and lc.tombstone_ids_unmapped == 1
        assert result.embedding_stamp["status"] == "mismatch"
        assert result.embedding_stamp["stamp"] == "other:model:d384:abc"

        after = await _snapshot(memory, dst)

        # --- the one deliberate difference: a pointer to a unit that was not exported
        orphan = after["units"][ORPHAN_SUCC]
        assert orphan["succ"] == "<self>", "successor missing -> kept hidden, never resurrected as current"
        assert orphan["scope"] == "value"
        assert orphan["meta"].pop(SCOPE_SUCCESSOR_MISSING_KEY) == "<unknown>"  # the source successor id, kept
        # (the marker value is an id that exists in no bank of the target; everything else is as exported)
        before_orphan = dict(before["units"][ORPHAN_SUCC])
        before_orphan["succ"] = "<self>"
        before_orphan["meta"] = {**before_orphan["meta"], "ep_superseded_by": "<unknown>"}
        assert orphan == before_orphan

        # the retired-unit row whose successor does not exist is flagged the same way
        gone = after["invalidated"]["Retired note about a closed shop"]
        assert gone[0] == "<self>" or gone[0] == "inv:Retired note about a closed shop"
        assert gone[1] == "value"
        assert gone[2].pop(SCOPE_SUCCESSOR_MISSING_KEY) == "<unknown>"
        assert gone[4] == [], "source-bank entity ids are meaningless on the target"
        # the unknown-ids tombstone: ids dropped, source ids kept in the reason
        unmapped = [t for t in after["tombstones"] if t[2] == "elsewhere"][0]
        assert unmapped[0] is None and unmapped[1] is None

        # --- everything else is identical, field by field
        for text, unit in before["units"].items():
            if text == ORPHAN_SUCC:
                continue
            assert after["units"][text]["meta"] == unit["meta"], (text, {k: (unit["meta"].get(k), after["units"][text]["meta"].get(k)) for k in set(unit["meta"]) | set(after["units"][text]["meta"]) if unit["meta"].get(k) != after["units"][text]["meta"].get(k)})
            assert after["units"][text] == unit, text
        assert set(after["units"]) == set(before["units"])
        assert after["warm"] == before["warm"]
        assert after["stamp"] == before["stamp"], "the stamp is carried verbatim, not re-stamped"
        live_before = [t for t in before["tombstones"] if t[2] == "lark"]
        live_after = [t for t in after["tombstones"] if t[2] == "lark"]
        assert live_after == live_before
        kept = "Project Lark budget draft said 400 thousand"
        got, want = after["invalidated"][kept], before["invalidated"][kept]
        assert (got[0], got[1], got[2], got[3]) == (want[0], want[1], want[2], want[3]) and got[4] == []
        assert got[0] == C, "retired unit's successor is re-aimed at the new id of C"

        # chain semantics survive, in particular A -> B -> C (not A -> C) and C is the only current value
        assert after["units"][A]["succ"] == B and after["units"][B]["succ"] == C and after["units"][C]["succ"] is None
        # warm units: vector moved to the warm table (row vector NULL, warm copy present)
        assert after["units"][WARM_FACT]["no_vec"] is True and after["warm"][WARM_FACT][4] is False
        assert after["warm"][WARM_FACT][1] == DUP_KEEPER  # merged_into re-aimed
        # observation metadata (dropped before) is back
        assert after["units"][OBS_OLD]["meta"]["ep_retired_reason"] == "consolidation merged"
        assert after["units"][OBS_OLD]["succ"] == OBS_NEW
        # flat markers on a current unit
        plain_meta = after["units"][PLAIN]["meta"]
        assert plain_meta["ep_backfill_batch"] == "bf-7" and plain_meta["ep_reimport_guard"] == "seen"
        assert plain_meta["ep_embedding_skipped"] == "model_mismatch"

        # the default read path now hides the superseded values (the whole point)
        async with acquire_with_retry(backend) as conn:
            current = {
                r["text"]
                for r in await conn.fetch(
                    f"SELECT text FROM {fq_table('memory_units')} WHERE bank_id = $1 AND superseded_by_id IS NULL", dst
                )
            }
        assert C in current and A not in current and B not in current and DUP not in current
        assert OBS_RETRACTED not in current and OBS_OLD not in current and ORPHAN_SUCC not in current
    finally:
        await _cleanup(memory, request_context, src, dst)


@pytest.mark.asyncio
@pytest.mark.memory_backend_incompatible
async def test_document_transfer_carries_the_chain_and_reports_missing_successors(memory, request_context):
    """The documents archive (not just the whole-bank one) carries the chain; a successor outside the
    exported subset leaves a hidden, flagged unit rather than a dangling pointer or a resurrected value."""
    src, dst, dst2 = _unique_bank("lc_doc_src"), _unique_bank("lc_doc_dst"), _unique_bank("lc_doc_dst2")
    try:
        await _build_source(memory, request_context, src)
        full = await memory.export_documents_async(src, request_context, include_observations=True)
        assert parse_archive(full).manifest.schema_version == SCHEMA_VERSION
        meta = await _import_docs(memory, dst, full, request_context)
        assert meta["lifecycle"]["superseded_restored"] >= 4
        snap = await _snapshot(memory, dst)
        assert snap["units"][A]["succ"] == B and snap["units"][C]["succ"] is None

        # subset: only doc-b. DUP's keeper is in doc-b (kept), ORPHAN's successor is not exported (missing).
        subset = await memory.export_documents_async(src, request_context, document_ids=["doc-b"])
        meta2 = await _import_docs(memory, dst2, subset, request_context)
        assert meta2["lifecycle"]["superseded_restored"] == 1
        assert meta2["lifecycle"]["superseded_successor_missing"] == 1
        snap2 = await _snapshot(memory, dst2)
        assert snap2["units"][DUP]["succ"] == DUP_KEEPER and snap2["units"][DUP]["scope"] == "duplicate"
        assert snap2["units"][ORPHAN_SUCC]["succ"] == "<self>"
    finally:
        await _cleanup(memory, request_context, src, dst, dst2)


def _downgrade_to_v1(archive: bytes) -> bytes:
    """Rewrite a version-2 archive into the shape the old exporter produced."""
    out = io.BytesIO()
    lifecycle_keys = {"source_id", "superseded_by_id", "supersession_scope", "warm", "metadata"}
    with zipfile.ZipFile(io.BytesIO(archive)) as zin, zipfile.ZipFile(out, "w") as zout:
        for name in zin.namelist():
            if name.startswith("lifecycle/"):
                continue
            data = zin.read(name)
            if name == "manifest.json":
                m = json.loads(data)
                for key in ("lifecycle_format", "superseded_count", "warm_count", "invalidated_count", "tombstone_count", "source_embedding_stamp"):
                    m.pop(key, None)
                m["schema_version"] = 1
                data = json.dumps(m).encode()
            elif name.startswith("documents/"):
                d = json.loads(data)
                for fact in d["facts"]:
                    for key in lifecycle_keys - {"metadata"}:
                        fact.pop(key, None)
                data = json.dumps(d).encode()
            elif name == "observations.json":
                obs = json.loads(data)
                for o in obs:
                    for key in lifecycle_keys:
                        o.pop(key, None)
                data = json.dumps(obs).encode()
            zout.writestr(name, data)
    return out.getvalue()


@pytest.mark.asyncio
@pytest.mark.memory_backend_incompatible
async def test_version_1_archive_still_imports_as_all_current(memory, request_context):
    src, dst = _unique_bank("lc_v1_src"), _unique_bank("lc_v1_dst")
    try:
        backend = await _build_source(memory, request_context, src)
        async with acquire_with_retry(backend) as conn:
            archive = await export_bank(conn, src)
        legacy = _downgrade_to_v1(archive)
        assert parse_bank_archive(legacy).manifest.schema_version == LEGACY_SCHEMA_VERSION

        result = await memory.import_bank_async(legacy, request_context, target_bank_id=dst)
        assert result.facts_imported >= 8 and result.observations_imported >= 4
        assert result.lifecycle.superseded_restored == 0 and result.lifecycle.warm_restored == 0
        assert result.lifecycle.invalidated_imported == 0 and result.lifecycle.tombstones_imported == 0
        snap = await _snapshot(memory, dst)
        # the old behaviour: no chain -> every unit current (documented, and why v2 exists)
        assert all(u["succ"] is None for u in snap["units"].values())
        assert snap["invalidated"] == {} and snap["tombstones"] == [] and snap["warm"] == {}
        # a document-only version-1 archive as well
        docs_only = _plain_archive([_doc("doc-z", ["Quiet Pond fish count was twelve"])])
        meta = await _import_docs(memory, _unique_bank("lc_v1_docs"), docs_only, request_context)
        assert meta["facts_imported"] == 1
    finally:
        await _cleanup(memory, request_context, src, dst)


@pytest.mark.asyncio
@pytest.mark.memory_backend_incompatible
async def test_switch_off_writes_the_old_layout(memory, request_context, monkeypatch):
    src = _unique_bank("lc_off_src")
    try:
        backend = await _build_source(memory, request_context, src)
        monkeypatch.setenv("EVOLVING_PROFILE_API_TRANSFER_LIFECYCLE", "0")
        async with acquire_with_retry(backend) as conn:
            archive = await export_bank(conn, src)
        parsed = parse_bank_archive(archive)
        assert parsed.manifest.schema_version == LEGACY_SCHEMA_VERSION and parsed.manifest.lifecycle_format == 0
        assert parsed.lifecycle_rows == {}
        with zipfile.ZipFile(io.BytesIO(archive)) as zf:
            doc = json.loads(zf.read("documents/000000.json"))
        assert all(f.get("source_id") is None and f.get("superseded_by_id") is None for f in doc["facts"])
    finally:
        await _cleanup(memory, request_context, src)


def test_remap_ids_in_text_only_touches_known_ids():
    known, unknown = str(uuid.uuid4()), str(uuid.uuid4())
    new = str(uuid.uuid4())
    text = f"{known}@batch-1,{unknown}@batch-2"
    assert _remap_ids_in_text(text, {known: new}) == f"{new}@batch-1,{unknown}@batch-2"
    assert _remap_ids_in_text("", {known: new}) == ""
    assert _remap_ids_in_text(text, {}) == text


def test_legacy_fact_json_parses_without_lifecycle_fields():
    fact = TransferFact.model_validate({"text": "Old archive fact about a pond", "fact_type": "world"})
    assert fact.source_id is None and fact.superseded_by_id is None and fact.warm is None


@pytest.mark.asyncio
@pytest.mark.memory_backend_incompatible
async def test_rerun_after_interrupted_import_restores_pointers_of_skipped_documents(memory, request_context, monkeypatch):
    """Review uncertainty 1: documents imported, lifecycle restore never ran (interrupted). Re-running
    the same archive with ``skip`` skips every document but still restores their chain pointers."""
    src, dst = _unique_bank("lc_resume_src"), _unique_bank("lc_resume_dst")
    try:
        await _build_source(memory, request_context, src)
        full = await memory.export_documents_async(src, request_context, include_observations=True)
        monkeypatch.setenv("EVOLVING_PROFILE_API_TRANSFER_LIFECYCLE", "0")  # stands in for the interruption
        await _import_docs(memory, dst, full, request_context)
        snap = await _snapshot(memory, dst)
        assert snap["units"][A]["succ"] is None  # everything current, as after the interrupted run

        monkeypatch.setenv("EVOLVING_PROFILE_API_TRANSFER_LIFECYCLE", "1")
        meta = await _import_docs(memory, dst, full, request_context)
        assert meta["lifecycle"]["units_recovered_from_skipped"] >= 4
        snap = await _snapshot(memory, dst)
        assert snap["units"][A]["succ"] == B and snap["units"][B]["succ"] == C and snap["units"][C]["succ"] is None
        assert snap["units"][DUP]["succ"] == DUP_KEEPER
    finally:
        await _cleanup(memory, request_context, src, dst)
