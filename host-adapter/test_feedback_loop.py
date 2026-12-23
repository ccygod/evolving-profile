"""反馈闭环：记忆使用判断、纠正归因、记分与排序、整链查询。样例全部自编。"""
import datetime as dt
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
for p in (str(HERE), str(HERE / "lib")):
    if p not in sys.path:
        sys.path.insert(0, p)

from lib import memory_use as MU  # noqa: E402
from lib import outcome_signals as osig  # noqa: E402
from lib import recall_delivery as rd  # noqa: E402
from lib import turn_chain as TC  # noqa: E402
from lib import utility_rootcause as RC  # noqa: E402
from lib.utility_config import load_config  # noqa: E402
from lib.utility_credits import CreditStore, UtilityLookup  # noqa: E402

PORT = {"id": "mem-port-0001", "text": "用户要求预览服务统一放在青松网关的内网入口，不走公网。"}
OTHER = {"id": "mem-tea-0002", "text": "用户喜欢把周报写成三段，第一段先说结论。"}
SAID = "你之前要求过，预览服务统一放在青松网关的内网入口，所以我照这个配。"


def _judge(answer, items=(PORT, OTHER), known=()):
    return {r["id"]: r for r in MU.judge(answer, list(items), MU.Elsewhere(known))}


def test_restated_memory_counts_as_used_and_others_do_not():
    rows = _judge(SAID)
    assert rows[PORT["id"]]["verdict"] == "stated" and not rows[PORT["id"]]["shared"]
    assert rows[OTHER["id"]]["verdict"] == "none"


def test_same_content_in_prompt_or_tool_output_is_not_credited_to_memory():
    rows = _judge(SAID, known=["帮我看看：预览服务统一放在青松网关的内网入口，对吗"])
    assert rows[PORT["id"]]["verdict"] == "elsewhere"


def test_overlap_without_attribution_is_only_possible():
    assert _judge("预览服务统一放在青松网关的内网入口，已经配好。")[PORT["id"]]["verdict"] == "possible"
    assert _judge("我之前把预览服务统一放在青松网关的内网入口。")[PORT["id"]]["verdict"] == "possible"  # 助手说自己


def test_product_name_containing_the_word_memory_is_not_a_cue():
    assert not MU.CUE.search("目录里有多维记忆中枢项目") and MU.CUE.search("按记忆中的约定")


def test_cited_id_and_shared_content():
    assert _judge("已回读来源 mem-port-0001。")[PORT["id"]]["verdict"] == "cited"
    twin = {"id": "mem-port-0003", "text": PORT["text"] + "补充说明。"}
    rows = _judge(SAID, items=(PORT, twin))
    assert rows[PORT["id"]]["shared"] and rows[twin["id"]]["shared"]


def _passive(text, *, verdict="stated", shared=False, pattern="wrong", signal="correction", answer=SAID, **kw):
    memory = {**PORT, "verdict": verdict, "shared": shared, "evidence": ["预览服务统一放在青松网关的内网入口"]}
    return RC.classify_passive(signal_type=signal, pattern=pattern, correction_text=text, answer_text=answer, memories=[memory], **kw)


def test_memory_fault_needs_use_error_and_mention():
    hit = _passive("不对，青松网关早就停用了")
    assert hit["cause"] == RC.MEMORY and hit["memory_id"] == PORT["id"] and hit["scored"]
    for case in (_passive("不对，表格列宽有问题"),                                   # 没提到那处内容
                 _passive("不对，青松网关早就停用了", verdict="possible"),              # 用没用到不确定
                 _passive("不对，青松网关早就停用了", shared=True),                    # 归不到单条
                 _passive("青松网关那页重做一遍", pattern="redo")):                    # 要求重做，不是事实错
        assert case["cause"] == RC.UNDETERMINED and case["memory_id"] is None and not case["scored"]


def test_changed_mind_and_tool_error_never_blame_memory():
    assert _passive("不对，青松网关先不用了，换成别的", answer="好的，已经处理完毕。")["cause"] == RC.USER_CHANGED_MIND
    assert not _passive("不对，青松网关我改主意了")["scored"]
    assert _passive("不对，青松网关早就停用了", tool_error_class="timeout")["cause"] == RC.REASONING_OR_TOOL


def _transcript(tmp_path, reply):
    rows = [("user", "把预览服务配一下吧，按老规矩来"), ("assistant", SAID), ("user", reply), ("assistant", "明白，我改。")]
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join(json.dumps({
        "type": role, "sessionId": "s1", "cwd": "/project", "uuid": f"u{i}", "promptId": f"p{i // 2}",
        "timestamp": f"2026-12-0{1 + i // 2}T01:0{i}:00Z", "message": {"role": role, "content": text}}, ensure_ascii=False)
        for i, (role, text) in enumerate(rows)), encoding="utf-8")
    return [("claude_native", "claude-code", str(path))], osig.prompt_fingerprint(rows[0][1])


def _run(tmp_path, reply, conn=None, store=None):
    sources, fp = _transcript(tmp_path, reply)
    conn = conn or osig.connect(tmp_path / "signals.sqlite")
    store = store or CreditStore(tmp_path / "credits.sqlite")
    stats = osig.extract(conn, sources, ingress={("s1", fp): "check-1"}, delivered={"check-1": [PORT, OTHER]}, credits=store,
                         force=True, git_lookup=lambda *a: None)
    assert "attribution_failed" not in stats
    return conn, store, stats


def test_extract_fills_root_cause_and_credits_once(tmp_path):
    conn, store, stats = _run(tmp_path, "不对，青松网关早就停用了")
    assert stats["attribution"]["memory_faults"] == 1
    row = conn.execute("SELECT * FROM signals WHERE type='correction'").fetchone()
    assert (row["root_cause"], row["root_cause_by"]) == ("rule_wrong", osig.AUTO_BY)
    assert conn.execute("SELECT verdict FROM memory_use WHERE memory_id=?", (PORT["id"],)).fetchone()[0] == "stated"
    _run(tmp_path, "不对，青松网关早就停用了", conn, store)  # 重跑不重复记分
    events = store.events()
    assert [(e["memory_id"], e["scope"], e["score"]) for e in events] == [(PORT["id"], "correction", -1)]
    assert events[0]["at"].startswith("2026-12-0")  # 按纠正发生的时间衰减，不按入库时间


def test_ordinary_complaint_leaves_memory_alone_and_manual_label_wins(tmp_path):
    conn, store, _ = _run(tmp_path, "不对，这页排版太挤")
    row = conn.execute("SELECT * FROM signals WHERE type='correction'").fetchone()
    assert row["root_cause"] == "undetermined" and not store.events()
    osig.set_root_cause(conn, row["id"], "not_followed")
    _run(tmp_path, "不对，这页排版太挤", conn, store)
    assert conn.execute("SELECT root_cause FROM signals WHERE id=?", (row["id"],)).fetchone()[0] == "not_followed"


def test_manual_relabel_revokes_the_credit(tmp_path):
    import importlib.util
    conn, store, _ = _run(tmp_path, "不对，青松网关早就停用了")
    sid = conn.execute("SELECT id FROM signals WHERE type='correction'").fetchone()[0]
    spec = importlib.util.spec_from_file_location("outcome_signals_cli", HERE / "outcome-signals.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    assert cli.main(["--db", str(tmp_path / "signals.sqlite"), "root-cause", sid, "not_rule", "--credits-db", str(tmp_path / "credits.sqlite")]) == 0
    assert store.events() == []


def _lookup(tmp_path, *ages, **override):
    store = CreditStore(tmp_path / "c.sqlite")
    now = dt.datetime.now(dt.timezone.utc)
    for i, age in enumerate(ages):
        store.record_event(task={"task_id": f"os-{i}"}, memory_id="b", family="claude", delta=-1, basis="user_correction", stable=False,
                           scope="correction", root_cause="memory", gate_note="", batch_id="t", at=(now - dt.timedelta(days=age)).isoformat())
    cfg = load_config()
    assert cfg["correction_ranking"]["enabled"] is False  # shipped as records only until attribution is proven
    cfg["correction_ranking"].update({"enabled": True, **override})
    return store, UtilityLookup(store.path, cfg)


def test_penalty_is_small_decays_and_is_capped(tmp_path):
    _, one = _lookup(tmp_path, 0)
    assert one.correction_multiplier("b") == pytest.approx(0.92, abs=1e-3) and one.correction_multiplier("a") == 1.0
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)
    assert one.correction_multiplier("b", later) == pytest.approx(0.96, abs=1e-3)
    (tmp_path / "x").mkdir()
    _, many = _lookup(tmp_path / "x", 0, 0, 0, 0)
    assert many.correction_multiplier("b") == pytest.approx(0.85)


def test_ranking_moves_only_the_corrected_memory_and_can_be_switched_off(tmp_path):
    rows = [{"id": i, "scores": {"final": s}} for i, s in (("a", 1.0), ("b", 0.99), ("c", 0.95), ("d", 0.80))]
    store, lookup = _lookup(tmp_path, 0)
    with ThreadPoolExecutor(2) as pool:  # 主动检索按分面开线程
        got = list(pool.map(lambda _: rd.rank_by_corrections(rows, lookup=lookup), range(4)))
    assert all([r["id"] for r in g] == ["a", "c", "b", "d"] for g in got)
    store.revoke_task("os-0")
    assert rd.rank_by_corrections(rows, lookup=lookup) is rows
    (tmp_path / "y").mkdir()
    assert rd.rank_by_corrections(rows, lookup=_lookup(tmp_path / "y", 0, enabled=False)[1]) is rows
    assert rd.rank_by_corrections(rows, env={rd.ENV_UTILITY_ANNOTATE: "0"}) is rows


def test_nightly_ablation_scores_do_not_move_ranking(tmp_path):
    store = CreditStore(tmp_path / "c.sqlite")
    store.record_event(task={"task_id": "k1"}, memory_id="b", family="claude", delta=-1, basis="judge", stable=True, scope="drop",
                       root_cause="memory", gate_note="", batch_id="n")
    assert UtilityLookup(store.path, load_config()).correction_multiplier("b") == 1.0


def _state(tmp_path):
    audit = tmp_path / "audit"
    (audit / "turn-traces").mkdir(parents=True)

    def put(name, *rows):
        (audit / name).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    put("prompt-ingress.jsonl", {"hook_invocation_id": "chk-000001", "at": "1", "prompt_preview": "配一下"}, {"hook_invocation_id": "chk-000002"})
    put("query-controller.jsonl", {"event": "recall", "query_id": "qry-000001", "hook_invocation_id": "chk-000001", "result_count": 2})
    put("recall-semantic.jsonl", {"check_id": "chk-000001", "relevance_admitted_count": 2}, {"relevance_admitted_count": 9})
    put("memory-effectiveness.jsonl",
        {"stage": "injection", "query_id": "qry-000001", "hook_invocation_id": "chk-000001", "injected_ids": [PORT["id"]],
         "injected_items": [{"id": PORT["id"], "text_preview": PORT["text"]}]},
        {"stage": "answer", "query_id": "qry-000001", "answer_chars": 30})
    put("turn-traces/2026-12-01.jsonl", {"kind": "injection", "check_id": "chk-000001", "query_id": "qry-000001", "injected_ids": [PORT["id"]]},
        {"kind": "tool_call", "check_id": "chk-000001", "tool": "read_source", "tool_call_id": "t1"})
    return tmp_path


def test_chain_joins_every_stage_from_either_id(tmp_path):
    root = _state(tmp_path)
    for identifier in ("chk-000001", "qry-000001"):
        chain = TC.load_chain(identifier, root=root)
        assert chain["check_id"] == "chk-000001" and chain["query_ids"] == ["qry-000001"]
        assert {k: len(v) for k, v in chain["stages"].items()} == {
            "prompt": 1, "retrieval": 2, "delivery": 2, "tool_calls": 1, "answer": 1, "memory_use": 0, "correction": 0}
    assert TC.load_chain("nothing-here", root=root)["missing"] == list(TC.STAGES)
    assert not (root / "eval").exists()  # 只读：查询不建库


def test_delivered_memories_reads_text_by_check_id(tmp_path):
    root = _state(tmp_path)
    assert TC.delivered_memories({"chk-000001", "chk-000002"}, audit=root / "audit") == {"chk-000001": [PORT]}


def test_hook_audit_rows_carry_the_turn_ids(tmp_path, monkeypatch):
    import recall
    monkeypatch.setattr(recall, "CURRENT_HOOK_INPUT", {"hook_invocation_id": "chk-9", "session_id": "s9"})
    monkeypatch.setattr(recall, "is_shadow_replay", lambda: False)
    target = tmp_path / "recall-semantic.jsonl"
    recall.append_recall_audit({"semanticAuditPath": str(target)}, {"query_id": "q9", "primary_results": 1})
    row = json.loads(target.read_text(encoding="utf-8"))
    assert (row["check_id"], row["session_id"], row["query_id"]) == ("chk-9", "s9", "q9")
    saved = []
    monkeypatch.setattr(recall, "write_state", lambda name, value: saved.append(value))
    recall.persist_hook_state("last_recall-x.json", {"query_id": "q9"})
    recall.persist_hook_state("last_recall-x.json", {"query_id": "q8", "correction_feedback_submitted": True})
    assert saved[0]["hook_invocation_id"] == "chk-9" and "hook_invocation_id" not in saved[1]
