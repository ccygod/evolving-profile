"""K1 选轮、任务包、token 估算与上限、配对统计（虚构数据，不调模型）。"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import utility_config as C  # noqa: E402
from lib import utility_data as D  # noqa: E402
from lib import utility_select as S  # noqa: E402

CFG = C.load_config()


def mk_turn(i, injected=True, origin="user_direct", prompt="如何整理项目周报模板", host="claude-code"):
    mems = [{"id": f"m{i}-{k}", "score": 0.9 - k * 0.1, "type": "world", "text": f"虚构记忆{i}-{k}内容"} for k in range(2)] if injected else []
    return {"check_id": f"c{i:03d}", "session_id": "s1", "at": f"2026-12-1{i % 9}T00:00:00+00:00", "host": host, "model": "claude-x",
            "prompt_origin": origin, "prompt_preview": prompt, "injected_ids": [m["id"] for m in mems], "injected": mems}


def sigs(cid, typ="correction", conf=0.9, cat="dialog"):
    return {cid: [{"type": typ, "confidence": conf, "category": cat}]}


def test_eligibility_filters():
    assert S.eligibility(mk_turn(1, injected=False), CFG) == "nothing_injected"
    assert S.eligibility(mk_turn(1, origin="test_probe"), CFG) == "prompt_origin"
    assert S.eligibility(mk_turn(1, prompt=""), CFG) == "no_prompt_text"
    assert S.eligibility(mk_turn(1), CFG) is None


def test_select_prefers_leverage_and_keeps_controls_and_is_deterministic():
    turns = {f"c{i:03d}": mk_turn(i) for i in range(100)}
    by = {}
    for i in range(10):
        by.update(sigs(f"c{i:03d}"))
    a = S.select_turns(turns, by, CFG)
    b = S.select_turns(turns, by, CFG)
    assert a == b
    strata = [s["stratum"] for s in a["selected"]]
    assert len(a["selected"]) <= CFG["replay"]["nightly_max_turns"]
    assert "high_leverage" in strata and "control" in strata
    for s in a["selected"]:
        if s["stratum"] == "high_leverage":
            assert int(s["check_id"][1:]) < 10
    assert a["high_leverage_available"] == 10


def test_low_confidence_signal_is_not_leverage():
    turns = {"c001": mk_turn(1)}
    out = S.select_turns(turns, sigs("c001", conf=0.3), CFG)
    assert out["high_leverage_available"] == 0


def test_already_replayed_and_max_turns():
    turns = {f"c{i:03d}": mk_turn(i) for i in range(30)}
    out = S.select_turns(turns, {}, CFG, already_replayed={"c000"}, max_turns=2)
    assert len(out["selected"]) <= 2 and out["excluded"]["already_replayed"] == 1
    assert all(s["check_id"] != "c000" for s in out["selected"])


def test_coding_kind_from_signal_category():
    turns = {"c001": mk_turn(1)}
    out = S.select_turns(turns, sigs("c001", "test_failed", cat="coding"), CFG)
    assert out["selected"][0]["kind"] == S.CODING


def test_task_arms_and_prompt_rendering():
    t = mk_turn(1)
    task = S.build_task(t, {"kind": "dialog", "stratum": "control", "reason": ["random_control"]}, CFG)
    assert [a["arm"] for a in task["arms"]] == [S.ARM_WITH, S.ARM_WITHOUT]
    with_p = S.render_arm_prompt(task, task["arms"][0])
    without_p = S.render_arm_prompt(task, task["arms"][1])
    assert "虚构记忆1-0" in with_p and task["prompt"] in with_p
    assert without_p == task["prompt"]  # 不带 = 原提问，一字不差
    drop = S.render_arm_prompt(task, {"arm": "d", "drop": ["m1-0"]})
    assert "虚构记忆1-0" not in drop and "虚构记忆1-1" in drop


def test_single_drops_only_when_whole_differs():
    task = S.build_task(mk_turn(1), {"kind": "dialog", "stratum": "control", "reason": []}, CFG)
    assert S.expand_single_drops(task, {"outcome": "both_pass"}, CFG) == []
    drops = S.expand_single_drops(task, {"outcome": "mem_hurts"}, CFG)
    assert [d["memory_id"] for d in drops] == ["m1-0", "m1-1"]
    one = S.build_task(mk_turn(2), {"kind": "dialog", "stratum": "control", "reason": []}, CFG)
    one["memories"] = one["memories"][:1]
    assert S.expand_single_drops(one, {"outcome": "mem_hurts"}, CFG) == []


def test_token_estimate_and_cap_hold_the_line():
    tasks = [S.build_task(mk_turn(i), {"kind": "dialog", "stratum": "control", "reason": []}, CFG) for i in range(6)]
    est = S.estimate_tokens(tasks, CFG)
    assert est["expected_tokens"] > 0 and est["upper_bound_tokens"] > est["expected_tokens"]
    one = est["per_task"][0]["base"]
    kept, info = S.apply_token_cap(tasks, est, one * 2 + 1)
    assert len(kept) == 2 and info["dropped_for_cap"] == 4 and info["expected_tokens"] <= one * 2 + 1
    assert S.apply_token_cap(tasks, est, 0)[0] == []


def test_pack_roundtrip(tmp_path):
    tasks = [S.build_task(mk_turn(i), {"kind": "dialog", "stratum": "control", "reason": []}, CFG) for i in range(2)]
    S.write_pack(tasks, tmp_path)
    assert S.load_pack(tmp_path) == tasks
    assert S.load_result(tmp_path, tasks[0]["task_id"]) is None
    S.save_result(tmp_path, tasks[0]["task_id"], {"runs": []})
    assert S.load_result(tmp_path, tasks[0]["task_id"]) == {"runs": []}


def test_paired_outcome_four_states_and_stability():
    assert S.paired_outcome([True], [True])["outcome"] == "both_pass"
    assert S.paired_outcome([False], [False])["outcome"] == "both_fail"
    assert S.paired_outcome([False], [True])["outcome"] == "mem_helps"
    hurt = S.paired_outcome([True, True, True], [False, False, False])
    assert hurt["outcome"] == "mem_hurts" and hurt["stable"]
    flaky = S.paired_outcome([True, True, True], [False, True, False])
    assert flaky["outcome"] == "mem_hurts" and not flaky["stable"]
    assert S.paired_outcome([True], [None])["outcome"] == "inconclusive"
    assert S.paired_disagree([True], [False]) and not S.paired_disagree([True], [True])


def test_real_shape_loader_merges_legacy_receipts(tmp_path):
    import json
    tr, rc = tmp_path / "tr", tmp_path / "rc" / "production"
    tr.mkdir()
    rc.mkdir(parents=True)
    row = {"kind": "injection", "check_id": "cx", "session_id": "s", "at": "2026-12-17T01:00:00+00:00", "prompt_origin": "user_direct",
           "prompt_fingerprint": "f", "injected_ids": ["mem-a"],
           "retrieval_state": {"host_id": "codex", "model_id": "gpt-z", "candidates": {"total": 1, "items": [{"id": "mem-a", "score": 0.7}]}}}
    (tr / "2026-12-17.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    (rc / "r.json").write_text(json.dumps({"hook_invocation_id": "cx", "at": "2026-12-17T01:00:00+00:00",
                                           "injected_items": [{"id": "mem-a", "text_preview": "虚构原文"}]}), encoding="utf-8")
    (rc / "r2.json").write_text(json.dumps({"hook_invocation_id": "cy", "session_id": "s2", "at": "2026-12-16T01:00:00+00:00",
                                            "prompt_origin": "user_direct", "injected_ids": ["mem-b"],
                                            "injected_items": [{"id": "mem-b", "text_preview": "旧回执原文"}]}), encoding="utf-8")
    ing = {"cy": {"host_id": "claude-code", "prompt_preview": "提问", "prompt_fingerprint": "g", "model": "m", "session_id": "s2"}}
    turns = D.load_turns(trace_root=tr, receipts_root=tmp_path / "rc", ingress=ing)
    assert turns["cx"]["injected"][0]["text"] == "虚构原文" and turns["cx"]["host"] == "codex"
    assert turns["cy"]["host"] == "claude-code" and turns["cy"]["prompt_preview"] == "提问"


def test_cumulative_fraction_does_not_replay_the_whole_pool_nightly():
    turns = {f"c{i:03d}": mk_turn(i) for i in range(100)}
    done = {f"c{i:03d}" for i in range(17)}  # 已经重放了 17%
    out = S.select_turns(turns, {}, CFG, already_replayed=done)
    assert out["selected"] == []  # 达到累计比例，今晚不再选


def test_single_drops_prefer_memories_that_keep_being_delivered():
    """每晚只测得起几条：挑反复送达的，样本才会落在同一条记忆上。"""
    task = S.build_task(mk_turn(1), {"kind": "dialog", "stratum": "control", "reason": []}, CFG)
    last = min(task["memories"], key=lambda m: m.get("score") or 0)
    last["deliveries"] = 9
    assert S.expand_single_drops(task, {"outcome": "mem_helps"}, CFG)[0]["memory_id"] == last["id"]
