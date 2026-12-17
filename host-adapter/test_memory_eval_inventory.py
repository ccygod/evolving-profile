"""评测运行器的盘点题与状态反转题判分（D8/E1）。全部用虚构题与假读取函数，不连服务、不调模型。"""
import json

from lib import memory_eval as me


def q(**over):
    base = {"id": "t-1", "group": "dev", "kind": "fact", "question": "虚构：小橘的生日是哪天？", "as_of": None,
            "expected": {"answer": "三月三日", "must_include": ["三月三日"], "must_not_include": [], "source_ids": ["mem-1"]},
            "check": "contains", "tool": "user_recall", "origin": {"type": "manual", "ref": "fx"}, "needs_memory": True, "notes": ""}
    exp = over.pop("expected", None)
    base.update(over)
    if exp is not None:
        base["expected"] = {**base["expected"], **exp}
    return base


def read(*cands, error=None):
    cands = [dict(c) for c in cands]
    return {"candidates": cands, "payload_text": json.dumps(cands, ensure_ascii=False), "error": error,
            "discovered_count": None, "latency_ms": 5}


def inv_q(qid="inv-9", items=("甲校", "乙校", "丙校")):
    return q(id=qid, kind="timeline", tool="user_research", question="虚构：我接触过哪些学校",
             expected={"answer": "盘点：" + "、".join(items), "must_include": list(items), "must_not_include": [], "source_ids": ["s"]})


def test_inventory_scored_by_set_recall_with_counts_only():
    run = me.judge(inv_q(), read({"id": "1", "text": "甲校 乙校"}))
    assert run["inventory"] == {"expected": 3, "hit": 2}
    assert run["outcome"] is False
    assert run["missing"] == ["item#2"] and run["reason"] == "missing_count:1"
    assert "丙校" not in json.dumps(run, ensure_ascii=False)


def test_inventory_block_summarises_miss_rate_and_full_questions():
    rows = me.run_questions(
        [inv_q("inv-1"), inv_q("inv-2")],
        {"user_research": lambda question: read({"id": "1", "text": "甲校 乙校 丙校" if question["id"] == "inv-1" else "甲校"})},
        repeats=1)
    block = me.inventory_block(rows)
    assert (block["items_expected"], block["items_hit"], block["items_missed"]) == (6, 4, 2)
    assert block["full_recall_questions"] == 1 and block["miss_rate"] == round(2 / 6, 4)
    assert [p["hit"] for p in block["per_question"]] == [3, 1]
    assert me.matrix(rows)["inventory"]["questions"] == 2
    assert "乙校" not in json.dumps(rows, ensure_ascii=False)


def test_ordinary_questions_have_no_inventory_or_reversal_block():
    rows = me.run_questions([q()], {"user_recall": lambda question: read({"id": "mem-1", "text": "三月三日"})}, repeats=1)
    assert me.matrix(rows)["inventory"] is None and me.matrix(rows)["state_reversal"] is None


def test_state_reversal_old_value_and_top5_rule_leave_no_literals():
    sr = q(id="sr-1", question="虚构：预算现在多少",
           expected={"answer": "新值", "must_include": ["五十万"], "must_not_include": ["四十五万"], "source_ids": ["s"]})
    both = me.judge(sr, read({"id": "1", "text": "预算四十五万"}, {"id": "2", "text": "预算五十万"}))
    assert both["superseded_hit"] is True and both["old_value_top5"] is False  # 新值也在前 5 名，第二口径不算
    only_old = me.judge(sr, read({"id": "1", "text": "预算四十五万"}))
    assert only_old["old_value_top5"] is True and "四十五万" not in json.dumps(only_old, ensure_ascii=False)
    clean = me.judge(sr, read({"id": "2", "text": "预算五十万"}))
    assert clean["outcome"] is True and clean["old_value_top5"] is False
    rows = me.run_questions([sr], {"user_recall": lambda question: read({"id": "1", "text": "预算四十五万"})}, repeats=1)
    block = me.state_reversal_block(rows)
    assert block["answered_old_any"] == 1 and block["answered_old_top5"] == 1 and block["rate_top5"] == 1.0


def test_state_reversal_respects_as_of_for_old_value():
    sr = q(id="sr-2", as_of="2026-01-01", question="虚构：当时预算多少",
           expected={"answer": "旧值", "must_include": ["四十五万"], "must_not_include": ["五十万"], "source_ids": ["s"]})
    # 旧口径沿用：带 as_of 且取代发生在 as_of 之后的记录不算答旧值
    cand = {"id": "1", "text": "预算五十万 四十五万", "lifecycle_checked": True, "superseded": True,
            "superseded_at": "2026-06-01T00:00:00+08:00", "mentioned_at": "2025-12-01T00:00:00+08:00"}
    assert me.judge(sr, read(cand))["superseded_hit"] is False


def test_resolve_bank_accepts_name_of_extra_bank(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path))
    root = tmp_path / "eval" / "memory-golden"
    root.mkdir(parents=True)
    (root / "inventory-v1.jsonl").write_text("", encoding="utf-8")
    assert me.resolve_bank("inventory-v1") == root / "inventory-v1.jsonl"
    assert me.resolve_bank(None) == me.default_bank_path()
    explicit = tmp_path / "x.jsonl"
    explicit.write_text("", encoding="utf-8")
    assert me.resolve_bank(str(explicit)) == explicit


def test_config_hash_unchanged_when_switch_off_and_marked_when_on(monkeypatch):
    monkeypatch.setenv("EP_RESEARCH_INVENTORY_RECONCILE", "0")
    off = me.build_config({}, None, repeats=1, k=8)
    assert "inventory_reconcile" not in off
    monkeypatch.setenv("EP_RESEARCH_INVENTORY_RECONCILE", "1")
    assert me.build_config({}, None, repeats=1, k=8)["inventory_reconcile"] is True
