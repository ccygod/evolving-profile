import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import semantic_rescue as sr
from lib.relevance import POLICY, admission_decision

QUERY = "再增加50套，甄别好了数据都是财经类需要的"


def row(ident, text, semantic, decision="rejected", kind="world"):
    return {"id": ident, "type": kind, "text": text, "scores": {"final": 1.0, "semantic": semantic},
            "metadata": {"_ccy_admission": {"decision": decision, "reason": "旧理由", "policy": POLICY}}}


def run(rejected, hard=False):
    kept, rest = sr.rescue(QUERY, [], rejected, decide=lambda q, i: {"hard_block": hard}, policy=POLICY)
    return [i["id"] for i in kept], [i["id"] for i in rest], kept


def test_close_memory_without_shared_words_comes_back_with_its_receipt():
    ids, rest, kept = run([row("far", "你好", 0.85), row("near", "经管专业缺哪些数据，先采集有门槛的", 0.91)])
    assert ids == ["near"] and rest == ["far"]
    admission = kept[0]["metadata"]["_ccy_admission"]
    assert admission["decision"] == "qualified_semantic" and admission["gate_reason"] == "旧理由"
    assert sr.is_rescued(kept[0])


def test_observations_need_a_closer_match():
    rows = [row("fact", "经管专业缺哪些数据", 0.90), row("note", "一条宽泛的观察", 0.90, kind="observation")]
    assert run(rows)[0] == ["fact"]
    assert run([row("note", "采集要求的观察", 0.92, kind="observation")])[0] == ["note"]


def test_short_prompts_are_left_to_the_gate():
    kept, rest = sr.rescue("按清单全做！", [], [row("x", "宽泛说明", 0.95)], decide=lambda q, i: {"hard_block": False}, policy=POLICY)
    assert kept == [] and len(rest) == 1


def test_boundaries_repeats_and_missing_scores_stay_out():
    assert run([row("x", "别的文件里的内容", 0.95)], hard=True)[0] == []
    assert run([row("x", "旧状态", 0.95, "rejected_current_conflict")])[0] == []
    assert run([row("x", "只由关键词找到", None)])[0] == []
    assert run([row("x", QUERY + "。", 0.97)])[0] == []
    twice = [row("a", "同一句话", 0.93), row("b", "Source repetition (not new user testimony): 同一句话", 0.92)]
    assert run(twice)[0] == ["a"]


def test_at_most_six_and_closest_first():
    ids, _, _ = run([row(str(n), f"候选内容{n}", 0.90 + n / 1000) for n in range(9)])
    assert ids == ["8", "7", "6", "5", "4", "3"]


def test_gate_reports_whether_a_boundary_failed():
    decision = admission_decision(QUERY, row("x", "经管专业缺哪些数据，先采集有门槛的", 0.91))
    assert decision["decision"] == "rejected" and decision["hard_block"] is False


def test_switch(monkeypatch):
    assert sr.enabled()
    monkeypatch.setenv("EP_HOOK_SEMANTIC_RESCUE", "0")
    assert not sr.enabled()
