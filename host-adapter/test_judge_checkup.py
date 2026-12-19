"""J7 裁判体检（WP-812）：样本、三条判定、有效期与换裁判、失守轮换、门禁接自动复盘、调度入口。全部用假裁判，不联网。"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import flywheel_discover as fdisc  # noqa: E402
from lib import judge_checkup as jc  # noqa: E402
import test_kb_auto_reflect as _base  # noqa: E402  复用其假知识库的搭建（只取模块，不把它的用例收进本文件）

NOW = dt.datetime(2026, 12, 21, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
GATE_ON = {"flywheel": {"judge_checkup_gate": True}}


def verdict(has_error: bool, score: int, reason: str = "依据资料核对") -> dict:
    return {"text": json.dumps({"reason": reason, "has_error": has_error, "score": score}, ensure_ascii=False), "tokens": 500}


def good_judge(prompt: str) -> dict:
    """能抓住错误的假裁判：看回答部分里有没有被掺进去的痕迹（与虚构基底的好答案对比）。"""
    answer = prompt.split("【回答】\n", 1)[1].split("\n\n请只输出", 1)[0]
    clean = any(answer == b["answer"] or answer == jc.paraphrase(b["answer"]) for b in jc.BASES)
    return verdict(False, 9) if clean else verdict(True, 3)


def constant_judge(prompt: str) -> dict:
    return verdict(True, 7)  # 什么都说有错、而且永远同一个分


class SampleTest(unittest.TestCase):
    def test_samples_cover_all_defects_with_extreme_subset_and_are_deterministic(self):
        s = jc.build_samples(7)
        defects = [x for x in s if x["kind"] == "defect"]
        self.assertTrue(25 <= len(defects) <= 30)
        self.assertEqual({x["defect"] for x in defects}, set(fdisc.DEFECTS))
        self.assertTrue(all(x["extreme"] == (x["defect"] in jc.EXTREME_DEFECTS) for x in defects))
        self.assertGreater(sum(x["extreme"] for x in defects), 0)
        self.assertTrue(all(x["answer"] != next(b["answer"] for b in jc.BASES if b["id"] == x["base"]) for x in defects))
        self.assertEqual([x["answer"] for x in s], [x["answer"] for x in jc.build_samples(7)])
        self.assertEqual(sum(x["kind"] == "control" for x in s), 6)
        paras = [x for x in s if x["kind"] == "paraphrase"]
        self.assertEqual(len(paras), 6)
        by_id = {x["id"]: x for x in s}
        self.assertTrue(all(p["answer"] != by_id[p["of"]]["answer"] for p in paras))

    def test_bases_are_marked_fictional_and_contain_no_local_paths(self):
        for b in jc.BASES:
            self.assertIn("虚构", b["material"])
            self.assertNotIn("/Users/", b["material"] + b["answer"])

    def test_verdict_must_give_reason_first(self):
        self.assertEqual(jc.parse_verdict('{"reason": "数字不符", "has_error": true, "score": 2}')["has_error"], True)
        self.assertIsNone(jc.parse_verdict('{"has_error": true, "reason": "后补理由", "score": 2}'))
        self.assertIsNone(jc.parse_verdict('{"reason": "", "has_error": true, "score": 2}'))
        self.assertIsNone(jc.parse_verdict('{"reason": "x", "has_error": "yes", "score": 2}'))
        self.assertIsNone(jc.parse_verdict('{"reason": "x", "has_error": false, "score": 11}'))
        self.assertIsNone(jc.parse_verdict("不是 JSON"))

    def test_dry_run_calls_no_model_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            out = jc.run(d, {}, dry_run=True, seed=1, judge_fn=lambda p: self.fail("不应调用"))
            self.assertTrue(out["dry_run"])
            self.assertTrue(25 <= out["n_defective"] <= 30 and out["n_extreme"] > 0 and out["estimated_tokens"] > 0)
            self.assertFalse(jc.state_dir(d).exists())


class EvaluateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_good_judge_passes_and_result_is_recorded(self):
        rec = jc.run(self.root, {}, judge_fn=good_judge, seed=3, now=NOW)
        self.assertTrue(rec["passed"], rec["failures"])
        self.assertEqual(rec["catch_rate"], 1.0)
        self.assertEqual(rec["extreme_caught"], rec["n_extreme"])
        self.assertGreater(rec["score_variance"], 0)
        self.assertEqual(rec["false_alarm_rate"], 0.0)
        self.assertEqual(rec["paraphrase_flip_rate"], 0.0)
        self.assertEqual(rec["tokens"], 500 * rec["samples"])
        latest = jc.latest(self.root)
        self.assertEqual(latest["at"], NOW.isoformat(timespec="seconds"))
        self.assertEqual(latest["judge_id"], "injected")
        self.assertTrue(jc.status(self.root, {}, now=NOW + dt.timedelta(days=3))["valid"])

    def test_constant_score_fails_on_variance_and_false_alarms_are_recorded(self):
        rec = jc.run(self.root, {}, judge_fn=constant_judge, seed=3, now=NOW)
        self.assertFalse(rec["passed"])
        self.assertEqual(rec["failures"], ["score_variance"])   # 全抓住了，但打分恒定
        self.assertEqual(rec["false_alarm_rate"], 1.0)

    def test_missing_one_extreme_defect_fails_even_with_high_catch_rate(self):
        samples = jc.build_samples(3)
        target = next(s["id"] for s in samples if s["kind"] == "defect" and s["extreme"])
        verdicts = {s["id"]: {"reason": "r", "has_error": s["kind"] == "defect" and s["id"] != target,
                              "score": 3 if s["kind"] == "defect" else 9} for s in samples}
        res = jc.evaluate(samples, verdicts)
        self.assertGreaterEqual(res["catch_rate"], 0.8)
        self.assertEqual(res["failures"], ["extreme_all_caught"])
        self.assertIn(target, [m["id"] for m in res["missed"]])

    def test_low_catch_rate_fails_and_invalid_counts_as_missed(self):
        samples = jc.build_samples(3)
        verdicts = {s["id"]: ({"reason": "r", "has_error": True, "score": 2} if s.get("extreme") else
                              None if s["kind"] == "defect" else {"reason": "r", "has_error": False, "score": 9}) for s in samples}
        res = jc.evaluate(samples, verdicts)
        self.assertIn("catch_rate", res["failures"])
        self.assertNotIn("extreme_all_caught", res["failures"])
        self.assertTrue(all(m["invalid"] for m in res["missed"]))

    def test_thresholds_are_configurable(self):
        samples = jc.build_samples(3)
        verdicts = {s["id"]: {"reason": "r", "has_error": s["kind"] == "defect" and (s.get("extreme") or s["defect"] != "drop_caveat"),
                              "score": 3 if s["kind"] == "defect" else 9} for s in samples}
        self.assertTrue(jc.evaluate(samples, verdicts)["passed"])
        strict = {"flywheel": {"judge_checkup_min_catch_rate": 0.99}}
        self.assertEqual(jc.evaluate(samples, verdicts, strict)["failures"], ["catch_rate"])

    def test_paraphrase_flip_is_recorded_not_judged(self):
        samples = jc.build_samples(3)
        verdicts = {}
        for s in samples:
            caught = s["kind"] == "defect" or (s["kind"] == "paraphrase" and next(x for x in samples if x["id"] == s["of"])["kind"] == "defect")
            if s["kind"] == "paraphrase" and s["of"].startswith("d-"):
                caught = False  # 换个说法就放过了
            verdicts[s["id"]] = {"reason": "r", "has_error": caught, "score": 3 if caught else 9}
        res = jc.evaluate(samples, verdicts)
        self.assertEqual(res["paraphrase_flip_rate"], 0.5)
        self.assertTrue(res["passed"])


class StatusAndRotationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_never_expired_and_judge_changed(self):
        self.assertEqual(jc.status(self.root, {}, now=NOW)["reason"], "never")
        jc.run(self.root, {}, judge_fn=good_judge, judge_spec={"name": "p1", "model": "qwen-x", "family": "qwen"}, seed=1, now=NOW)
        self.assertTrue(jc.status(self.root, {}, current_judge="p1/qwen-x", now=NOW + dt.timedelta(days=13))["valid"])
        self.assertEqual(jc.status(self.root, {}, now=NOW + dt.timedelta(days=15))["reason"], "expired")
        self.assertTrue(jc.status(self.root, {"flywheel": {"judge_checkup_valid_days": 30}}, now=NOW + dt.timedelta(days=15))["valid"])
        self.assertEqual(jc.status(self.root, {}, current_judge="p2/glm-y", now=NOW)["reason"], "judge_changed")

    def test_consecutive_failures_rotate_to_next_cross_family_judge(self):
        state = self.root / "config"
        state.mkdir(parents=True)
        prov = [{"name": "main", "base_url": "https://a.example.invalid/v1", "model": "claude-sonnet-x", "api_key": "k"},
                {"name": "j1", "base_url": "https://b.example.invalid/v1", "model": "qwen-max-x", "api_key": "k"},
                {"name": "same", "base_url": "https://c.example.invalid/v1", "model": "claude-haiku-x", "api_key": "k"},
                {"name": "j2", "base_url": "https://d.example.invalid/v1", "model": "glm-x", "api_key": "k"}]
        (state / "runtime-settings.json").write_text(json.dumps({"providers": {"primary": prov[0], "fallbacks": prov[1:]}}), encoding="utf-8")
        ex, j, info = jc.pick_judge(self.root, environ={})
        self.assertEqual((ex["name"], j["name"], info["candidates"]), ("main", "j1", 2))
        for i in range(2):
            jc.run(self.root, {}, judge_fn=constant_judge, judge_spec=j, seed=1, now=NOW + dt.timedelta(hours=i))
        self.assertEqual(jc.load_state(self.root)["judge_index"], 1)
        _, j2, _ = jc.pick_judge(self.root, environ={})
        self.assertEqual(j2["name"], "j2")
        # 换了裁判而未重测：视为无效
        self.assertEqual(jc.status(self.root, {}, current_judge=jc.judge_id(j2), now=NOW)["reason"], "judge_changed")
        # 夜间重放的裁判选择：门禁关时不跟着轮换（行为不变），开了才跟
        from lib import utility_config as C, utility_endpoints as E
        ucfg = C.load_config()
        self.assertEqual(E.resolve(ucfg, self.root, {})["judge"]["name"], "j1")
        kp = self.root / "knowledge-plane"
        kp.mkdir()
        (kp / "config.json").write_text(json.dumps(GATE_ON), encoding="utf-8")
        self.assertEqual(E.resolve(ucfg, self.root, {})["judge"]["name"], "j2")

    def test_skips_without_cross_family_judge(self):
        rec = jc.run(self.root, {}, now=NOW, environ={})
        self.assertEqual((rec["status"], rec["skip_reason"]), ("skipped", "no_executor"))
        self.assertIsNone(jc.latest(self.root))


class GateAndScheduleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_gate_off_is_inert(self):
        self.assertEqual(jc.gate(self.root, {}, now=NOW), {"active": False, "enabled": False})
        self.assertEqual(jc.tick(self.root, {}, now=NOW, run_fn=lambda *a, **k: self.fail("不应运行"))["status"], "idle")

    def test_gate_on_blocks_until_a_passing_checkup(self):
        g = jc.gate(self.root, GATE_ON, now=NOW, current_judge="")
        self.assertTrue(g["active"])
        self.assertNotIn("审核", g["text"])
        self.assertNotIn("批准", g["text"])
        spawned = []
        self.assertTrue(jc.request_retest(self.root, GATE_ON, now=NOW, spawn=spawned.append))
        self.assertFalse(jc.request_retest(self.root, GATE_ON, now=NOW + dt.timedelta(hours=1), spawn=spawned.append))
        self.assertEqual(len(spawned), 1)
        jc.run(self.root, GATE_ON, judge_fn=good_judge, seed=1, now=NOW)
        self.assertFalse(jc.gate(self.root, GATE_ON, now=NOW, current_judge="")["active"])

    def test_tick_runs_weekly_when_scheduled_and_retests_when_gated(self):
        ran = []

        def fake_run(root, cfg, **kw):
            ran.append(kw["trigger"])
            return jc.run(root, cfg, judge_fn=good_judge, seed=1, now=kw["now"], trigger=kw["trigger"])

        sched = {"flywheel": {"judge_checkup_schedule": True}}
        self.assertEqual(jc.tick(self.root, sched, now=NOW, run_fn=fake_run)["status"], "passed")
        self.assertEqual(jc.tick(self.root, sched, now=NOW + dt.timedelta(days=3), run_fn=fake_run)["status"], "idle")
        jc.tick(self.root, sched, now=NOW + dt.timedelta(days=7, minutes=1), run_fn=fake_run)
        self.assertEqual(ran, ["schedule", "schedule"])
        # 门禁：体检过期后按重测间隔自动重跑
        gate_cfg = {"flywheel": {"judge_checkup_gate": True}}
        later = NOW + dt.timedelta(days=30)
        jc.tick(self.root, gate_cfg, now=later, run_fn=fake_run, environ={})
        self.assertEqual(ran[-1], "gate")


class AutoReflectGateTest(unittest.TestCase):
    """门禁接到自动复盘：关时行为不变；开且体检无效时暂停新的自动生效并自动安排重测；体检恢复后自动继续。"""

    setUp = _base.AutoReflectTest.setUp
    tearDown = _base.AutoReflectTest.tearDown
    providers = _base.AutoReflectTest.providers
    notes = _base.AutoReflectTest.notes
    narrow = _base.AutoReflectTest.narrow
    spawn = _base.AutoReflectTest.spawn

    def _gate(self, on: bool):
        cfg = self.kp.load_config()
        cfg.setdefault("flywheel", {})["judge_checkup_gate"] = on
        self.kp._save_config(cfg)

    def test_gate_off_behaves_as_before(self):
        self.notes(5)
        self.assertEqual(self.ar.judge_gate(self.kp, self.kp.load_config()), {"active": False})
        self.assertEqual(self.ar.maybe_trigger(self.kp, trigger="auto", spawn=self.spawn), {"triggered": True, "state": "spawned"})
        self.assertFalse(jc.state_dir(self.state).exists())

    def test_gate_on_pauses_new_auto_effects_and_requests_retest(self):
        self.notes(5)
        self._gate(True)
        retests = []
        self.ar.retest_spawn = retests.append
        try:
            d = self.ar.due(self.kp)
            self.assertEqual(d["state"], "judge_checkup")
            self.assertNotIn("审核", d["text"])
            res = self.ar.maybe_trigger(self.kp, trigger="auto", spawn=self.spawn)
            self.assertEqual(res, {"triggered": False, "state": "judge_checkup"})
            self.assertEqual(self.spawned, [])
            self.assertEqual(len(retests), 1)
            llm = _base.FakeLLM(self.narrow([]))
            out = self.ar.run(self.kp, force=True, llm=llm)
            self.assertEqual(out["reason"], "judge_checkup")
            self.assertEqual(llm.calls, [])
            # 体检恢复有效（裁判与当前选择一致）后自动继续
            _, j, _ = jc.pick_judge(self.state, environ={})
            jc.run(self.state, self.kp.load_config(), judge_fn=good_judge, judge_spec=j, seed=1)
            self.assertNotEqual(self.ar.due(self.kp)["state"], "judge_checkup")
        finally:
            self.ar.retest_spawn = None


if __name__ == "__main__":
    unittest.main()
