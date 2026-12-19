"""样本门槛：到线 / 未到线 / 无数据 / 无门槛 / 无增长 / 有增长算 ETA、上游卡住、真实取数函数、接口字段。数据全为虚构。"""
import datetime as dt
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ep7_projection as ep7  # noqa: E402
import sample_gates as sg  # noqa: E402

TODAY = dt.date(2026, 12, 18)
CFG = {"paths": {"credits_db": "eval/utility/credits.sqlite", "replay_dir": "eval/utility/replay",
                 "shadow_log": "eval/utility/router-shadow.jsonl", "arbiter_export": "eval/utility/arbiter-labels.jsonl"},
       "credits": {"min_samples": 3}, "demotion": {"min_samples": 5}, "report": {"min_samples_per_host": 30},
       "thompson_ranking": {"gate_open": False}, "policy_router": {"min_shadow_decisions_to_enable": 200},
       "arbiter": {"min_labels_to_train": 500},
       "mechanisms": [{"id": "K1", "data_gate": "累计 >= 200 次配对后才作为净值证据"}]}
REGISTRY = {"mechanisms": [{"id": "utility_k7", "wiring": {"status": "unwired"}}, {"id": "a"}, {"id": "b"}]}


def fixed(values: dict):
    """把每道门的测量换成固定值（current, threshold, 附加字段）。没列出的门一律“读不到”。"""
    out = {}
    for gid in sg.GATE_IDS:
        spec = values.get(gid)
        if spec is None:
            out[gid] = lambda ctx: {"current": None, "unknown_reason": "测试里没给"}
        else:
            out[gid] = (lambda s: (lambda ctx: dict(s)))(spec)
    return out


def hist(gid: str, points: dict) -> list:
    return [{"day": day, "values": {gid: value}} for day, value in sorted(points.items())]


def by_id(result):
    return {g["id"]: g for g in result["gates"]}


class GateMathTest(unittest.TestCase):
    def run_one(self, spec, history=None, **extra):
        values = {"k1_replay_pairs": spec, **extra}
        return by_id(sg.collect(Path("/nonexistent"), history=history or [], today=TODAY, measures=fixed(values)))

    def test_reached(self):
        g = self.run_one({"current": 250, "threshold": 200})["k1_replay_pairs"]
        self.assertEqual(g["state"], "reached")
        self.assertEqual(g["progress"], 1.0)
        self.assertIsNone(g["eta_date"])

    def test_no_data_is_unknown_with_reason_and_no_numbers_made_up(self):
        g = self.run_one({"current": None, "unknown_reason": "信用库读不了"})["k1_replay_pairs"]
        self.assertEqual(g["state"], "unknown")
        self.assertEqual(g["blocked_reason"], "信用库读不了")
        self.assertIsNone(g["current"])
        self.assertIsNone(g["rate_per_day"])

    def test_missing_threshold_is_marked_not_invented(self):
        g = self.run_one({"current": 12, "threshold": None})["k1_replay_pairs"]
        self.assertEqual(g["state"], "unknown")
        self.assertEqual(g["threshold_source"], sg.NO_THRESHOLD)
        self.assertEqual(g["blocked_reason"], sg.NO_THRESHOLD)
        self.assertEqual(g["current"], 12)

    def test_growth_gives_rate_and_eta(self):
        history = hist("k1_replay_pairs", {"2026-12-11": 40, "2026-12-15": 60})
        g = self.run_one({"current": 110, "threshold": 200}, history)["k1_replay_pairs"]
        self.assertEqual(g["state"], "collecting")
        self.assertEqual(g["rate_per_day"], 10.0)  # (110 - 40) / 7
        self.assertEqual(g["eta_date"], "2026-12-27")  # 还差 90，每天 10
        self.assertFalse(g["stalled_7d"])

    def test_partial_window_uses_earliest_point(self):
        g = self.run_one({"current": 30, "threshold": 200}, hist("k1_replay_pairs", {"2026-12-16": 10}))["k1_replay_pairs"]
        self.assertEqual(g["rate_window_days"], 2)
        self.assertEqual(g["rate_per_day"], 10.0)
        self.assertEqual(g["eta_date"], "2027-01-04")

    def test_no_growth_for_seven_days_is_blocked_with_reason(self):
        history = hist("k1_replay_pairs", {"2026-12-10": 5, "2026-12-14": 5})
        g = self.run_one({"current": 5, "threshold": 200, "stall_hint": "夜间重放没在跑"}, history)["k1_replay_pairs"]
        self.assertEqual(g["state"], "blocked")
        self.assertTrue(g["stalled_7d"])
        self.assertIn("近 7 天没有新增，按现在的速度到不了", g["blocked_reason"])
        self.assertIn("夜间重放没在跑", g["blocked_reason"])
        self.assertIsNone(g["eta_date"])

    def test_no_history_yet_is_collecting_without_eta(self):
        g = self.run_one({"current": 5, "threshold": 200})["k1_replay_pairs"]
        self.assertEqual(g["state"], "collecting")
        self.assertIsNone(g["rate_per_day"])
        self.assertIn("不满一天", g["eta_note"])

    def test_zero_with_stall_hint_is_blocked_even_without_history(self):
        g = self.run_one({"current": 0, "threshold": 200, "stall_hint": "重放没在跑"})["k1_replay_pairs"]
        self.assertEqual(g["state"], "blocked")
        self.assertEqual(g["blocked_reason"], "重放没在跑")

    def test_hard_block_wins_even_when_growing(self):
        values = {"k7_router_shadow": {"current": 3, "threshold": 200, "hard_block": "注入路径没接上"}}
        history = hist("k7_router_shadow", {"2026-12-11": 0})
        g = by_id(sg.collect(Path("/x"), history=history, today=TODAY, measures=fixed(values)))["k7_router_shadow"]
        self.assertEqual(g["state"], "blocked")
        self.assertEqual(g["blocked_reason"], "注入路径没接上")

    def test_downstream_names_the_blocked_upstream(self):
        values = {"k1_replay_pairs": {"current": 0, "threshold": 200, "stall_hint": "重放没在跑"},
                  "k9_utility_board": {"current": 0, "threshold": 30}}
        rows = by_id(sg.collect(Path("/x"), history=[], today=TODAY, measures=fixed(values)))
        self.assertEqual(rows["k9_utility_board"]["state"], "blocked")
        self.assertIn("上游 K1", rows["k9_utility_board"]["blocked_reason"])
        self.assertIn("重放没在跑", rows["k9_utility_board"]["blocked_reason"])

    def test_summary_counts_and_next_eta(self):
        values = {"k1_replay_pairs": {"current": 250, "threshold": 200},
                  "k7_router_shadow": {"current": 100, "threshold": 200},
                  "k8_arbiter_labels": {"current": 100, "threshold": 500}}
        history = hist("k7_router_shadow", {"2026-12-11": 30}) + hist("k8_arbiter_labels", {"2026-12-11": 30})
        result = sg.collect(Path("/x"), history=history, today=TODAY, measures=fixed(values))
        s = result["summary"]
        self.assertEqual(s["total"], len(sg.GATES))
        self.assertEqual(s["reached"], 1)
        self.assertEqual(s["next_eta"]["id"], "k7_router_shadow")
        for gate in result["gates"]:
            self.assertIn(gate["state"], sg.STATES)
            for key in ("id", "prd", "title", "what_it_unlocks", "current", "threshold", "unit", "source", "depends_on", "state",
                        "blocked_reason", "rate_per_day", "eta_date", "next_step", "auto_action"):
                self.assertIn(key, gate)

    def test_a_crashing_measure_only_affects_its_own_gate(self):
        measures = fixed({"k7_router_shadow": {"current": 1, "threshold": 200}})
        measures["k1_replay_pairs"] = lambda ctx: 1 / 0
        rows = by_id(sg.collect(Path("/x"), history=[], today=TODAY, measures=measures))
        self.assertEqual(rows["k1_replay_pairs"]["state"], "unknown")
        self.assertIn("ZeroDivisionError", rows["k1_replay_pairs"]["blocked_reason"])
        self.assertEqual(rows["k7_router_shadow"]["current"], 1)


class MeasureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def ctx(self):
        return sg.Ctx(self.root, CFG, REGISTRY)

    def test_k1_threshold_comes_from_the_data_gate_text(self):
        self.assertEqual(sg.k1_threshold(CFG), 200)
        self.assertIsNone(sg.k1_threshold({"mechanisms": []}))

    def test_credits_missing_reads_as_zero_and_replay_not_running(self):
        m = sg.m_k1(self.ctx())
        self.assertEqual(m["current"], 0)
        self.assertEqual(m["threshold"], 200)
        self.assertIn("没在跑", m["stall_hint"])

    def test_credits_counts_pairs_families_and_per_memory_samples(self):
        db = self.root / "eval/utility/credits.sqlite"
        db.parent.mkdir(parents=True)
        conn = sqlite3.connect(db)
        conn.executescript("CREATE TABLE pair_results (task_id TEXT, family TEXT, revoked_at TEXT);"
                           "CREATE TABLE memory_events (event_id TEXT, memory_id TEXT, revoked_at TEXT);")
        conn.executemany("INSERT INTO pair_results VALUES (?,?,?)", [("t1", "claude", None), ("t2", "claude", None), ("t3", "codex", None), ("t4", "codex", "x")])
        conn.executemany("INSERT INTO memory_events VALUES (?,?,?)", [("e1", "m1", None), ("e2", "m1", None), ("e3", "m2", None), ("e4", "m1", "x")])
        conn.commit()
        conn.close()
        (self.root / "eval/utility/replay").mkdir(parents=True)
        (self.root / "eval/utility/replay/r.json").write_text("{}")
        ctx = self.ctx()
        self.assertEqual(sg.m_k1(ctx)["current"], 3)
        self.assertIsNone(sg.m_k1(ctx)["stall_hint"])
        self.assertEqual(sg.m_k9(ctx)["current"], 2)
        self.assertEqual(sg.m_k4(ctx)["current"], 2)
        self.assertEqual(sg.m_k8(ctx)["current"], 3)

    def test_k7_unwired_router_is_a_hard_block(self):
        m = sg.m_k7(self.ctx())
        self.assertEqual(m["current"], 0)
        self.assertIn("unwired", m["hard_block"])

    def test_b7_counts_check_ids_and_root_causes(self):
        db = self.root / "eval/outcome-signals/signals.sqlite"
        db.parent.mkdir(parents=True)
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE signals (id TEXT, check_id TEXT, root_cause TEXT)")
        conn.executemany("INSERT INTO signals VALUES (?,?,?)", [("1", "c1", None), ("2", None, None), ("3", "c3", "memory")])
        conn.commit()
        conn.close()
        m = sg.m_b7(self.ctx())
        self.assertEqual(m["current"], 1)
        self.assertEqual(m["extra"], {"total": 3, "with_check_id": 2, "root_cause_labeled": 1})
        self.assertIsNone(m["threshold"])

    def test_missing_sources_are_unknown(self):
        ctx = self.ctx()
        for fn in (sg.m_b7, sg.m_h7, sg.m_i6, sg.m_i11, sg.m_b6, sg.m_d11):
            m = fn(ctx)
            self.assertIsNone(m["current"], fn.__name__)
            self.assertTrue(m["unknown_reason"], fn.__name__)

    def test_d11_and_j8_read_queue_and_judgments(self):
        spot = self.root / "eval/spot-check"
        spot.mkdir(parents=True)
        (spot / "audit-queue.jsonl").write_text("\n".join(json.dumps({"check_id": c}) for c in ("a", "b", "c")) + "\n")
        (spot / "judgments.jsonl").write_text(json.dumps({"check_id": "b", "verdict": "good"}) + "\n")
        self.assertEqual(sg.m_d11(self.ctx())["extra"], {"queued": 3, "verified": 1})
        self.assertEqual(sg.m_j8(self.ctx())["current"], 1)

    def test_j14_counts_mechanisms_with_on_off_comparison(self):
        (self.root / "mechanisms").mkdir()
        (self.root / "mechanisms/verification.json").write_text(json.dumps({"a": {"result": "gain"}, "b": {"result": "manual"}, "zz": {"result": "no_gain"}}))
        m = sg.m_j14(self.ctx())
        self.assertEqual((m["current"], m["threshold"]), (1, 3))

    def test_i6_and_i11_from_knowledge_plane_logs(self):
        kp = self.root / "knowledge-plane"
        kp.mkdir()
        rows = [{"kind": "search", "query": "q1", "host": "codex", "zero": True}, {"kind": "search", "query": "q1", "host": "codex", "zero": True},
                {"kind": "search", "query": "q2", "host": "console", "zero": True}, {"kind": "search", "query": "q3", "host": "claude", "low_conf": True}]
        (kp / "audit.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
        (kp / "replay-results.jsonl").write_text("\n".join(json.dumps(r) for r in [
            {"kind": "paired", "case": "c1", "outcome": "kb_helps"}, {"kind": "paired", "case": "c1", "outcome": "both_pass"},
            {"kind": "paired", "case": "c2", "outcome": "inconclusive"}]))
        self.assertEqual(sg.m_i6(self.ctx())["current"], 2)
        self.assertEqual(sg.m_i11(self.ctx())["current"], 1)


class ProjectionTest(unittest.TestCase):
    def test_route_and_overview_summary(self):
        self.assertIn("/api/ep7/gates", ep7.ROUTES)
        with tempfile.TemporaryDirectory() as tmp:
            out = ep7.gates_projection(Path(tmp))
        self.assertTrue(out["available"])
        self.assertEqual(len(out["gates"]), len(sg.GATES))
        summary = ep7.gates_summary(out)
        self.assertEqual(set(summary), {"available", "total", "reached", "blocked", "next_eta", "detail_route"})
        self.assertEqual(summary["total"], len(sg.GATES))
        self.assertFalse(ep7.gates_summary({"available": False, "reason": "x"})["available"])


if __name__ == "__main__":
    unittest.main()
