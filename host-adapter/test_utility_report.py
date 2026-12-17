"""K9 看板数据（主动 + 被动）与 K5/K7/K8 策略（默认关时是恒等/空操作）。"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import utility_config as C  # noqa: E402
from lib import utility_credits as U  # noqa: E402
from lib import utility_policies as P  # noqa: E402
from lib import utility_report as RP  # noqa: E402

CFG = C.load_config()


def fill(store, family, outcomes):
    for i, (o, stable) in enumerate(outcomes):
        t = {"task_id": f"{family}{i}", "check_id": f"{family}c{i}", "host": family, "model": "m", "kind": "dialog",
             "stratum": "control", "memories": [{"id": "a"}, {"id": "b"}]}
        store.record_pair(task=t, family=family, outcome=o, stable=stable, basis="judge", root_cause=None, batch_id="b")


def test_active_report_flags_small_samples_and_counts(tmp_path):
    s = U.CreditStore(tmp_path / "c.sqlite")
    fill(s, "claude", [("mem_helps", True)] * 3 + [("mem_hurts", True)] + [("tie", True)] * 2 + [("inconclusive", False)])
    r = RP.active_report(s, CFG)
    h = r["hosts"]["claude"]
    assert h["pairs"] == 6 and h["inconclusive"] == 1 and h["mem_helps"] == 3 and h["mem_hurts"] == 1
    assert h["net_win_rate"] == round(2 / 6, 3) and h["sample_insufficient"] is True and r["causal"] is True
    assert h["verdict"] in ("pass", "fail", "inconclusive")


def test_active_report_top_harmful_one_line_and_cap(tmp_path):
    s = U.CreditStore(tmp_path / "c.sqlite")
    for k in range(12):
        for i in range(2):
            s.record_event(task={"task_id": f"t{k}{i}", "host": "h"}, memory_id=f"m{k}", family="claude", delta=-1, basis="judge",
                           stable=True, scope="drop", root_cause=None, gate_note="", batch_id="b")
    r = RP.active_report(s, CFG)
    assert len(r["top_harmful"]) == 10 and all(set(x) == {"memory_id", "one_line", "sample_insufficient"} for x in r["top_harmful"])
    assert r["top_harmful"][0]["sample_insufficient"] is True  # 每条只有 2 次
    assert r["memory_tier_counts_zh"]["明显有害"] == 24


def test_empty_store_reports_zeroes_not_errors(tmp_path):
    r = RP.active_report(U.CreditStore(tmp_path / "c.sqlite"), CFG)
    assert r["replayed_pairs"] == 0 and r["hosts"] == {} and r["top_harmful"] == []


def test_passive_report_rates_and_labels_it_correlational():
    turns, sigs = {}, {}
    for i in range(40):
        turns[f"i{i}"] = {"check_id": f"i{i}", "session_id": "s", "host": "claude-code", "prompt_origin": "user_direct", "injected_ids": ["m"]}
        turns[f"n{i}"] = {"check_id": f"n{i}", "session_id": "s", "host": "claude-desktop", "prompt_origin": "user_direct", "injected_ids": []}
    for i in range(8):
        sigs[f"i{i}"] = [{"type": "correction", "confidence": 0.9}]
    for i in range(2):
        sigs[f"n{i}"] = [{"type": "reask", "confidence": 0.6}]
    sigs["n9"] = [{"type": "suspected_correction", "confidence": 0.3}]  # 线索级信号不计
    turns["x"] = {"check_id": "x", "session_id": "unseen", "host": "codex", "prompt_origin": "user_direct", "injected_ids": ["m"]}
    turns["p"] = {"check_id": "p", "session_id": "s", "host": "codex", "prompt_origin": "test_probe", "injected_ids": ["m"]}
    r = RP.passive_report(turns, sigs, {"s"}, CFG)
    claude = r["by_family"]["claude"]
    assert claude["injected"] == {"n": 40, "corrected": 8, "rate": 0.2, "ci": claude["injected"]["ci"]}
    assert claude["not_injected"]["corrected"] == 2 and claude["rate_diff_injected_minus_not"]["diff"] == 0.15
    assert claude["sample_insufficient"] is False and r["causal"] is False and "相关不是因果" in r["caveat"]
    assert r["dropped_turns"] == {"origin": 1, "session_not_covered": 1}


# ---- K5
def test_thompson_off_is_identity():
    cands = [{"id": "a", "score": 0.9}, {"id": "b", "score": 0.5}]
    out = P.ThompsonRanker(CFG).rank(cands, top_k=1)
    assert out["ranked"] == cands and out["active"] is False and out["shadow"] is None


def on_cfg(**kw):
    return C.load_config(overrides={"thompson_ranking": {"enabled": True, **kw}})


def test_thompson_enabled_but_gate_closed_only_shadows():
    cands = [{"id": "a", "score": 0.9}, {"id": "b", "score": 0.5}]
    out = P.ThompsonRanker(on_cfg(), rng=random.Random(1)).rank(cands, top_k=1)
    assert out["active"] is False and [c["id"] for c in out["ranked"]] == ["a", "b"] and out["shadow"] is not None


def test_thompson_demotes_harmful_and_exploration_slot_gets_no_reward():
    cfg = on_cfg(gate_open=True, exploration_slots=1)
    bad = [{"score": -2}] * 8
    good = [{"score": 1}] * 8
    cands = [{"id": "bad", "score": 0.95}, {"id": "good", "score": 0.9}, {"id": "mid", "score": 0.8}, {"id": "new", "score": 0.3}]
    wins = 0
    for seed in range(50):
        out = P.ThompsonRanker(cfg, {"bad": bad, "good": good, "mid": good + bad, "new": []}, rng=random.Random(seed)).rank(cands, top_k=2)
        ids = [c["id"] for c in out["ranked"]]
        wins += ids.index("good") < ids.index("bad")
        assert out["active"] and sorted(ids) == ["bad", "good", "mid", "new"]
        explored = [c for c in out["ranked"] if c.get("exploration")]
        assert len(explored) <= 1
        for c in explored:
            assert c["reward_eligible"] is False and c["id"] == "new"
        assert all(c["reward_eligible"] for c in out["ranked"] if not c.get("exploration"))
    assert wins >= 45


# ---- K7
def test_router_off_and_shadow(tmp_path):
    r = P.PolicyRouter(CFG, shadow_log=tmp_path / "s.jsonl")
    f = P.task_features(kind="dialog", prompt_len=10, host_family="claude")
    assert r.choose(f) == {"strategy": "standard", "shadow": None, "routed": False} and not (tmp_path / "s.jsonl").exists()
    cfg = C.load_config(overrides={"policy_router": {"enabled": True}})
    stats = {"dialog|short|claude": {"zero_inject": (30, 0), "standard": (0, 30)}}
    r = P.PolicyRouter(cfg, stats, shadow_log=tmp_path / "s.jsonl", rng=random.Random(3))
    out = r.choose(f, check_id="c1")
    assert out["routed"] is False and out["strategy"] == "standard" and out["shadow"] == "zero_inject"  # 影子：只记录
    assert json.loads((tmp_path / "s.jsonl").read_text())["would_choose"] == "zero_inject"
    assert r.enable_gate()["may_enable"] is False


# ---- K8
def test_arbiter_export_has_no_content_and_gate_blocks_training(tmp_path):
    ev = [{"memory_id": "secret-id", "family": "claude", "scope": "drop", "basis": "judge", "stable": 1, "score": -1}]
    info = P.export_arbiter_labels(ev, tmp_path / "x" / "l.jsonl")
    row = json.loads((tmp_path / "x" / "l.jsonl").read_text())
    assert info["labels"] == 1 and "secret-id" not in json.dumps(row) and row["label"] == -1
    with pytest.raises(P.NotEnoughLabels):
        P.train_arbiter(499, C.load_config(overrides={"arbiter": {"enabled": True}}))
    with pytest.raises(P.NotEnoughLabels):
        P.train_arbiter(10 ** 6, CFG)  # 开关关着，再多标签也不训练
    assert P.training_gate(500, C.load_config(overrides={"arbiter": {"enabled": True}}))["may_train"] is True
