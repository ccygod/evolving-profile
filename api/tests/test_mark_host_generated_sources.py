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
async def test_resume_under_a_new_batch_id_is_fully_rolled_back(world, pg0_db_url, tmp_path):
    """Review B5: a resume line carries a new batch id; rollback compares each row with its own line's batch."""
    conn, ids, lst = world
    db = await conn.fetchval("select current_database()")
    manifest = tmp_path / "m.jsonl"
    common = ["--list", str(lst), "--apply", "--expect-db", db, "--manifest", str(manifest), "--batch-size", "2"]
    first = await tool.run(args(pg0_db_url, None, tmp_path, *common, "--max-batches", "1", "--batch-id", "fictional-batch-1"))
    second = await tool.run(args(pg0_db_url, None, tmp_path, *common, "--batch-id", "fictional-batch-2"))
    assert first["units_marked_this_run"] + second["units_marked_this_run"] == 6
    lines = [json.loads(ln) for ln in manifest.read_text().splitlines()]
    assert {ln["batch_id"] for ln in lines if ln["type"] == "unit"} == {"fictional-batch-1", "fictional-batch-2"}
    dry = await tool.run(args(pg0_db_url, None, tmp_path, "--rollback", str(manifest)))
    assert dry["would_restore"] == 6 and dry.get("not_marked_by_this_batch", 0) == 0
    done = await tool.run(args(pg0_db_url, None, tmp_path, "--rollback", str(manifest), "--apply", "--expect-db", db))
    assert done["restored"] == 6
    assert await conn.fetchval("SELECT count(*) FROM memory_units WHERE bank_id=$1 AND metadata ? 'ep_host_generated_source'", BANK) == 0
    log = [json.loads(ln) for ln in Path(done["rollback_log"]).read_text().splitlines()]
    assert {r["batch_id"] for r in log} == {"fictional-batch-1", "fictional-batch-2"}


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


# ------------------------------------------------------------------ round 2: summary rule, kinds, bridge_role, partial undo

def _converter():
    return tool.load_converter(REPO / "claude-code")


def _boundary():
    return {"type": "system", "subtype": "compact_boundary", "compactMetadata": {"trigger": "auto"}}


def test_summary_rule_mirrors_the_converter(tmp_path):
    conv = _converter()
    prefix = tool.COMPACT_SUMMARY_PREFIX
    rows = [
        _user("普通问题甲"),
        _user(prefix + " 无标志无边界，用户手贴", ),                       # kept: no field, no boundary
        _user(prefix + " 显式 false", isCompactSummary=False),              # denied by the flag
        _boundary(),
        _user(prefix + " 紧邻边界无标志"),                                   # summary: adjacent, no field
        _user("另一个问题"),
        _boundary(),
        {"type": "system", "subtype": "info"},                               # not a message entry: does not reset adjacency
        _user(prefix + " 边界后隔了系统行"),                                  # still adjacent
        _boundary(),
        _user("边界后第一条是普通话"),
        _user(prefix + " 边界后第二条"),                                      # not adjacent any more: kept
        _user("没有前缀但标志为真的摘要", isCompactSummary=True),              # summary: the flag alone
        _user(prefix + " 标志为真", isCompactSummary=True, isSidechain=True), # sidechain ignored
    ]
    _session(tmp_path, "s-rule", rows)
    path = tmp_path / "sessions" / "proj" / "s-rule.jsonl"
    stats = tool.Counter()
    found = tool.summary_texts(conv, path, stats)
    assert [t.removeprefix(prefix) for t in found] == [" 紧邻边界无标志", " 边界后隔了系统行", "没有前缀但标志为真的摘要"]
    assert stats == {"prefix_without_flag_kept": 2, "prefix_denied_by_flag": 1}
    # the converter itself drops exactly as many messages
    conv.read_messages(str(path))
    assert conv.read_messages.compact_summaries_skipped == len(found) == 3


def test_check_converter_refuses_a_drifted_converter():
    class Old:
        COMPACT_SUMMARY_PREFIX = tool.COMPACT_SUMMARY_PREFIX

        @staticmethod
        def read_messages(path):  # no summary skipping at all
            return []

    with pytest.raises(SystemExit):
        tool.check_converter(Old)
    tool.check_converter(_converter())  # the repaired one passes


@pytest.mark.asyncio
async def test_trace_does_not_count_a_hand_pasted_summary_sentence(pg0_db_url, tmp_path):
    """A message that merely starts with the usual sentence (no flag, no boundary) is the person's own text."""
    conn = await conn_for(pg0_db_url)
    try:
        await reset(conn)
        await doc(conn, "doc-p", "x " + SUMMARY[:70])
        pasted = tool.COMPACT_SUMMARY_PREFIX + " 手贴的这段里独有的内容丙丁戊己"
        u_pasted = await unit(conn, "doc-p", "来自手贴文字", {"session_ids": "sess-p", "source_quote": "手贴的这段里独有的内容丙丁戊己"})
        u_real = await unit(conn, "doc-p", "来自真摘要", {"session_ids": "sess-p", "source_quote": "真摘要里独有的内容庚辛壬癸"})
        _session(tmp_path, "sess-p", [_user("你好"), _user(pasted), _boundary(),
                                      _user(tool.COMPACT_SUMMARY_PREFIX + " 真摘要里独有的内容庚辛壬癸")])
        rep = await tool.run(args(pg0_db_url, None, tmp_path, "--selection", "trace", "--session-root", str(tmp_path / "sessions"),
                                  "--converter-dir", str(REPO / "claude-code")))
        t = rep["trace"]
        assert t["classes"] == {"found_in_conversation": 1, "summary_only": 1}
        assert t["summary_rule"] == {"prefix_without_flag_kept": 1}  # no parity mismatch recorded
        assert rep["units_would_mark"] == 1 and u_real and u_pasted
    finally:
        await conn.execute("DELETE FROM memory_units WHERE bank_id = $1", BANK)
        await conn.execute("DELETE FROM documents WHERE bank_id = $1", BANK)
        await conn.close()


@pytest.mark.asyncio
async def test_kind_option_is_written_and_validated(world, pg0_db_url, tmp_path):
    conn, ids, lst = world
    db = await conn.fetchval("select current_database()")
    with pytest.raises(SystemExit):
        args(pg0_db_url, None, tmp_path, "--selection", "trace", "--kind", "host_envelope")
    with pytest.raises(SystemExit):
        args(pg0_db_url, None, tmp_path, "--selection", "bridge_role", "--kind", "compact_summary")
    rep = await tool.run(args(pg0_db_url, None, tmp_path, "--list", str(lst), "--kind", "host_envelope", "--apply", "--expect-db", db,
                              "--manifest", str(tmp_path / "m.jsonl")))
    assert rep["kind"] == "host_envelope"
    md = (await snapshot(conn, [ids["user"]]))[ids["user"]]["metadata"]
    assert md["ep_host_generated_kind"] == "host_envelope" and md["ep_source_authority_basis"] == "host_generated_source"
    assert tool.default_batch_id(["a"], "list") == tool.default_batch_id(["a"], "list", "compact_summary")  # old batch ids stay stable
    assert tool.default_batch_id(["a"], "list") != tool.default_batch_id(["a"], "list", "host_envelope")


def _bridge_text(*roles):
    return "[source_record: {}]\n\n" + "\n".join(f"[role: {r}]\n内容\n[{r}:end]\n" for r in roles)


async def _bridge_doc(conn, doc_id, text, source="antigravity-ledger-bridge"):
    await conn.execute("INSERT INTO documents (id, bank_id, original_text, retain_params) VALUES ($1,$2,$3,$4::jsonb)",
                       doc_id, BANK, text, json.dumps({"metadata": {"source": source}}))


@pytest.fixture
async def bridge(pg0_db_url):
    conn = await conn_for(pg0_db_url)
    await reset(conn)
    await _bridge_doc(conn, "br-asst", _bridge_text("assistant", "assistant"))
    await _bridge_doc(conn, "br-mixed", _bridge_text("user", "assistant"), source="doubao-ledger-bridge")
    await _bridge_doc(conn, "br-bare", "没有任何角色块的文本")
    await _bridge_doc(conn, "plain-doc", _bridge_text("assistant"), source="claude-code")  # not a bridge document
    bm = {"source": "antigravity-ledger-bridge"}
    ids = {
        "a1": await unit(conn, "br-asst", "已完成部署并验证通过", bm),
        "a2": await unit(conn, "br-asst", "Assistant ran the check", bm),
        "b1": await unit(conn, "br-mixed", "助手建议先备份再升级", bm),
        "b2": await unit(conn, "br-mixed", "assistant 说过需要重启", bm),
        "b3": await unit(conn, "br-mixed", "智能体已改写配置", bm),
        "c1": await unit(conn, "br-mixed", "用户计划下周出差", bm),
        "bare": await unit(conn, "br-bare", "助手无角色块文档里的单元", bm),
        "has_role": await unit(conn, "br-asst", "已有角色的单元", {**bm, "source_role": "assistant"}),
        "stored": await unit(conn, "br-asst", "已有存储等级", {**bm, "ep_source_authority": "user_confirmed"}),
        "plain": await unit(conn, "plain-doc", "非桥接文档", {"source": "claude-code"}),
    }
    yield conn, ids
    await conn.execute("DELETE FROM memory_units WHERE bank_id = $1", BANK)
    await conn.execute("DELETE FROM documents WHERE bank_id = $1", BANK)
    await conn.close()


@pytest.mark.asyncio
async def test_bridge_role_tiers_dry_run_apply_and_rollback(bridge, pg0_db_url, tmp_path):
    conn, ids = bridge
    db = await conn.fetchval("select current_database()")
    everything = list(ids.values())
    before = await snapshot(conn, everything)
    rep = await tool.run(args(pg0_db_url, None, tmp_path, "--selection", "bridge_role", "--sample", "2"))
    t = rep["bridge"]["tiers"]
    assert rep["mode"] == "dry-run" and rep["kind"] == "bridge_assistant"
    assert rep["bridge"]["documents"] == 3 and rep["bridge"]["documents_by_shape"] == {"no_user_block": 1, "has_user_block": 1, "no_role_blocks": 1}
    assert rep["bridge"]["units_skipped"] == {"has_source_role": 1, "has_stored_authority": 1}
    assert (t["a_no_user_block"]["units"], t["b_voice_prefix"]["units"], t["c_mixed_untouched"]["units"],
            t["d_document_without_role_blocks"]["units"]) == (2, 3, 1, 1)
    assert [t[k]["selected"] for k in ("a_no_user_block", "b_voice_prefix", "c_mixed_untouched")] == [True, False, False]
    assert rep["units_would_mark"] == 2 and len(t["a_no_user_block"]["sample_unit_ids"]) == 2
    # the read path already judges every bridge unit as the assistant's own statement (relay source / "助手" subject)
    assert t["a_no_user_block"]["read_time_assistant_unconfirmed"] == 2 and t["c_mixed_untouched"]["read_time_assistant_unconfirmed"] == 1
    assert set(t["b_voice_prefix"]["read_time_by_level_and_basis"]) <= {
        "assistant_unconfirmed (text:assistant_subject)", "assistant_unconfirmed (source:relay_unattributed)"}
    assert "助手" not in json.dumps(rep, ensure_ascii=False)  # ids only, no text
    assert await snapshot(conn, everything) == before
    # tier a only
    manifest = tmp_path / "m.jsonl"
    done = await tool.run(args(pg0_db_url, None, tmp_path, "--selection", "bridge_role", "--apply", "--expect-db", db, "--manifest", str(manifest)))
    assert done["units_marked_this_run"] == 2
    after = await snapshot(conn, everything)
    for k in ("a1", "a2"):
        md = after[ids[k]]["metadata"]
        assert md["ep_source_authority"] == "assistant_unconfirmed" and md["ep_source_authority_basis"] == "bridge_no_user_block"
        assert md["ep_host_generated_kind"] == "bridge_assistant" and md["ep_host_generated_basis"] == "no_user_block"
    for k in set(ids) - {"a1", "a2"}:
        assert after[ids[k]] == before[ids[k]], k
    # then tier b as well: tier a is skipped (already marked), b gets basis text_prefix
    m2 = tmp_path / "m2.jsonl"
    more = await tool.run(args(pg0_db_url, None, tmp_path, "--selection", "bridge_role", "--include-voice-prefix", "--apply", "--expect-db", db, "--manifest", str(m2)))
    assert more["units_marked_this_run"] == 3 and more["skipped"] == {}
    mid = await snapshot(conn, everything)
    for k in ("b1", "b2", "b3"):
        assert mid[ids[k]]["metadata"]["ep_host_generated_basis"] == "text_prefix"
        assert mid[ids[k]]["metadata"]["ep_source_authority_basis"] == "text_prefix"
    assert mid[ids["c1"]] == before[ids["c1"]] and mid[ids["bare"]] == before[ids["bare"]]
    for key in ids:
        for col in ("text", "emb", "updated_at", "sup", "document_id"):
            assert mid[ids[key]][col] == before[ids[key]][col]
    # undo both batches
    for m in (m2, manifest):
        await tool.run(args(pg0_db_url, None, tmp_path, "--rollback", str(m), "--apply", "--expect-db", db))
    assert await snapshot(conn, everything) == before


@pytest.mark.asyncio
async def test_bridge_role_skips_a_unit_that_gained_a_role_before_the_write(bridge, pg0_db_url, tmp_path):
    conn, ids = bridge
    db = await conn.fetchval("select current_database()")
    real_select = tool.select_candidates

    async def late(conn_, a):
        out = await real_select(conn_, a)
        await conn.execute("UPDATE memory_units SET metadata = metadata || '{\"source_role\":\"user\"}'::jsonb WHERE id=$1::uuid", ids["a1"])
        return out

    tool.select_candidates = late
    try:
        rep = await tool.run(args(pg0_db_url, None, tmp_path, "--selection", "bridge_role", "--apply", "--expect-db", db, "--manifest", str(tmp_path / "m.jsonl")))
    finally:
        tool.select_candidates = real_select
    assert rep["units_marked_this_run"] == 1 and rep["skipped"] == {"role_or_authority_appeared": 1}


@pytest.mark.asyncio
async def test_compare_manifest_and_partial_rollback_by_unit_list(world, pg0_db_url, tmp_path):
    conn, ids, lst = world
    db = await conn.fetchval("select current_database()")
    manifest = tmp_path / "m.jsonl"
    await tool.run(args(pg0_db_url, None, tmp_path, "--list", str(lst), "--apply", "--expect-db", db, "--manifest", str(manifest)))
    marked = await snapshot(conn, list(ids.values()))
    # today's list no longer holds two of the six units
    smaller = tmp_path / "smaller.json"
    keep = [ids["user"], ids["legacy"], ids["assistant"], ids["system"]]
    smaller.write_text(json.dumps({"units": [{"unit_id": u} for u in keep]}))
    revoke = tmp_path / "revoke.txt"
    rep = await tool.run(args(pg0_db_url, None, tmp_path, "--list", str(smaller), "--compare-manifest", str(manifest), "--revoke-out", str(revoke)))
    rc = rep["recheck"]
    assert rc["manifest_units"] == 6 and rc["still_selected"] == 4 and rc["no_longer_selected"] == 2
    assert set(revoke.read_text().split()) == {ids["repetition"], ids["stored"]}
    assert await snapshot(conn, list(ids.values())) == marked  # read-only
    # partial rollback: dry first
    dry = await tool.run(args(pg0_db_url, None, tmp_path, "--rollback", str(manifest), "--only-units", str(revoke)))
    assert dry["mode"] == "rollback-dry-run" and dry["units_in_scope"] == 2 and dry["would_restore"] == 2
    assert await snapshot(conn, list(ids.values())) == marked
    with pytest.raises(SystemExit):
        await tool.run(args(pg0_db_url, None, tmp_path, "--rollback", str(manifest), "--only-units", str(revoke), "--apply", "--expect-db", "nope"))
    done = await tool.run(args(pg0_db_url, None, tmp_path, "--rollback", str(manifest), "--only-units", str(revoke), "--apply", "--expect-db", db))
    assert done["restored"] == 2 and done["units_in_manifest"] == 6
    after = await snapshot(conn, list(ids.values()))
    original_stored = after[ids["stored"]]["metadata"]
    assert original_stored == {"ep_source_authority": "user_confirmed", "ep_source_authority_basis": "manual", "keep": "y"}
    assert "ep_host_generated_source" not in after[ids["repetition"]]["metadata"]
    for k in ("user", "legacy", "assistant", "system"):
        assert after[ids[k]] == marked[ids[k]]  # the four others stay marked
    log = [json.loads(ln) for ln in Path(done["rollback_log"]).read_text().splitlines()]
    assert {r["unit_id"] for r in log} == {ids["repetition"], ids["stored"]} and all(r["type"] == "rolled_back" for r in log)
    # the full rollback afterwards restores the four that are left and ignores the two already undone
    rest = await tool.run(args(pg0_db_url, None, tmp_path, "--rollback", str(manifest), "--apply", "--expect-db", db))
    assert rest["restored"] == 4 and rest["not_marked_by_this_batch"] == 2


@pytest.mark.asyncio
async def test_named_bridge_source_files_pure_documents_by_speaker_and_rolls_back(bridge, pg0_db_url, tmp_path):
    conn, old = bridge
    src = "workbuddy-session-bridge"
    await _bridge_doc(conn, "wb-asst", _bridge_text("assistant"), source=src)
    await _bridge_doc(conn, "wb-user", _bridge_text("user", "user"), source=src)
    await _bridge_doc(conn, "wb-recap", "[role: user]\n<cb_summary>回顾</cb_summary>\n[user:end]\n", source=src)
    await _bridge_doc(conn, "wb-mixed", _bridge_text("user", "assistant"), source=src)
    m = {"source": src}
    ids = {
        "asst": await unit(conn, "wb-asst", "已导出报表", m),
        "user": await unit(conn, "wb-user", "报表每月五号前交", m),
        "user_role": await unit(conn, "wb-user", "已有角色", {**m, "source_role": "user"}),
        "user_voice": await unit(conn, "wb-user", "助手需要先备份", m),
        "recap": await unit(conn, "wb-recap", "回顾里的事实", m),
        "mixed": await unit(conn, "wb-mixed", "报表用表格格式", m),
        "mixed_voice": await unit(conn, "wb-mixed", "助手报告导出完成", m),
    }
    db = await conn.fetchval("select current_database()")
    everything = [*ids.values(), *old.values()]
    before = await snapshot(conn, everything)
    opts = ("--selection", "bridge_role", "--bridge-source", src, "--include-voice-prefix", "--include-user-only")
    rep = await tool.run(args(pg0_db_url, None, tmp_path, *opts))
    assert {k: v["units"] for k, v in rep["bridge"]["tiers"].items()} == {
        "a_no_user_block": 1, "b_voice_prefix": 1, "c_mixed_untouched": 1, "d_document_without_role_blocks": 0,
        "u_user_only": 1, "u_conflict_untouched": 2}
    assert rep["authority_migration"] == {"assistant_unconfirmed -> assistant_unconfirmed": 1,
                                          "unknown_legacy -> assistant_unconfirmed": 1, "unknown_legacy -> user_confirmed": 1}
    assert await snapshot(conn, everything) == before
    manifest = tmp_path / "wb.jsonl"
    done = await tool.run(args(pg0_db_url, None, tmp_path, *opts, "--apply", "--expect-db", db, "--manifest", str(manifest)))
    assert done["units_marked_this_run"] == 3
    after = await snapshot(conn, everything)
    said = {k: after[u]["metadata"].get("ep_source_authority") for k, u in ids.items()}
    assert said == {"asst": "assistant_unconfirmed", "mixed_voice": "assistant_unconfirmed", "user": "user_confirmed",
                    "user_role": None, "user_voice": None, "recap": None, "mixed": None}
    assert "ep_host_generated_source" not in after[ids["user"]]["metadata"]          # the user's words are not host text
    assert all(after[u] == before[u] for u in old.values())                          # other bridges are out of scope
    again = await tool.run(args(pg0_db_url, None, tmp_path, *opts))
    assert again["units_would_mark"] == 0
    undone = await tool.run(args(pg0_db_url, None, tmp_path, "--rollback", str(manifest), "--apply", "--expect-db", db))
    assert undone["restored"] == 3 and await snapshot(conn, everything) == before
