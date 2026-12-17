"""mark_host_generated_sources: dry-run, apply, resume, rollback, quote trace. All data is fictional."""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from pathlib import Path

import asyncpg
import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "mark_host_generated_sources.py"
spec = importlib.util.spec_from_file_location("mark_host_generated_sources", TOOL)
tool = importlib.util.module_from_spec(spec)
sys.modules["mark_host_generated_sources"] = tool
spec.loader.exec_module(tool)

REPO = Path(__file__).resolve().parents[2]
BANK = "test_hgs_bank"
SUMMARY = "This session is being continued from a previous conversation that ran out of context.\n\n1. 虚构摘要里独有的结论甲乙丙丁"


async def conn_for(url):
    return await asyncpg.connect(url.replace("postgresql+asyncpg", "postgresql"), statement_cache_size=0)


async def reset(conn):
    await conn.execute("DELETE FROM memory_units WHERE bank_id = $1", BANK)
    await conn.execute("DELETE FROM documents WHERE bank_id = $1", BANK)
    await conn.execute(
        "INSERT INTO banks (bank_id, name) VALUES ($1, $1) ON CONFLICT DO NOTHING", BANK
    )


async def doc(conn, doc_id, text="[]"):
    await conn.execute("INSERT INTO documents (id, bank_id, original_text) VALUES ($1, $2, $3)", doc_id, BANK, text)


async def unit(conn, doc_id, text, metadata, fact_type="experience"):
    return str(
        await conn.fetchval(
            "INSERT INTO memory_units (bank_id, document_id, text, fact_type, metadata) VALUES ($1,$2,$3,$4,$5::jsonb) RETURNING id",
            BANK, doc_id, text, fact_type, json.dumps(metadata),
        )
    )


async def snapshot(conn, ids):
    rows = await conn.fetch(
        "SELECT id::text, text, fact_type, metadata, embedding::text AS emb, updated_at, superseded_by_id::text AS sup, document_id "
        "FROM memory_units WHERE id = ANY($1::uuid[]) ORDER BY id", ids)
    out = {}
    for r in rows:
        d = dict(r)
        d["metadata"] = json.loads(d["metadata"]) if isinstance(d["metadata"], str) else d["metadata"]
        out[d["id"]] = d
    return out


def args(url, db, tmp_path, *extra):
    return tool.parse_args(["--dsn", url, "--bank-id", BANK, *extra])


@pytest.fixture
async def world(pg0_db_url, tmp_path):
    conn = await conn_for(pg0_db_url)
    await reset(conn)
    await doc(conn, "doc-a")
    await doc(conn, "doc-b")
    ids = {}
    ids["user"] = await unit(conn, "doc-a", "虚构事实一", {"source_role": "user", "statement_kind": "user_statement", "independent_user_evidence": True})
    ids["legacy"] = await unit(conn, "doc-a", "虚构事实二", {})
    ids["assistant"] = await unit(conn, "doc-b", "虚构事实三", {"source_role": "assistant"})
    ids["repetition"] = await unit(conn, "doc-b", "虚构事实四", {"statement_kind": "source_repetition", "source_role": "user"})
    ids["system"] = await unit(conn, "doc-b", "虚构观察", {"ep_source_authority": "system_inferred", "keep": "x"}, fact_type="observation")
    ids["stored"] = await unit(conn, "doc-b", "虚构事实五", {"ep_source_authority": "user_confirmed", "ep_source_authority_basis": "manual", "keep": "y"})
    ids["bystander"] = await unit(conn, "doc-b", "不在清单里", {"source_role": "user"})
    listed = [{"unit_id": ids[k], "document_id": "doc-a" if k in ("user", "legacy") else "doc-b"} for k in
              ("user", "legacy", "assistant", "repetition", "system", "stored")]
    lst = tmp_path / "list.json"
    lst.write_text(json.dumps({"units": listed + [{"unit_id": str(uuid.uuid4()), "document_id": "doc-x"}]}))
    yield conn, ids, lst
    await conn.execute("DELETE FROM memory_units WHERE bank_id = $1", BANK)
    await conn.execute("DELETE FROM documents WHERE bank_id = $1", BANK)
    await conn.close()


@pytest.mark.asyncio
async def test_dry_run_writes_nothing_and_counts_migrations(world, pg0_db_url, tmp_path):
    conn, ids, lst = world
    before = await snapshot(conn, list(ids.values()))
    rep = await tool.run(args(pg0_db_url, None, tmp_path, "--list", str(lst)))
    assert rep["mode"] == "dry-run" and rep["units_selected"] == 7 and rep["units_would_mark"] == 6
    assert rep["skipped"] == {"missing": 1}
    assert rep["authority_migration"] == {
        "assistant_unconfirmed -> assistant_unconfirmed": 1,
        "external_text -> assistant_unconfirmed": 1,
        "system_inferred -> system_inferred": 1,
        "unknown_legacy -> assistant_unconfirmed": 1,
        "user_confirmed -> assistant_unconfirmed": 1,
        "user_stated -> assistant_unconfirmed": 1,
    }
    assert rep["would_write_stored_authority"] == 5 and rep["would_lower_authority_rank"] == 3
    assert await snapshot(conn, list(ids.values())) == before


@pytest.mark.asyncio
async def test_apply_lowers_never_raises_and_rollback_restores_every_field(world, pg0_db_url, tmp_path):
    conn, ids, lst = world
    before = await snapshot(conn, list(ids.values()))
    manifest = tmp_path / "m.jsonl"
    rep = await tool.run(args(pg0_db_url, None, tmp_path, "--list", str(lst), "--apply", "--expect-db", await conn.fetchval("select current_database()"), "--manifest", str(manifest)))
    assert rep["units_marked_this_run"] == 6 and rep["authority_written_this_run"] == 5 and rep["complete"]
    after = await snapshot(conn, list(ids.values()))
    batch = rep["batch_id"]
    for key in ("user", "legacy", "stored", "assistant", "repetition"):
        md = after[ids[key]]["metadata"]
        assert md["ep_source_authority"] == "assistant_unconfirmed" and md["ep_source_authority_basis"] == "host_generated_source"
    assert after[ids["stored"]]["metadata"]["ep_host_generated_prior"] == {"ep_source_authority": "user_confirmed", "ep_source_authority_basis": "manual"}
    assert after[ids["system"]]["metadata"]["ep_source_authority"] == "system_inferred"  # never raised
    assert "ep_host_generated_prior" in after[ids["assistant"]]["metadata"]  # equal rank: stored so readers can see it
    assert after[ids["system"]]["metadata"]["keep"] == "x"
    for key in ids:
        a, b = after[ids[key]], before[ids[key]]
        for col in ("text", "emb", "updated_at", "sup", "document_id", "fact_type"):
            assert a[col] == b[col], (key, col)
        marked = a["metadata"].get("ep_host_generated_source") == "true"
        assert marked == (key != "bystander")
        if marked:
            assert a["metadata"]["ep_host_generated_batch"] == batch
    assert after[ids["bystander"]]["metadata"] == before[ids["bystander"]]["metadata"]
    # rollback: dry check first, then apply
    dry = await tool.run(args(pg0_db_url, None, tmp_path, "--rollback", str(manifest)))
    assert dry["mode"] == "rollback-dry-run" and dry["would_restore"] == 6
    assert await snapshot(conn, list(ids.values())) == after
    done = await tool.run(args(pg0_db_url, None, tmp_path, "--rollback", str(manifest), "--apply", "--expect-db", await conn.fetchval("select current_database()")))
    assert done["restored"] == 6
    assert await snapshot(conn, list(ids.values())) == before


@pytest.mark.asyncio
async def test_resume_after_partial_run_and_rerun_is_idempotent(world, pg0_db_url, tmp_path):
    conn, ids, lst = world
    db = await conn.fetchval("select current_database()")
    manifest = tmp_path / "m.jsonl"
    common = ["--list", str(lst), "--apply", "--expect-db", db, "--manifest", str(manifest), "--batch-size", "2"]
    first = await tool.run(args(pg0_db_url, None, tmp_path, *common, "--max-batches", "1"))
    assert 1 <= first["units_marked_this_run"] <= 2 and not first["complete"]  # one batch of 2 (may hold the vanished id)
    second = await tool.run(args(pg0_db_url, None, tmp_path, *common))
    assert first["units_marked_this_run"] + second["units_marked_this_run"] == 6 and second["complete"]
    assert second["skipped"]["already_marked_this_batch"] == first["units_marked_this_run"]
    third = await tool.run(args(pg0_db_url, None, tmp_path, *common))
    assert third["units_marked_this_run"] == 0
    marked = await conn.fetchval("SELECT count(*) FROM memory_units WHERE bank_id=$1 AND metadata->>'ep_host_generated_source'='true'", BANK)
    assert marked == 6
    undone = await tool.run(args(pg0_db_url, None, tmp_path, "--rollback", str(manifest), "--apply", "--expect-db", db))
    assert undone["restored"] == 6
    assert await conn.fetchval("SELECT count(*) FROM memory_units WHERE bank_id=$1 AND metadata ? 'ep_host_generated_source'", BANK) == 0


@pytest.mark.asyncio
async def test_unit_that_moved_or_vanished_is_skipped_and_apply_needs_the_right_db(world, pg0_db_url, tmp_path):
    conn, ids, lst = world
    await conn.execute("UPDATE memory_units SET document_id='doc-a' WHERE id=$1::uuid", ids["assistant"])  # moved from doc-b
    db = await conn.fetchval("select current_database()")
    rep = await tool.run(args(pg0_db_url, None, tmp_path, "--list", str(lst)))
    assert rep["skipped"] == {"missing": 1, "document_changed": 1} and rep["units_would_mark"] == 5
    with pytest.raises(SystemExit):
        await tool.run(args(pg0_db_url, None, tmp_path, "--list", str(lst), "--apply", "--expect-db", "not_this_db", "--manifest", str(tmp_path / "m")))
    with pytest.raises(SystemExit):
        await tool.run(args(pg0_db_url, None, tmp_path, "--list", str(lst), "--apply", "--manifest", str(tmp_path / "m")))
    assert db


@pytest.mark.asyncio
async def test_rollback_leaves_rows_changed_by_another_batch(world, pg0_db_url, tmp_path):
    conn, ids, lst = world
    db = await conn.fetchval("select current_database()")
    manifest = tmp_path / "m.jsonl"
    await tool.run(args(pg0_db_url, None, tmp_path, "--list", str(lst), "--apply", "--expect-db", db, "--manifest", str(manifest)))
    await conn.execute("UPDATE memory_units SET metadata = jsonb_set(metadata,'{ep_host_generated_batch}','\"other\"') WHERE id=$1::uuid", ids["user"])
    done = await tool.run(args(pg0_db_url, None, tmp_path, "--rollback", str(manifest), "--apply", "--expect-db", db))
    assert done["restored"] == 5 and done["not_marked_by_this_batch"] == 1


def _session(tmp_path, sid, rows):
    d = tmp_path / "sessions" / "proj"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _user(text, **extra):
    return {"type": "user", "message": {"role": "user", "content": text}, **extra}


@pytest.mark.asyncio
async def test_quote_trace_counts_only_summary_only_evidence(pg0_db_url, tmp_path):
    conn = await conn_for(pg0_db_url)
    try:
        await reset(conn)
        await doc(conn, "doc-t1", "x " + SUMMARY[:70])
        await doc(conn, "doc-t2", "x " + SUMMARY[:70])
        await doc(conn, "doc-nosession", "x " + SUMMARY[:70])
        await doc(conn, "doc-quoted-only", "我只是引用这句 This session is being continued from a previous conversation 而已")
        meta = lambda sid, q: {"session_ids": sid, "source_quote": q, "source_role": "user"}  # noqa: E731
        only = await unit(conn, "doc-t1", "二手回顾甲", meta("sess-1", "摘要里独有的结论甲乙丙丁"))
        real = await unit(conn, "doc-t1", "真实对话乙", meta("sess-1", "我真正说过的一句话"))
        both = await unit(conn, "doc-t1", "摘要引用了用户原话", meta("sess-1", "用户说过且被摘要转述的话"))
        nowhere = await unit(conn, "doc-t1", "找不到证据", meta("sess-1", "哪里都没有的证据片段"))
        noquote = await unit(conn, "doc-t1", "没有证据片段", {"session_ids": "sess-1"})
        two = await unit(conn, "doc-t2", "另一个会话的回顾", meta("sess-2", "摘要里独有的结论甲乙丙丁"))
        nosess = await unit(conn, "doc-nosession", "会话不在盘上", meta("sess-gone", "摘要里独有的结论甲乙丙丁"))
        quoted = await unit(conn, "doc-quoted-only", "只是引用", meta("sess-3", "摘要里独有的结论甲乙丙丁"))
        for sid in ("sess-1", "sess-2"):
            _session(tmp_path, sid, [_user("我真正说过的一句话"), _user("用户说过且被摘要转述的话"),
                                      _user(SUMMARY + "\n用户说过且被摘要转述的话", isCompactSummary=True), _user("后续问题")])
        _session(tmp_path, "sess-3", [_user("我真正说过的一句话")])
        lst = tmp_path / "list.json"
        lst.write_text(json.dumps({"units": [{"unit_id": only, "document_id": "doc-t1"}, {"unit_id": real, "document_id": "doc-t1"}]}))
        rep = await tool.run(args(pg0_db_url, None, tmp_path, "--list", str(lst), "--selection", "trace",
                                  "--session-root", str(tmp_path / "sessions"), "--converter-dir", str(REPO / "claude-code")))
        t = rep["trace"]
        assert t["documents_with_summary"] == 4 and t["documents_session_found"] == 3 and t["documents_session_missing"] == 1
        assert t["classes"] == {
            "summary_only": 2, "found_in_conversation": 2, "found_nowhere": 2, "no_evidence_quote": 1, "no_session_on_disk": 1}
        assert rep["units_would_mark"] == t["summary_only_units"]
        assert t["overlap_with_list"] == 1 and t["list_only"] == 1  # `real` is on the list but its quote is in the conversation
        dropped = await tool.run(args(pg0_db_url, None, tmp_path, "--list", str(lst), "--selection", "union", "--drop-contradicted",
                                      "--session-root", str(tmp_path / "sessions"), "--converter-dir", str(REPO / "claude-code")))
        assert dropped["dropped_contradicted_list_units"] == 1 and dropped["units_would_mark"] == t["summary_only_units"]
        await tool.run(args(pg0_db_url, None, tmp_path, "--list", str(lst), "--selection", "union", "--session-root", str(tmp_path / "sessions"),
                            "--converter-dir", str(REPO / "claude-code"), "--apply", "--expect-db", await conn.fetchval("select current_database()"),
                            "--manifest", str(tmp_path / "m.jsonl")))
        got = {r["id"]: json.loads(r["metadata"]) if isinstance(r["metadata"], str) else r["metadata"] for r in
               await conn.fetch("SELECT id::text, metadata FROM memory_units WHERE bank_id=$1", BANK)}
        assert got[only]["ep_host_generated_basis"] == "list+quote_trace"
        assert got[two]["ep_host_generated_basis"] == "quote_trace"
        assert got[real]["ep_host_generated_basis"] == "list"
        for uid in (both, nowhere, noquote, nosess):
            assert "ep_host_generated_source" not in got[uid]
        assert quoted in got
    finally:
        await conn.execute("DELETE FROM memory_units WHERE bank_id = $1", BANK)
        await conn.execute("DELETE FROM documents WHERE bank_id = $1", BANK)
        await conn.close()
