"""K1 裁判多维量表（judge_scale_v2）与两队列选样（sampling_split）：假裁判、假执行器、虚构轮次，不调模型。

覆盖：开关关闭时选样、任务包、结果文件与信用库和改动前逐字节一致（固定摘要）；顺序互换取平均抵消位置偏差；
排错队列不进 pair_results 与整体统计；整体队列选样不看事后信号；差值统计的 t 区间与自助法区间。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import utility_config as C  # noqa: E402
from lib import utility_credits as U  # noqa: E402
from lib import utility_judge as J  # noqa: E402
from lib import utility_report as RP  # noqa: E402
from lib import utility_run as R  # noqa: E402
from lib import utility_select as S  # noqa: E402

CFG = C.load_config()
OFF_ENV: dict = {}


def mk_turn(i, n_mem=2, top=0.9):
    mems = [{"id": f"m{i}-{k}", "score": round(top - k * 0.1, 3), "type": "world", "text": f"虚构记忆{i}-{k}内容"}
            for k in range(n_mem)]
    return {"check_id": f"c{i:03d}", "session_id": "s1", "at": f"2026-12-1{i % 9}T00:00:00+00:00", "host": "claude-code",
            "model": "claude-x", "prompt_origin": "user_direct", "prompt_preview": f"如何整理第{i}份周报",
            "injected_ids": [m["id"] for m in mems], "injected": mems, "candidate_total": 10}


def turns_and_signals(n=40, lever=8):
    turns = {f"c{i:03d}": mk_turn(i, n_mem=1 + i % 4, top=0.5 + (i % 5) / 10) for i in range(n)}
    by = {f"c{i:03d}": [{"type": "correction", "confidence": 0.9, "category": "dialog"}] for i in range(lever)}
    return turns, by


# ---------------------------------------------------------------- 假执行器与假裁判

class FakeExec:
    def __init__(self, with_answer="GOOD"):
        self.with_answer = with_answer

    def complete(self, prompt):
        return {"text": self.with_answer if "虚构记忆" in prompt.split("用户的提问")[0] else "PLAIN", "tokens": 10}


def _ab(prompt):
    a = prompt.split("【回答 A】")[1].split("【回答 B】")[0]
    b = prompt.split("【回答 B】")[1].split("请只输出")[0]
    return a, b


def old_fake_judge(prompt):
    a, b = _ab(prompt)
    score = lambda t: 8 if "GOOD" in t else 4  # noqa: E731
    return json.dumps({"reason": "按有用程度", "score_a": score(a), "score_b": score(b)})


def scale_reply(a_scores: dict, b_scores: dict, reason="依据回答内容") -> str:
    return json.dumps({"reason": reason, "a": a_scores, "b": b_scores}, ensure_ascii=False)


def dims(v):
    return {k: v for k in J.SCALE_KEYS}


def biased_scale_judge(true_quality: dict, bias: int = 1):
    """真实质量按回答文本给分；另外固定给排在 A 位的回答每维多加 bias 分（截在 1–5）。"""
    def fn(prompt):
        a, b = _ab(prompt)
        qa = next(v for k, v in true_quality.items() if k in a)
        qb = next(v for k, v in true_quality.items() if k in b)
        return scale_reply(dims(max(1, min(5, qa + bias))), dims(qb))
    return fn


def make_scale(fn, **kw):
    return J.ScaleJudge(fn, judge_model="gemini-x", exec_model="claude-a", **kw)


# ---------------------------------------------------------------- 开关关闭：与改动前逐字节一致

def _digest_scenario(tmp: Path) -> str:
    """固定场景：选样 → 任务包 → 假执行 → 旧裁判入账 → 补跑单删 → 再入账。摘要覆盖计划、任务包、结果文件
    （去掉调用时刻）和信用库全部表的行（去掉写入时刻）。"""
    cfg = C.load_config(overrides={"paths": {"credits_db": str(tmp / "c.sqlite"), "replay_dir": str(tmp / "r")}})
    turns, by = turns_and_signals()
    p = R.plan(cfg, turns, by, replayed=set())  # 不传 environ：改动前的 plan 没有这个参数
    pack = tmp / "pack"
    S.write_pack(p["tasks"], pack, {"night": "fixed"})
    store = U.CreditStore(tmp / "c.sqlite")
    judge = J.BlindJudge(old_fake_judge, judge_model="gemini-x", exec_model="claude-a")
    for _ in range(2):
        R.run_pack(pack, FakeExec("GOOD"), cfg, token_cap=10 ** 7, log=lambda *_: None)
        R.ingest_pack(pack, store, cfg, judge=judge, batch_id="b1")
    store.close()
    h = hashlib.sha256()
    plan_view = {k: p[k] for k in ("selection", "estimate", "cap", "tasks_without_any_memory_text", "sandbox_needed")}
    h.update(json.dumps(plan_view, ensure_ascii=False, sort_keys=True).encode())
    for path in sorted((pack / "tasks").glob("*.json")) + [pack / "manifest.json"]:
        h.update(path.name.encode() + path.read_bytes())
    for path in sorted((pack / "results").glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        for run in data.get("runs", []):
            run.pop("at", None)
        h.update(path.name.encode() + json.dumps(data, ensure_ascii=False, sort_keys=True).encode())
    conn = sqlite3.connect(tmp / "c.sqlite")
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    h.update(json.dumps(tables).encode())
    for t in tables:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({t})")]
        rows = sorted(tuple(v for c, v in zip(cols, r) if c != "at") for r in conn.execute(f"SELECT * FROM {t}"))
        h.update(json.dumps([cols, rows], ensure_ascii=False).encode())
    conn.close()
    return h.hexdigest()


# 用改动前的 main（587705d）代码跑同一场景得到的摘要（见本分支报告里的生成方法）。
GOLDEN_OFF_DIGEST = "fb97e8fa10eb28f1e02d12e56db0e3872c08b5c1c9312d685649709b6537d5b6"


def test_switches_off_byte_identical_to_before(tmp_path, monkeypatch):
    for name in C.FEATURE_ENV.values():
        monkeypatch.delenv(name, raising=False)
    assert not C.feature_enabled(CFG, "judge_scale_v2", OFF_ENV)
    assert not C.feature_enabled(CFG, "sampling_split", OFF_ENV)
    assert _digest_scenario(tmp_path) == GOLDEN_OFF_DIGEST


def test_switches_off_add_no_new_keys_or_tables(tmp_path):
    turns, by = turns_and_signals()
    p = R.plan(CFG, turns, by, environ=OFF_ENV)
    assert p["tasks"] and all("queue" not in t and "sampling" not in t for t in p["tasks"])
    assert "split" not in p["selection"]
    store = U.CreditStore(tmp_path / "c.sqlite")
    names = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert names == {"pair_results", "memory_events"}
    assert RP.active_report(store, CFG).get("paired_delta") is None


def test_feature_env_overrides_config():
    on = C.load_config(overrides={"judge_scale_v2": {"enabled": True}})
    assert C.feature_enabled(on, "judge_scale_v2", {})
    assert not C.feature_enabled(on, "judge_scale_v2", {"EP_UTILITY_JUDGE_SCALE_V2": "0"})
    assert C.feature_enabled(CFG, "sampling_split", {"EP_UTILITY_SAMPLING_SPLIT": "1"})
    assert not C.feature_enabled(CFG, "sampling_split", {"EP_UTILITY_SAMPLING_SPLIT": "maybe"})


# ---------------------------------------------------------------- 量表解析

def test_scale_parse_requires_reason_first_and_valid_scores():
    good = scale_reply(dims(4), dims(2))
    assert J.parse_scale_judgement(good)["a"]["correct"] == 4
    late = json.dumps({"a": dims(4), "b": dims(2), "reason": "后补理由"})
    assert J.parse_scale_judgement(late) is None
    assert J.parse_scale_judgement(scale_reply(dims(4), dims(2), reason="")) is None
    assert J.parse_scale_judgement(scale_reply(dims(6), dims(2))) is None
    assert J.parse_scale_judgement(scale_reply({**dims(3), "habit": 2.5}, dims(2))) is None
    assert J.parse_scale_judgement(scale_reply({"correct": 3}, dims(2))) is None
    assert J.parse_scale_judgement("不是 json") is None


def test_scale_prompt_is_blind_and_carries_rubric():
    seen = []

    def fn(prompt):
        seen.append(prompt)
        return scale_reply(dims(3), dims(3))

    make_scale(fn).judge("问题", "带记忆的回答", "不带记忆的回答", "")
    assert len(seen) == 2
    for prompt in seen:
        assert "记忆" not in prompt.split("【用户的提问】")[1].replace("带记忆的回答", "").replace("不带记忆的回答", "")
        assert all(k in prompt for k in J.SCALE_KEYS) and "5=" in prompt


# ---------------------------------------------------------------- 顺序互换抵消位置偏差

def test_swap_average_cancels_position_bias_when_no_real_difference():
    judge = make_scale(biased_scale_judge({"甲": 3, "乙": 3}, bias=1))
    out = judge.judge("问题", "甲", "乙")
    assert [r["diff"] for r in out["rounds"]] == [1.0, -1.0]  # 每个单次都被偏差带走
    assert out["delta"] == 0.0 and out["verdict"] == "tie" and out["position_bias"] == 1.0
    assert out["consistent"] is False


def test_swap_average_recovers_true_difference_under_bias():
    judge = make_scale(biased_scale_judge({"甲": 4, "乙": 2}, bias=1))
    out = judge.judge("问题", "甲", "乙")
    # 第一次 甲在 A：5−2=3；第二次 乙在 A：4−3=1（带−不带）；平均 2 = 真实差
    assert [r["diff"] for r in out["rounds"]] == [3.0, 1.0]
    assert out["delta"] == 2.0 and out["verdict"] == "with" and out["position_bias"] == 1.0
    # 同一个偏位置裁判，不互换时只看到被偏差放大的一次
    single = make_scale(biased_scale_judge({"甲": 4, "乙": 2}, bias=1), swap_positions=False).judge("问题", "甲", "乙")
    assert single["delta"] == 3.0 and single["swapped"] is False and single["position_bias"] is None


def test_biased_judge_many_pairs_mean_delta_unbiased():
    # 20 对真实差为 0 的回答，偏位置裁判单次会全判“先出现的赢”；互换取平均后均值为 0
    judge = make_scale(biased_scale_judge({"甲": 3, "乙": 3}, bias=2))
    deltas = [judge.judge("问题", "甲", "乙")["delta"] for _ in range(20)]
    assert RP.paired_delta_summary(deltas)["mean"] == 0.0


def test_one_invalid_order_voids_the_pair():
    replies = iter([scale_reply(dims(4), dims(2)), "坏输出"])
    out = make_scale(lambda p: next(replies)).judge("问题", "甲", "乙")
    assert out["verdict"] is None and out["delta"] is None


def test_scale_outcome_maps_to_legacy_labels_with_tie_band():
    js = [{"delta": 0.5}, {"delta": 0.3}]
    assert J.scale_outcome(js, 0.25)["outcome"] == "mem_helps" and J.scale_outcome(js, 0.25)["stable"] is True
    assert J.scale_outcome([{"delta": -0.1}], 0.25)["outcome"] == "tie"
    assert J.scale_outcome([{"delta": -1.0}], 0.25)["outcome"] == "mem_hurts"
    mixed = J.scale_outcome([{"delta": 1.0}, {"delta": -0.1}], 0.25)
    assert mixed["outcome"] == "mem_helps" and mixed["stable"] is False
    assert J.scale_outcome([{"delta": None}], 0.25)["outcome"] == "inconclusive"


# ---------------------------------------------------------------- 两队列选样

def split_cfg(**over):
    return C.load_config(overrides={"sampling_split": {"enabled": True, **over}})


def test_overall_queue_ignores_post_treatment_signals():
    turns, by = turns_and_signals(n=60, lever=10)
    cfg = split_cfg()
    a = S.select_turns_split(turns, by, cfg, max_turns=12)
    other_signals = {cid: [{"type": "correction", "confidence": 0.9, "category": "dialog"}] for cid in list(turns)[30:45]}
    b = S.select_turns_split(turns, other_signals, cfg, max_turns=12)
    pick = lambda sel: sorted(s["check_id"] for s in sel["selected"] if s["queue"] == "overall")  # noqa: E731
    assert pick(a) == pick(b)  # 事后信号换了，整体队列抽到的轮次不变（名额相同时）
    assert len(a["selected"]) == a["budget_turns"]
    debug = [s for s in a["selected"] if s["queue"] == "debug"]
    assert debug and all(by.get(s["check_id"]) for s in debug)
    assert len(debug) == int(a["budget_turns"] * 0.4)
    for s in a["selected"]:
        f = s["sampling"]["features"]
        assert {"top_score", "n_injected", "inject_share", "candidate_total"} <= set(f)
    overall = [s for s in a["selected"] if s["queue"] == "overall"]
    assert all(s["sampling"]["weight"] >= 1 and s["sampling"]["stratum_key"] for s in overall)


def test_split_tasks_carry_queue_and_features():
    turns, by = turns_and_signals()
    p = R.plan(split_cfg(), turns, by, environ={})
    assert {t["queue"] for t in p["tasks"]} == {"overall", "debug"}
    assert all(t["sampling"]["queue"] == t["queue"] == t["stratum"] for t in p["tasks"])


def test_proportional_allocation_respects_strata_sizes():
    alloc = S._proportional({"a": 10, "b": 5, "c": 1}, 8)
    assert sum(alloc.values()) == 8 and alloc["a"] >= alloc["b"] >= alloc["c"]
    assert S._proportional({"a": 1, "b": 1}, 5) == {"a": 1, "b": 1}


def test_debug_queue_stays_out_of_overall_stats_and_threshold(tmp_path):
    turns, by = turns_and_signals()
    cfg = C.load_config(overrides={"sampling_split": {"enabled": True}, "judge_scale_v2": {"enabled": True}})
    p = R.plan(cfg, turns, by, environ={})
    pack = tmp_path / "pack"
    S.write_pack(p["tasks"], pack)
    store = U.CreditStore(tmp_path / "c.sqlite")
    quality = {"GOOD": 4, "PLAIN": 3}
    judge = make_scale(biased_scale_judge(quality, bias=0))
    R.run_pack(pack, FakeExec("GOOD"), cfg, token_cap=10 ** 7)
    summary = R.ingest_pack(pack, store, cfg, judge=judge, batch_id="b1")
    n_overall = sum(1 for t in p["tasks"] if t["queue"] == "overall")
    n_debug = sum(1 for t in p["tasks"] if t["queue"] == "debug")
    assert summary["by_queue"] == {"overall": n_overall, "debug": n_debug}
    assert len(store.pairs()) == n_overall and all(r["stratum"] == "overall" for r in store.pairs())
    assert len(store.debug_pairs()) == n_debug
    from lib import utility_nightly as N
    assert N.count_pairs(tmp_path / "c.sqlite") == n_overall  # 200 对门槛只数整体队列
    rep = RP.active_report(store, cfg)
    assert rep["replayed_pairs"] == n_overall
    pd = rep["paired_delta"]
    assert pd["overall"]["n"] == n_overall and pd["debug"]["n"] == n_debug and pd["legacy"]["n"] == 0
    assert pd["overall"]["mean"] == 1.0 and pd["overall"]["weighted"] is True
    # 已重放判断两个表都看：第二晚不会再挑这些轮
    assert U.replayed_check_ids_ro(tmp_path / "c.sqlite") == {t["check_id"] for t in p["tasks"]}
    # 结果文件与 pair_meta 都留着两种顺序各自的原始分
    meta = store.metas()[0]
    rounds = meta["judge"]["runs"][0]["rounds"]
    assert [r["order"] for r in rounds] == ["with_first", "without_first"]
    assert set(rounds[0]["with_scores"]) == set(J.SCALE_KEYS)
    res = S.load_result(pack, p["tasks"][0]["task_id"])
    assert res["judge_scale"]["delta"] == 1.0
    # 整批撤回同时撤回新表
    assert store.revoke_batch("b1") >= 2 * len(p["tasks"])
    assert store.debug_pairs() == [] and store.metas() == []


def test_scale_without_split_marks_samples_as_legacy(tmp_path):
    turns, by = turns_and_signals()
    cfg = C.load_config(overrides={"judge_scale_v2": {"enabled": True}})
    p = R.plan(cfg, turns, by, environ={})
    pack = tmp_path / "pack"
    S.write_pack(p["tasks"], pack)
    store = U.CreditStore(tmp_path / "c.sqlite")
    R.run_pack(pack, FakeExec("GOOD"), cfg, token_cap=10 ** 7)
    R.ingest_pack(pack, store, cfg, judge=make_scale(biased_scale_judge({"GOOD": 4, "PLAIN": 4})), batch_id="b1")
    assert {r["outcome"] for r in store.pairs()} == {"tie"}  # 旧字段由差值换算
    pd = RP.active_report(store, cfg)["paired_delta"]
    assert pd["overall"]["n"] == 0 and pd["legacy"]["n"] == len(p["tasks"])


def test_scale_estimate_counts_judge_orders():
    turns, by = turns_and_signals()
    tasks = R.plan(CFG, turns, by, environ={})["tasks"]
    old = S.estimate_tokens(tasks, CFG)["expected_tokens"]
    new = S.estimate_tokens(tasks, CFG, judge_scale=True)["expected_tokens"]
    no_swap_cfg = C.load_config(overrides={"judge": {"swap_positions": False}})
    single = S.estimate_tokens(tasks, no_swap_cfg, judge_scale=True)["expected_tokens"]
    assert old < new and single < new


# ---------------------------------------------------------------- 差值统计

def test_t_quantile_matches_tables():
    assert RP.t_quantile(0.95, 10) == pytest.approx(2.228, abs=1e-3)
    assert RP.t_quantile(0.95, 1) == pytest.approx(12.706, abs=1e-2)
    assert RP.t_quantile(0.95, 100) == pytest.approx(1.984, abs=1e-3)


def test_paired_delta_summary_t_and_bootstrap():
    d = [1.0, 0.5, -0.25, 0.75, 0.0, 1.25, 0.5, 0.25]
    s = RP.paired_delta_summary(d)
    mean = sum(d) / len(d)
    sd = (sum((x - mean) ** 2 for x in d) / (len(d) - 1)) ** 0.5
    half = RP.t_quantile(0.95, len(d) - 1) * sd / len(d) ** 0.5
    assert s["mean"] == round(mean, 4) and s["t_ci"] == [round(mean - half, 4), round(mean + half, 4)]
    lo, hi = s["bootstrap_ci"]
    assert lo <= mean <= hi and s["n"] == 8 and s["positive"] == 6
    assert RP.paired_delta_summary(d) == s  # 固定种子可复现
    assert RP.paired_delta_summary([0.5])["t_ci"] is None and RP.paired_delta_summary([])["mean"] is None


def test_paired_delta_summary_weights():
    s = RP.paired_delta_summary([1.0, 0.0], weights=[3.0, 1.0])
    assert s["mean"] == 0.75 and s["weighted"] is True
    with pytest.raises(ValueError):
        RP.paired_delta_summary([1.0], weights=[0.0])


# ---------------------------------------------------------------- 夜间调度端到端（两个开关都开）

def test_nightly_with_both_switches(tmp_path):
    import datetime as dt
    from lib import utility_nightly as N
    from test_utility_nightly import IN_WINDOW, Harness, settings

    class ScaleFake:
        def __init__(self, model):
            self.model = model

        def complete(self, prompt):
            if "【回答 A】" in prompt:
                a, b = _ab(prompt)
                q = lambda t: 4 if "GOOD" in t else 3  # noqa: E731
                return {"text": scale_reply(dims(q(a)), dims(q(b))), "tokens": 50}
            return {"text": "GOOD" if "虚构记忆" in prompt.split("用户的提问")[0] else "PLAIN", "tokens": 50}

    settings(tmp_path, [("main", "https://exec.invalid/v1", "gpt-x-1"), ("alt", "https://judge.invalid/v1", "qwen-y-2")])
    h = Harness(tmp_path)
    turns, by = turns_and_signals()
    out = h.tick(environ={"EP_UTILITY_JUDGE_SCALE_V2": "1", "EP_UTILITY_SAMPLING_SPLIT": "1"},
                 make_executor=lambda spec, caller: ScaleFake(spec["model"]), load_inputs=lambda cfg, root: (turns, by, set()))
    assert out["status"] == "ok", out
    run = N.load_state(tmp_path)["last_run"]
    assert run["judge_scale"] == "v2" and set(run["planned"]["by_queue"]) == {"overall", "debug"}
    assert out["pairs_ingested"] == run["planned"]["by_queue"]["overall"]  # 入账数只数整体队列
    assert run["rounds"][0]["ingest"]["by_queue"]["debug"] == run["planned"]["by_queue"]["debug"]
    view_cfg = C.load_config(overrides={"paths": {"credits_db": str(tmp_path / "eval/utility/credits.sqlite")}})
    view = N.progress_view(tmp_path, view_cfg, now_utc=IN_WINDOW + dt.timedelta(hours=1))
    assert view["progress"]["pairs_total"] == out["pairs_ingested"]  # 样本门槛进度只数整体队列


# ---------------------------------------------------------------- 旧对照重判

def test_rejudge_packs_compares_old_and_new_without_writing(tmp_path):
    turns, by = turns_and_signals()
    tasks = R.plan(CFG, turns, by, environ={})["tasks"]
    pack = tmp_path / "pack"
    S.write_pack(tasks, pack)
    R.run_pack(pack, FakeExec("GOOD"), CFG, token_cap=10 ** 7)
    old = J.BlindJudge(old_fake_judge, judge_model="gemini-x", exec_model="claude-a")
    new = make_scale(biased_scale_judge({"GOOD": 4, "PLAIN": 3}, bias=1))
    first = tasks[0]["task_id"]
    out = R.rejudge_packs([pack], old, new, stored={first: "tie"}, tie_band=0.25)
    s = out["summary"]
    assert s["pairs"] == len(tasks)
    assert s["direction_agreement"]["rate"] == 1.0 and s["direction_agreement"]["n_both_decisive"] == len(tasks) - 1
    assert s["old_ties_resolved_by_new"] == 1 and s["tie_rate_new"] == 0.0
    assert s["position_bias_mean"] == 1.0 and s["delta"]["mean"] == 1.0
    assert next(r for r in out["pairs"] if r["task_id"] == first)["old_source"] == "stored"
    assert not (tmp_path / "c.sqlite").exists()


def test_rejudge_stops_at_token_cap_and_keeps_partial(tmp_path):
    turns, by = turns_and_signals()
    tasks = R.plan(CFG, turns, by, environ={})["tasks"]
    pack = tmp_path / "pack"
    S.write_pack(tasks, pack)
    R.run_pack(pack, FakeExec("GOOD"), CFG, token_cap=10 ** 7)
    calls = {"n": 0}
    inner = biased_scale_judge({"GOOD": 4, "PLAIN": 3}, bias=0)

    def capped(prompt):
        calls["n"] += 1
        if calls["n"] > 4:
            raise R.RejudgeStop("max_tokens")
        return inner(prompt)

    out = R.rejudge_packs([pack], None, make_scale(capped), stored={t["task_id"]: "mem_helps" for t in tasks})
    assert out["summary"]["stopped"] == "max_tokens" and out["summary"]["pairs"] == 2


def test_rejudge_cli_without_models_exits_cleanly(tmp_path):
    import subprocess
    pack = tmp_path / "pack"
    S.write_pack([], pack)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "EVOLVING_PROFILE_STATE_ROOT": str(tmp_path)}
    proc = subprocess.run([sys.executable, str(HERE / "utility-replay.py"), "rejudge", "--pack", str(pack)],
                          capture_output=True, text=True, env=env, timeout=60)
    assert proc.returncode == 2 and "no_executor" in proc.stderr


def test_second_ingest_reuses_stored_scale_judgements(tmp_path):
    turns, by = turns_and_signals()
    p = R.plan(CFG, turns, by, replayed=set())
    pack = tmp_path / "pack"
    S.write_pack(p["tasks"], pack, {"night": "x"})
    store = U.CreditStore(tmp_path / "c.sqlite")
    calls = []

    def fn(prompt):
        calls.append(prompt)
        a, b = _ab(prompt)
        return scale_reply(dims(4 if "GOOD" in a else 2), dims(4 if "GOOD" in b else 2))

    judge = make_scale(fn)
    R.run_pack(pack, FakeExec("GOOD"), CFG, token_cap=10 ** 7, log=lambda *_: None)
    first = R.ingest_pack(pack, store, CFG, judge=judge, batch_id="b")
    n1 = len(calls)
    R.run_pack(pack, FakeExec("GOOD"), CFG, token_cap=10 ** 7, log=lambda *_: None)
    second = R.ingest_pack(pack, store, CFG, judge=judge, batch_id="b")
    n2 = len(calls) - n1
    R.ingest_pack(pack, store, CFG, judge=judge, batch_id="b")
    store.close()
    assert first["followups"] > 0 and second["outcomes"] == first["outcomes"]
    assert n2 == 2 * first["followups"]          # 第二轮只判新的单删臂，每臂两种顺序
    assert len(calls) == n1 + n2                 # 第三次入账一次都不用判


def test_followups_are_trimmed_to_what_the_remaining_tokens_can_judge():
    from lib import utility_nightly as N
    meter = N.Meter(1000, 10 ** 9, lambda: 0)
    meter.tokens.update(run=100, judge=400)      # 10 次回答、10 对裁判：每臂 10 + 40
    tasks = [{"task_id": str(i), "runs_initial": 1, "runs_max": 3} for i in range(5)]
    kept, deferred = N.affordable_followups(tasks, lambda t: {"extra_arms": [{}, {}, {}, {}]}, meter, run_calls=10, judged=10)
    assert (len(kept), deferred) == (2, 3)       # 剩 500，每个任务 200
    assert N.affordable_followups(tasks, lambda t: {"extra_arms": [{}]}, meter, run_calls=0, judged=0) == (tasks, 0)
