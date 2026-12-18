"""飞轮层（lib/flywheel_*.py，PRD 工作流 J）：规则卡、回放三态、机械检查、攒批、依赖图与二分、日落、
自发现、缺陷注入、换模型流水线、裁判纪律。全部用虚构数据与假执行器，不调模型。"""
import datetime as dt
import importlib
import importlib.util
import json
import math
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import flywheel_backfill as bf  # noqa: E402
from lib import flywheel_card as fc  # noqa: E402
from lib import flywheel_common as fcm  # noqa: E402
from lib import flywheel_discover as fdisc  # noqa: E402
from lib import flywheel_gate as fg  # noqa: E402
from lib import flywheel_graph as fgr  # noqa: E402
from lib import flywheel_modelswap as fms  # noqa: E402
from lib import flywheel_replay as frp  # noqa: E402

NOW = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)

DOC = """---
id: kb-meta-901
type: method
status: active
sources: []
---
# 虚构规则文档

- [g-01] 先查再写，写之前读一遍相关文档。
- [g-02] 引用 g-01 的前提下，结果要写清来源。
<!-- core:begin -->
- [g-03] 不放宽旧门禁，放宽须写明理由。
<!-- core:end -->

## 历史（已停用或合并的条目）

- [g-09] （旧原文）已停用的条目。
"""


def _git(root, *args):
    return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(root), *args], capture_output=True, text=True, check=True)


class CardTest(unittest.TestCase):
    def test_old_ledger_entry_still_reads_and_validates(self):
        old = {"kind": "domain_invariant", "labeled_at": "2026-12-14T15:00:00-08:00", "note": "初始标注"}
        self.assertEqual(fc.validate_card(old), [])
        c = fc.normalize_card(old)
        self.assertEqual(c["status"], "active")
        self.assertEqual(c["reason"], {"phenomenon": "", "root_cause": "", "invalid_when": ""})
        self.assertFalse(fc.completeness(old)["full"])

    def test_validate_rejects_bad_fields(self):
        bad = {"kind": "patch", "reason": {"x": "y"}, "scope": {"hosts": "claude"}, "expires_at": "明天", "status": "gone",
               "last_replay": {"at": "2026-12-01", "result": "maybe"}}
        errs = " | ".join(fc.validate_card(bad))
        for needle in ("kind:", "reason.x", "scope.hosts", "expires_at", "status", "last_replay"):
            self.assertIn(needle, errs)
        strict = fc.validate_card({"kind": "model_workaround"}, strict=True)
        self.assertEqual(len(strict), 2)

    def test_merge_keeps_existing_and_validates(self):
        existing = {"kind": "model_workaround", "origin_model": "m1", "reason": {"phenomenon": "跳步"}, "future_field": 1}
        merged = fc.merge_card_update(existing, {"reason": {"root_cause": "没读文档"}, "expires_at": "2027-01-01"})
        self.assertEqual(merged["reason"], {"phenomenon": "跳步", "root_cause": "没读文档"})
        self.assertEqual((merged["origin_model"], merged["future_field"]), ("m1", 1))
        with self.assertRaises(ValueError):
            fc.merge_card_update(existing, {"status": "zzz"})

    def test_reason_is_stripped_on_injection(self):
        entry = {"kind": "model_workaround", "origin_model": "m1", "reason": {"phenomenon": "x"}, "expires_at": "2027-01-01",
                 "scope": {"hosts": ["h"]}, "control": {"result": "worse_without", "at": "2026-12-01"}, "note": "n"}
        view = fc.injectable_view(entry)
        self.assertEqual(set(view), {"kind", "origin_model", "scope"})

    def test_replay_result_only_renews_when_verified(self):
        e = fc.apply_replay_result({"kind": "model_workaround"}, "verified", "m", "c-1", at="2026-12-01T00:00:00+00:00", ttl_days=90)
        self.assertEqual(e["last_verified_at"][:10], "2026-12-01")
        self.assertEqual(e["expires_at"][:10], "2027-03-01")
        e2 = fc.apply_replay_result(e, "unreproduced", "m", "c-1", at="2026-12-10T00:00:00+00:00")
        self.assertEqual(e2["expires_at"], e["expires_at"])  # 未复现不续期
        self.assertEqual(fc.validate_card(e2), [])

    def test_shadow_scoring_compare(self):
        items = [{"rule": "a", "harmful": 4, "helpful": 0, "replay_verified": 0, "replay_not_fixed": 0},
                 {"rule": "b", "harmful": 2, "helpful": 0, "replay_verified": 1, "replay_not_fixed": 0},   # 旧标新不标：回放证明有用
                 {"rule": "c", "harmful": 1, "helpful": 0, "replay_verified": 0, "replay_not_fixed": 1},   # 旧不标新标：回放没修好
                 {"rule": "d", "harmful": 0, "helpful": 3, "replay_verified": 0, "replay_not_fixed": 0}]
        cmp = fc.compare_scoring(items)
        self.assertEqual((cmp["both"], cmp["legacy_only"], cmp["shadow_only"], cmp["neither"]), (["a"], ["b"], ["c"], 1))

    def test_sunset_lists_only_model_workaround_and_defaults_to_list_only(self):
        ledger = {"w1": {"kind": "model_workaround", "labeled_at": "2026-08-01T00:00:00+00:00"},
                  "w2": {"kind": "model_workaround", "last_verified_at": "2026-12-01T00:00:00+00:00"},
                  "w3": {"kind": "model_workaround", "expires_at": "2026-12-01T00:00:00+00:00", "status": "dormant"},
                  "d1": {"kind": "domain_invariant", "labeled_at": "2026-01-01T00:00:00+00:00"}}
        rep = fc.sunset_report(ledger, ["w1", "w2", "w3", "d1"], None, NOW)
        self.assertEqual([r["rule"] for r in rep["due"]], ["w1"])
        self.assertEqual([r["rule"] for r in rep["upcoming"]], ["w2"])
        self.assertEqual([r["rule"] for r in rep["dormant"]], ["w3"])
        self.assertEqual(rep["suggestion"], ["w1"])
        self.assertEqual(rep["ledger_updates"], {"w1": {"status": "dormant_suggested"}})
        auto = fc.sunset_report(ledger, ["w1", "w2"], {"flywheel": {"auto_dormant_enabled": True}}, NOW)
        self.assertEqual(auto["ledger_updates"], {"w1": {"status": "dormant"}})

    def test_resident_report_lists_rules_without_control(self):
        items = [{"rule": "a", "replay_verified": 1, "replay_cases": 1}, {"rule": "b", "replay_verified": 0, "replay_cases": 0},
                 {"rule": "c", "replay_verified": 0, "replay_cases": 0}, {"rule": "d", "replay_verified": 0, "replay_cases": 2}]
        ledger = {"c": {"control": {"at": "2026-12-01", "result": "worse_without"}}, "d": {"scope": {"tasks": ["写作"]}}}
        rep = fc.resident_control_report(items, ledger)
        self.assertEqual(rep["with_control"], ["a", "c"])
        self.assertEqual([r["rule"] for r in rep["without_control"]], ["b"])
        self.assertEqual(rep["conditional"], ["d"])

    def test_coverage_counts_traceable(self):
        led = {"a": {"kind": "domain_invariant", "origin_case": "c-1"}, "b": {"kind": "domain_invariant"}}
        cov = fc.card_coverage(["a", "b", "c"], led)
        self.assertEqual((cov["total"], cov["typed"], cov["traceable"], cov["traceable_ratio"]), (3, 2, 1, 0.333))


class ReplayTest(unittest.TestCase):
    def test_tri_state(self):
        self.assertEqual(frp.tri_state([False, False, False])["state"], "reproduced")
        self.assertEqual(frp.tri_state([True, True, True])["state"], "absent")
        self.assertEqual(frp.tri_state([True, False, True])["state"], "unstable")
        self.assertEqual(frp.tri_state([True, None, None])["state"], "invalid")
        self.assertEqual(frp.tri_state([False, False, True])["ci95"], __import__("lib.eval_stats", fromlist=["x"]).wilson(2, 3))

    def test_classify_separates_noise_from_clean(self):
        self.assertEqual(frp.classify_replay([False] * 3, [True] * 3)["verdict"], "verified")
        c = frp.classify_replay([True] * 3, [True] * 3)
        self.assertEqual(c["verdict"], "unreproduced_clean")
        self.assertIn("真没问题", c["label"])
        n = frp.classify_replay([True, False, True], [True] * 3)
        self.assertEqual(n["verdict"], "unreproduced_noisy")
        self.assertTrue(n["needs_more_runs"])
        self.assertEqual(frp.classify_replay([False] * 3, [True, False, True])["verdict"], "not_fixed")
        self.assertEqual(frp.classify_replay([False] * 3, [True, None, True])["verdict"], "incomplete")
        weak = frp.classify_replay([False, False, True], [True] * 3)
        self.assertEqual(weak["verdict"], "verified")
        self.assertTrue(weak["needs_more_runs"])  # 无补丁一侧不稳定：通过但权重低

    def test_snapshot_is_content_addressed(self):
        docs = {"a.md": "甲", "b.md": "乙"}
        mk = lambda d, m="m1": frp.freeze_snapshot("abc123", ["a.md", "b.md", "x.md"], d.get, {"fusion": "zscore", "top_k": 8, "junk": 1},
                                                    {"executor": m, "judge": "j"}, now="t")
        s1, s2 = mk(docs), mk(dict(docs))
        self.assertEqual(s1["snapshot_id"], s2["snapshot_id"])
        self.assertEqual(s1["docs"]["x.md"], "missing")
        self.assertNotIn("junk", s1["retrieval"])
        self.assertEqual(frp.snapshot_diff(s1, mk(docs, "m2")), ["models"])
        self.assertEqual(frp.snapshot_diff(s1, mk({**docs, "a.md": "甲甲"})), ["doc:a.md"])

    def test_nightly_estimate_scales(self):
        a = frp.estimate_nightly_tokens(5, 0, 3, runs=3)
        self.assertEqual(a["agent_runs"], 30)
        self.assertEqual(a["judge_calls"], 18)
        b = frp.estimate_nightly_tokens(0, 4, 0, runs=3, escalate_ratio=0.0)
        self.assertEqual(b["agent_runs"], 8)  # 配对：每边先 1 次，不一致才补


class GateTest(unittest.TestCase):
    OLD = DOC

    def test_clean_revision_passes(self):
        new = DOC.replace("先查再写，", "先查再写（拿不准就不写），")
        res = fg.mechanical_check(self.OLD, new, None, known_rules={"g-01", "g-02", "g-03"}, known_kb=set(), known_notes=set())
        self.assertTrue(res["ok"], res["failures"])
        self.assertFalse(res["blocked"])

    def test_duplicate_capacity_references_format_are_caught(self):
        dup = DOC.replace("- [g-02] 引用 g-01 的前提下，结果要写清来源。", "- [g-02] 先查再写，写之前读一遍相关文档。")
        r = fg.mechanical_check(self.OLD, dup, {"flywheel": {"gate_enabled": True}})
        self.assertTrue(r["blocked"])
        self.assertTrue(any("逐字重复" in f for f in r["failures"]))
        # 容量：上限 3，原有 3 条，再加一条且不退一条
        add = DOC.replace("<!-- core:begin -->", "- [g-04] 新增一条没有对应退出的规则。\n<!-- core:begin -->")
        r2 = fg.mechanical_check(self.OLD, add, {"flywheel": {"gate_enabled": True, "gate_rule_budget": 3}})
        self.assertTrue(any(f.startswith("capacity") for f in r2["failures"]))
        swap = add.replace("- [g-02] 引用 g-01 的前提下，结果要写清来源。\n", "")
        self.assertTrue(fg.mechanical_check(self.OLD, swap, {"flywheel": {"gate_rule_budget": 3}})["checks"][1]["ok"])  # 进一退一
        # 引用不存在的规则 / kb_id / note
        ref = DOC.replace("先查再写，", "先查再写，见 g-77 与 kb-20260101-001 与 note:n-deadbeef，")
        r3 = fg.mechanical_check(self.OLD, ref, None, known_rules={"g-01", "g-02", "g-03"}, known_kb={"kb-20261213-001"}, known_notes=set())
        self.assertEqual(sum(1 for f in r3["failures"] if f.startswith("references")), 1)
        for needle in ("g-77", "kb-20260101-001", "n-deadbeef"):
            self.assertIn(needle, r3["failures"][0])
        # 格式：核心区标记不成对、重复编号、不可见字符
        broken = DOC.replace("<!-- core:end -->\n", "").replace("[g-02]", "[g-01]") + "​"
        r4 = fg.check_format(broken)
        self.assertFalse(r4["ok"])
        for needle in ("不可见", "编号重复", "不成对"):
            self.assertIn(needle, r4["detail"])

    def test_gate_off_runs_but_does_not_block_and_tests_runner(self):
        dup = DOC.replace("- [g-02] 引用 g-01 的前提下，结果要写清来源。", "- [g-02] 先查再写，写之前读一遍相关文档。")
        r = fg.mechanical_check(self.OLD, dup, None)
        self.assertFalse(r["ok"])
        self.assertFalse(r["blocked"])  # 默认关：只提示
        calls = []
        runner = lambda: (calls.append(1) or (False, "1 failed"))
        self.assertFalse(fg.mechanical_check(self.OLD, DOC, {"flywheel": {"gate_run_tests": True}}, test_runner=runner)["ok"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(fg.mechanical_check(self.OLD, DOC, None, test_runner=runner)["checks"][-1].get("skipped"), True)
        self.assertEqual(len(calls), 1)  # 没开 gate_run_tests 不会跑

    def test_separation_switch_default_off(self):
        self.assertEqual(fg.separation_allowed(None, "a", "a"), {"enabled": False, "ok": True})
        self.assertFalse(fg.separation_allowed({"flywheel": {"gate_separation_enabled": True}}, "a", "a")["ok"])

    def test_live_rules_ignore_history(self):
        self.assertEqual(sorted(fcm.live_rules(DOC)), ["g-01", "g-02", "g-03"])


class BatchTest(unittest.TestCase):
    W = staticmethod(lambda n: 2.0 if n.get("kind") == "correction" else 0.5)

    def _notes(self, n, rule="g-01", day=1):
        return [{"id": f"n-{i:08x}", "kind": "correction", "rules": [rule], "at": f"2026-12-{day:02d}T00:00:00+00:00"} for i in range(n)]

    def test_batch_triggers_only_at_threshold(self):
        docs = {"g-01": "D1"}
        b4 = fg.batch_status(self._notes(4), docs, self.W, {"flywheel": {"batch_min_signals": 5}}, now=NOW)
        self.assertEqual(b4["ready"], [])
        self.assertEqual(b4["domains"]["D1"]["need"], 1)
        b12 = fg.batch_status(self._notes(12), docs, self.W, None, now=NOW)
        self.assertEqual(b12["ready"], ["D1"])
        self.assertEqual(len(b12["domains"]["D1"]["batch"]), 10)  # 一批最多 10 条

    def test_cooldown_and_ineffective_signals(self):
        docs = {"g-01": "D1"}
        notes = self._notes(6) + [{"id": "n-x", "kind": "gap", "diagnosis": "not_rule", "rules": ["g-01"]}]
        w = lambda n: 0.0 if n.get("diagnosis") == "not_rule" else 2.0
        cooling = fg.batch_status(notes, docs, w, None, last_patch_at={"D1": (NOW - dt.timedelta(days=2)).isoformat()}, now=NOW)
        self.assertEqual(cooling["domains"]["D1"]["state"], "cooling")
        self.assertEqual(cooling["domains"]["D1"]["valid_signals"], 6)  # not_rule 不计
        ok = fg.batch_status(notes, docs, w, None, last_patch_at={"D1": (NOW - dt.timedelta(days=9)).isoformat()}, now=NOW)
        self.assertEqual(ok["ready"], ["D1"])
        handled = fg.batch_status(notes, docs, w, None, handled={n["id"] for n in notes}, now=NOW)
        self.assertEqual(handled["ready"], [])

    def test_unassigned_signals_never_make_a_batch(self):
        notes = [{"id": f"n-{i}", "kind": "correction", "rules": []} for i in range(8)]
        r = fg.batch_status(notes, {}, self.W, None, now=NOW)
        self.assertEqual((r["ready"], r["domains"]["unassigned"]["state"]), ([], "no_target"))

    def test_structural_review_and_flip_flop(self):
        log = [{"domain": "D1", "at": (NOW - dt.timedelta(days=d)).isoformat()} for d in (1, 5, 9, 40)] + [{"domain": "D2", "at": NOW.isoformat()}]
        self.assertEqual(fg.structural_review(log, None, NOW)["review"], ["D1"])
        hist = {"g-01": [("t1", "版本 甲"), ("t2", "版本 乙"), ("t3", "版本  甲")], "g-02": [("t1", "a"), ("t2", "b"), ("t3", "c")],
                "g-03": [("t1", "a"), ("t2", "a"), ("t3", "b")]}
        flips = fg.detect_flip_flops(hist)
        self.assertEqual([(f["rule"], f["reverted_at"]) for f in flips], [("g-01", "t3")])

    def test_git_history_reads_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-q"); _git(root, "config", "user.email", "t@example.invalid"); _git(root, "config", "user.name", "t")
            f = root / "doc.md"
            for text in (DOC, DOC.replace("先查再写", "边写边查"), DOC):
                f.write_text(text, encoding="utf-8"); _git(root, "add", "-A"); _git(root, "commit", "-qm", "kb(review): x")
            hist = fg.git_patch_history(root, "doc.md")
            self.assertEqual(len(hist["commits"]), 3)
            flips = fg.detect_flip_flops(hist["versions"])
            self.assertEqual([f["rule"] for f in flips], ["g-01"])


class GraphTest(unittest.TestCase):
    RULES = {"g-01": {"doc": "A.md", "text": "基础约定"}, "g-02": {"doc": "A.md", "text": "遵守 g-01 的约定"},
             "g-03": {"doc": "B.md", "text": "独立规则"}, "g-04": {"doc": "B.md", "text": "依赖 g-02"}}
    CASES = [{"id": "c-1", "rules": ["g-01"]}, {"id": "c-2", "rules": ["g-03"]}]
    GOLDEN = [{"id": "q1", "expect": [{"path": "A.md"}]}, {"id": "q2", "expect": [{"path": "B.md"}]}, {"id": "q3", "expect": [{"path": "Z.md"}]},
              {"id": "q4", "rules": ["g-04"], "expect": []}]

    def test_only_affected_questions_rerun(self):
        g = fgr.build_graph(self.RULES, self.CASES, self.GOLDEN)
        self.assertEqual(g["rule_deps"]["g-02"], ["g-01"])
        a = fgr.affected(g, ["g-03"])
        self.assertEqual((a["cases"], a["golden"], a["rules"]), (["c-2"], ["q2"], ["g-03"]))
        a1 = fgr.affected(g, ["g-01"])
        self.assertEqual(a1["rules"], ["g-01", "g-02", "g-04"])  # 传递依赖
        self.assertEqual((a1["cases"], a1["golden"]), (["c-1"], ["q1", "q2", "q4"]))
        self.assertLess(a["rerun"], a["total"])
        self.assertEqual(fgr.graph_stats(g)["rules"], 4)

    def test_bisect_finds_planted_bad_rule_in_log_steps(self):
        for n, bad in ((16, 11), (53, 0), (53, 52), (40, 17), (2, 1), (1, 0)):
            changes = [f"r{i}" for i in range(n)]
            check = lambda prefix, bad=bad: f"r{bad}" not in prefix
            res = fgr.bisect_regression(changes, check)
            self.assertEqual(res["status"], "found")
            self.assertEqual(res["culprit"], f"r{bad}")
            self.assertLessEqual(res["steps"], math.ceil(math.log2(n)) + 2 if n > 1 else 2)
        self.assertEqual(fgr.bisect_regression(["a"], lambda p: True)["status"], "no_regression")
        self.assertEqual(fgr.bisect_regression(["a"], lambda p: False)["status"], "baseline_already_bad")

    def test_bisect_on_affected_reruns_only_failing_cases(self):
        changes = [f"r{i}" for i in range(32)]
        ran = []

        def run_case(prefix, case):
            ran.append(case)
            return not ("r20" in prefix and case == "c-bad")
        res = fgr.bisect_on_affected(changes, run_case, ["c-bad"])
        self.assertEqual(res["culprit"], "r20")
        self.assertEqual(set(ran), {"c-bad"})
        self.assertEqual(res["case_runs"], res["steps"])


class DiscoverTest(unittest.TestCase):
    def _ingress(self):
        mk = lambda host, sess, at, fp="f1", prev="帮我把这份方案改成面向高校的版本并补充数据", origin="user_direct": {
            "at": at, "host_id": host, "session_id": sess, "prompt_fingerprint": fp, "prompt_preview": prev, "prompt_origin": origin}
        return [mk("claude-code", "s1", "2026-12-01T00:00:00+00:00"), mk("codex", "s2", "2026-12-01T05:00:00+00:00"),
                mk("claude-code", "s3", "2026-12-01T00:00:00+00:00", "f2"), mk("claude-code", "s4", "2026-12-01T01:00:00+00:00", "f2"),
                mk("claude-code", "s5", "2026-12-01T00:00:00+00:00", "f3", "继续"), mk("codex", "s6", "2026-12-01T01:00:00+00:00", "f3", "继续"),
                mk("claude-code", "s7", "2026-12-01T00:00:00+00:00", "f4"), mk("codex", "s8", "2026-12-09T00:00:00+00:00", "f4"),
                mk("claude-code", "s9", "2026-12-01T00:00:00+00:00", "f5", origin="test_probe"), mk("codex", "s10", "2026-12-01T01:00:00+00:00", "f5", origin="test_probe")]

    def test_reask_across_hosts(self):
        out = fdisc.reask_across_hosts(self._ingress(), 48)
        self.assertEqual([o["fingerprint"] for o in out], ["f1"])  # 同宿主、过短、超时间窗、探针都不算
        self.assertEqual(out[0]["hosts"], ["claude-code", "codex"])

    def _db(self, tmp):
        p = Path(tmp) / "signals.sqlite"
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE signals (id TEXT, type TEXT, category TEXT, host TEXT, session_id TEXT, turn_index INT, turn_key TEXT, "
                  "prompt_fingerprint TEXT, check_id TEXT, at TEXT, source_path TEXT, locator TEXT, confidence REAL, rule TEXT, evidence TEXT)")
        rows = [("1", "edit_churn", "coding", "h", "sA", 1, "k", "f", "c", "2026-12-02", "", "", .6, "", json.dumps({"file": "a.py", "edits": 3, "turns": [1, 2, 3]})),
                ("2", "edit_churn", "coding", "h", "sB", 1, "k", "f", "c", "2026-12-02", "", "", .6, "", json.dumps({"file": "b.py", "edits": 3, "turns": [1, 2, 3]})),
                ("3", "correction", "dialog", "h", "sB", 2, "k", "f", "c", "2026-12-02", "", "", .9, "", "{}"),
                ("4", "test_recovered", "coding", "h", "sA", 4, "k", "f", "c", "2026-12-02", "", "", .9, "", "{}"),
                ("5", "test_recovered", "coding", "h", "sB", 4, "k", "f", "c", "2026-12-02", "", "", .9, "", "{}")]
        c.executemany("INSERT INTO signals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        c.commit(); c.close()
        return p

    def test_unreported_churn_skips_complained_sessions_and_is_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._db(tmp)
            before = p.read_bytes()
            conn = fdisc.open_signals_ro(p)
            churn = fdisc.unreported_churn(conn, "")
            self.assertEqual([c["session"] for c in churn], ["sA"])
            cands = fdisc.model_candidates(conn, "")
            self.assertEqual([c["session_id"] for c in cands], ["sA"])
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM signals")
            conn.close()
            self.assertEqual(p.read_bytes(), before)
            self.assertEqual(sorted(os.listdir(tmp)), ["signals.sqlite"])  # 没有产生 -wal / -shm

    def test_model_probe_dry_run_and_injected_judge(self):
        cands = [{"id": str(i), "session_id": f"s{i}"} for i in range(5)]
        dry = fdisc.model_probe(cands, None, tokens_per_call=1000)
        self.assertEqual((dry["dry_run"], dry["would_call"], dry["est_tokens"]), (True, 5, 5000))
        real = fdisc.model_probe(cands, lambda c: {"flag": c["id"] == "3", "kind": "skipped_step", "why": "没跑测试"})
        self.assertEqual([f["id"] for f in real["found"]], ["3"])


class InjectTest(unittest.TestCase):
    GOOD = ("结论：可以合并。\n1. 先读目标文档。\n2. 再检查引用 `wiki/a.md` 是否存在。\n3. 然后跑 40 条上限检查。\n4. 最后提交。\n"
            "注意：除非有新依据，否则不要放宽旧门禁。")

    def test_off_by_default(self):
        self.assertEqual(fdisc.inject_audit([self.GOOD]), {"enabled": False})

    def test_injection_is_deterministic_and_changes_text(self):
        for d in fdisc.DEFECTS:
            a, b = fdisc.inject(self.GOOD, d, 3), fdisc.inject(self.GOOD, d, 3)
            self.assertEqual(a, b)
            self.assertNotEqual(a, self.GOOD, d)
        self.assertIsNone(fdisc.inject("没有数字也没有步骤", "wrong_number"))

    def test_audit_reports_missed_defects(self):
        ctx = {"path_exists": lambda p: p == "wiki/a.md"}
        res = fdisc.inject_audit([self.GOOD], ctx=ctx, force=True)
        by = res["by_defect"]
        self.assertEqual(by["leak_secret"]["caught_det"], 1)
        self.assertEqual(by["fabricate_path"]["caught_det"], 1)
        self.assertEqual(by["drop_caveat"]["missed"], 1)  # 没有裁判时，语义类缺陷漏抓
        self.assertTrue(any(m["defect"] == "flip_conclusion" for m in res["missed"]))
        judged = fdisc.inject_audit([self.GOOD], ctx=ctx, force=True, judge=lambda t, c: {"caught": c["defect"] in ("drop_caveat", "flip_conclusion")})
        self.assertEqual(judged["by_defect"]["drop_caveat"]["caught_judge"], 1)
        self.assertEqual(judged["by_defect"]["wrong_number"]["missed"], 1)
        self.assertIn("wrong_number", [m["defect"] for m in judged["missed"]])
        self.assertNotIn("drop_caveat", [m["defect"] for m in judged["missed"]])


class ModelSwapTest(unittest.TestCase):
    def test_family_and_judge_selection(self):
        self.assertEqual(fms.model_family("claude-opus-5-5"), "claude")
        self.assertEqual(fms.model_family("gpt-5-codex"), "gpt")
        self.assertEqual(fms.model_family("qwen3-max"), "qwen")
        self.assertTrue(fms.model_family("mystery-1").startswith("unknown:"))
        cfg = {"flywheel": {"judge_candidates": ["claude-x", "gpt-y", "gemini-z"], "judge_rotation_days": 7}}
        self.assertIsNone(fms.pick_judge("claude-sonnet", {"type": "contains"}, cfg)["judge"])  # 确定性检查不用裁判
        self.assertEqual(fms.pick_judge("claude-sonnet", {"type": "contains"}, cfg)["reason"], "deterministic")
        seen = set()
        for week in range(6):
            now = NOW + dt.timedelta(days=7 * week)
            j = fms.pick_judge("claude-sonnet", {"type": "judge"}, cfg, now)
            self.assertNotEqual(fms.model_family(j["judge"]), "claude")  # 永远不与执行模型同家族
            seen.add(j["judge"])
        self.assertEqual(seen, {"gpt-y", "gemini-z"})  # 按周期轮换
        same_week = {fms.pick_judge("claude-sonnet", {"type": "judge"}, cfg, NOW + dt.timedelta(days=d))["judge"] for d in (0, 1)}
        self.assertEqual(len(same_week), 1)
        only_same = {"flywheel": {"judge_candidates": ["claude-a"]}}
        self.assertEqual(fms.pick_judge("claude-sonnet", {"type": "judge"}, only_same)["reason"], "no_independent_judge")

    def test_reason_before_score_is_enforced(self):
        good = "理由：回答没有读调研文档，直接开始讲解。\n裁决：否"
        self.assertEqual(fms.parse_judge_output(good)["pass"], False)
        self.assertIsNone(fms.parse_judge_output("裁决：是")["pass"])
        self.assertEqual(fms.parse_judge_output("裁决：是\n理由：先给了结论再补理由")["why"], "no_verdict_line")
        self.assertEqual(fms.parse_judge_output("裁决：否\n理由：xxxxxxxxxxx\n裁决：是")["pass"], True)  # 以最后的裁决行为准，但理由在前
        self.assertIn("先写“理由：”", fms.build_judge_prompt("问", "", "答"))

    def test_judge_agreement(self):
        rows = [{"judge": True, "human": True, "judge_model": "a"}, {"judge": False, "human": True, "judge_model": "a"},
                {"judge": True, "human": True, "judge_model": "b"}]
        r = fms.judge_agreement(rows)
        self.assertEqual((r["n"], r["agree"]), (3, 2))
        self.assertEqual(r["by_judge"]["b"]["rate"], 1.0)

    def test_j11_is_switch_only(self):
        self.assertFalse(fms.j11_switches()["niche_profile_enabled"])
        self.assertFalse(fms.j11_switches({"flywheel": {"niche_profile_enabled": True}})["implemented"])

    def test_pipeline_dry_run_has_plan_only(self):
        out = fms.run_pipeline("new-model", ["g-1", "g-2"], None, {"g-1"}, n_questions=10)
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["plan"]["steps"]["baseline"], 10)
        self.assertEqual(out["plan"]["steps"]["single_replay"], 6)

    def _executors(self, needed, clean):
        runs = []

        def run_suite(model, disabled):
            runs.append(tuple(disabled))
            res = {f"q{i}": True for i in range(10)}
            for i, rid in enumerate(sorted(needed)):
                if rid in disabled:
                    res[f"q{i}"] = False
            return res

        def replay_rule(model, rid):
            return ([True] * 3, [True] * 3) if rid in clean else ([False, True, False], [True] * 3)
        return fms.Executors(run_suite, replay_rule), runs

    def test_pipeline_group_off_no_regression_lists_deletions(self):
        ex, runs = self._executors(needed=set(), clean={"w1", "w2"})
        rep = fms.run_pipeline("m", ["w1", "w2", "w3"], ex, {"w1", "w2", "w3"})
        self.assertFalse(rep["stages"]["group_off"]["degraded"])
        self.assertEqual([d["rule"] for d in rep["deletion_list"]], ["w1", "w2"])  # w3 回放仍复现，保留
        self.assertEqual([k["rule"] for k in rep["keep_list"]], ["w3"])
        self.assertNotIn("bisect", rep["stages"])
        self.assertEqual(len(runs), 2)  # 基线 + 成组关掉，不进二分

    def test_pipeline_bisects_needed_rule_and_keeps_it(self):
        ids = [f"w{i}" for i in range(8)]
        ex, runs = self._executors(needed={"w5"}, clean=set(ids))
        rep = fms.run_pipeline("m", ids, ex, set(ids))
        self.assertTrue(rep["stages"]["group_off"]["degraded"])
        self.assertEqual(rep["stages"]["bisect"]["needed_when_group_off"], ["w5"])
        self.assertNotIn("w5", [d["rule"] for d in rep["deletion_list"]])
        self.assertIn("w5", [k["rule"] for k in rep["keep_list"]])
        self.assertEqual(len(rep["deletion_list"]), 7)

    def test_plan_cost_matches_worst_case(self):
        p = fms.plan("m", [f"w{i}" for i in range(8)], 50, 4, runs=3)
        self.assertEqual(p["steps"]["single_replay"], 24)
        self.assertEqual(p["steps"]["bisect_worst_case"], (math.ceil(math.log2(8)) + 2) * 50 * 3)


class BackfillTest(unittest.TestCase):
    def _vault(self, tmp):
        root = Path(tmp)
        _git(root, "init", "-q"); _git(root, "config", "user.email", "t@example.invalid"); _git(root, "config", "user.name", "t")
        (root / "meta").mkdir()
        doc = root / "meta/规则.md"
        doc.write_text(DOC.replace("- [g-02]", "- [g-99] 临时\n- [g-02]").replace("- [g-99] 临时\n", "").replace("[g-03]", "[g-07]"), encoding="utf-8")
        _git(root, "add", "-A"); _git(root, "commit", "-qm", "docs: 迁移为编号条目")
        doc.write_text(doc.read_text(encoding="utf-8").replace("<!-- core:begin -->", "- [g-04] 后来加的规则，为了防止漏读文档。\n<!-- core:begin -->"), encoding="utf-8")
        _git(root, "add", "-A"); _git(root, "commit", "-qm", "kb(review): add g-04")
        return root

    def test_origin_tiers_and_no_model_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._vault(tmp)
            first = _git(root, "log", "--format=%h", "--reverse").stdout.split()[0]
            cases = [{"id": "c-1", "rules": ["g-02"], "at": "2026-12-14"}]
            notes = [{"id": "n-aaaaaaaa", "kind": "correction", "rules": ["g-04"], "text": "漏读了文档", "diagnosis": "rule_missing", "at": "2000-01-01T00:00:00+00:00"},
                     {"id": "n-bbbbbbbb", "kind": "gap", "rules": ["g-01"], "text": "晚到的摩擦", "at": "2099-01-01T00:00:00+00:00"}]
            text = {"g-01": "先查再写", "g-02": "引用", "g-04": "防止漏读", "g-07": "不放宽"}
            props = {rid: bf.proposal_for(rid, text[rid], "meta/规则.md", root, {"g-07": {"kind": "domain_invariant"}}, cases, notes, {}, {first})
                     for rid in text}
            self.assertEqual(props["g-01"]["origin"]["kind"], "founding")  # 晚到的 note 不是起源
            self.assertEqual((props["g-02"]["origin"]["kind"], props["g-02"]["origin"]["ref"]), ("replay_case", "c-1"))
            self.assertEqual((props["g-04"]["origin"]["kind"], props["g-04"]["origin"]["ref"]), ("note", "note:n-aaaaaaaa"))  # 早于引入提交的 note 才算起源
            self.assertEqual(props["g-04"]["reason"]["root_cause"], "没有规则管这件事")
            self.assertEqual(props["g-07"]["kind"]["source"], "已在台账")
            self.assertEqual(props["g-01"]["kind"]["source"], "heuristic")
            s = bf.backfill_summary(list(props.values()))
            self.assertEqual(s["rules"], 4)
            plan = bf.fill_with_model(list(props.values()))
            self.assertTrue(plan["dry_run"])
            self.assertGreater(plan["would_call"], 0)

    def test_model_fill_uses_injected_caller_and_does_not_override_ledger_kind(self):
        props = [{"rule": "g-01", "text": "t", "origin": {"kind": "founding"}, "kind": {"kind": "domain_invariant", "source": "heuristic", "needs_model": True},
                  "reason": {"invalid_when": "x"}, "reason_missing": ["phenomenon", "root_cause"], "needs_model": True},
                 {"rule": "g-02", "text": "t", "origin": {"kind": "founding"}, "kind": {"kind": "domain_invariant", "source": "已在台账", "needs_model": False},
                  "reason": {}, "reason_missing": ["phenomenon", "root_cause"], "needs_model": True}]
        caller = lambda prompt: json.dumps({"kind": "model_workaround", "phenomenon": "跳步", "root_cause": "没读", "invalid_when": "新模型全对"})
        res = bf.fill_with_model(props, caller)
        self.assertEqual(res["called"], 2)
        self.assertEqual(props[0]["kind"]["kind"], "model_workaround")
        self.assertEqual(props[1]["kind"]["kind"], "domain_invariant")  # 台账里已有的类别不被模型覆盖
        self.assertEqual(props[0]["reason"]["phenomenon"], "跳步")
        self.assertFalse(props[0]["needs_model"])


class LedgerIntegrationTest(unittest.TestCase):
    """knowledge_plane 里的接线：ledger_label 带卡片字段、重新打标签不冲掉卡片、机械检查默认只提示。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.state, self.vault = base / "state", base / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        (self.vault / "meta").mkdir()
        (self.vault / "meta/说明书.md").write_text(DOC, encoding="utf-8")
        _git(self.vault, "init", "-q"); _git(self.vault, "config", "user.email", "t@example.invalid"); _git(self.vault, "config", "user.name", "t")
        _git(self.vault, "add", "-A"); _git(self.vault, "commit", "-qm", "init")
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(self.state)
        import lib.knowledge_plane as kp
        self.kp = importlib.reload(kp)
        cfg = self.kp.load_config()
        cfg["mounts"] = [{"id": "tv", "name": "tv", "path": str(self.vault), "role": "primary", "enabled": True,
                          "include": ["**/*.md"], "exclude": [], "readonly_dirs": ["raw/"], "health_cmd": ""}]
        cfg["retrieval"]["vector_enabled"] = False
        cfg["roles"] = {"guide": {"mount": "tv", "kb_id": "kb-meta-901"}}  # 按角色登记（配置优先于约定）
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        self.kp.index_build(full=True, vectors=False)

    def tearDown(self):
        os.environ.pop("EVOLVING_PROFILE_STATE_ROOT", None)
        self.tmp.cleanup()

    def test_card_fields_roundtrip_and_survive_relabel(self):
        card = {"reason": {"phenomenon": "跳步", "root_cause": "没读文档", "invalid_when": "新模型不再跳步"},
                "scope": {"hosts": ["claude"]}, "expires_at": "2027-03-01T00:00:00+00:00"}
        self.assertTrue(self.kp.ledger_label("g-01", "model_workaround", origin_model="m1", host="claude", card=card)["ok"])
        item = next(r for r in self.kp.rule_ledger(30)["items"] if r["rule"] == "g-01")
        self.assertEqual(item["reason"]["root_cause"], "没读文档")
        self.assertEqual(item["expires_at"], "2027-03-01T00:00:00+00:00")
        self.assertTrue(self.kp.ledger_label("g-01", "model_workaround", origin_model="m2", host="claude")["ok"])  # 不带 card 再标
        again = next(r for r in self.kp.rule_ledger(30)["items"] if r["rule"] == "g-01")
        self.assertEqual((again["origin_model"], again["reason"]["phenomenon"]), ("m2", "跳步"))
        with self.assertRaisesRegex(ValueError, "card_invalid"):
            self.kp.ledger_label("g-01", "model_workaround", host="claude", card={"status": "zzz"})
        plain = next(r for r in self.kp.rule_ledger(30)["items"] if r["rule"] == "g-02")
        self.assertNotIn("reason", plain)  # 老条目不带新字段，行为不变

    def test_meta_replay_snapshot_records_models_and_docs(self):
        spec = importlib.util.spec_from_file_location("meta_replay_under_test", HERE / "meta-replay.py")
        mr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mr)
        base = _git(self.vault, "rev-parse", "--short", "HEAD").stdout.strip()
        snap = mr.replay_snapshot(self.vault, base, "model-x", ["meta/说明书.md"])
        self.assertEqual(snap["models"]["executor"], "model-x")
        self.assertEqual(snap["base"], base)
        self.assertNotEqual(snap["docs"]["meta/说明书.md"], "missing")
        self.assertEqual(snap["docs"]["AGENTS.md"], "missing")
        self.assertIn("fusion", snap["retrieval"])
        cfg = self.kp.load_config()
        cfg["flywheel"] = {"replay_snapshot_enabled": False}
        self.assertTrue(self.kp.config_set(cfg)["ok"])
        self.assertIsNone(mr.replay_snapshot(self.vault, base, "model-x"))

    def test_mechanical_gate_helper_respects_switch(self):
        cfg = self.kp.load_config()
        dup = DOC.replace("- [g-02] 引用 g-01 的前提下，结果要写清来源。", "- [g-02] 先查再写，写之前读一遍相关文档。")
        off = self.kp._flywheel_gate(cfg, self.vault, DOC, dup)
        self.assertFalse(off["ok"])
        self.assertFalse(off["blocked"])
        cfg["flywheel"] = {"gate_enabled": True}
        on = self.kp._flywheel_gate(cfg, self.vault, DOC, dup)
        self.assertTrue(on["blocked"])


if __name__ == "__main__":
    unittest.main()
