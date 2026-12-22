import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ep7_projection as ep7  # noqa: E402


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def eval_result(label, at, n=120, rate=0.7, anchors=None, kind="run"):
    groups = {name: {"cases": 10, "pass": 7, "rate": rate, "ci95": [0.4, 0.9]} for name in ("dev", "holdout", "anchor")}
    return {"schema": "ep.memory-eval.result.v1", "kind": kind, "at": at, "label": label,
            "meta": {"commit": "a" * 40, "code_hash": "h"},
            "questions": [{"id": f"q-{i}", "text": "不应出现的题面"} for i in range(n)],
            "summary": {"conclusion": "blocked", "anchors_failed": anchors or [], "trap_alarms": ["t1"],
                        "matrix": {"hit_rate": {"overall": {"cases": 30, "pass": 21, "rate": rate, "ci95": [0.5, 0.8]}, "by_group": groups},
                                   "payload_chars": {"n": 5, "p50": 100, "p95": 200, "max": 300, "mean": 150, "min": 1},
                                   "latency_ms": {"n": 5, "p50": 10, "p95": 20, "max": 30, "mean": 15},
                                   "errors": 0},
                        "baseline": {"system_rate": rate, "baseline_rate": 0.1, "net": 5, "paired": 30, "verdict": "pass",
                                     "system_only": ["a"], "baseline_only": [], "per_question": [{"id": "q"}] * 500},
                        "repeats": {"noise_floor": None}, "vs_previous": {"decision": "inconclusive", "b_fixed": 1, "c_broken": 0}}}


class EvalProjectionTest(unittest.TestCase):
    def test_runs_trend_and_failed_anchors_without_question_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            results = root / "eval/memory-golden/results"
            write(results / "20261217T010000.json", json.dumps(eval_result("a", "2026-12-17T01:00:00", rate=0.6, anchors=["mg-1", "mg-2"])))
            write(results / "20261217T020000.json", json.dumps(eval_result("b", "2026-12-17T02:00:00", rate=0.7, anchors=["mg-2"])))
            write(results / "20261217T030000.json", json.dumps(eval_result("smoke", "2026-12-17T03:00:00", n=8)))
            write(results / "20261217T040000.json", json.dumps(eval_result("noise", "2026-12-17T04:00:00", kind="noise")))
            write(results / "results.jsonl", "{}\n")
            out = ep7.eval_projection(root)
            self.assertTrue(out["available"])
            self.assertEqual([r["label"] for r in out["runs"]], ["a", "b", "smoke"])
            self.assertEqual(out["latest"], "20261217T020000.json")
            self.assertEqual(out["anchors_failed"], ["mg-2"])
            self.assertEqual({r["id"]: r["runs"] for r in out["anchor_failure_runs"]}, {"mg-1": 1, "mg-2": 2})
            self.assertFalse(out["runs"][2]["comparable"])
            self.assertEqual(out["runs"][1]["groups"]["dev"]["rate"], 0.7)
            self.assertNotIn("不应出现的题面", json.dumps(out, ensure_ascii=False))
            self.assertEqual(out["runs"][1]["baseline"]["system_only"], 1)

    def test_missing_directory_is_unavailable_not_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = ep7.eval_projection(Path(tmp))
            self.assertFalse(out["available"])
            self.assertIn("reason", out)


class TraceAndOutcomeTest(unittest.TestCase):
    def test_trace_counts_and_ids_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = [
                {"kind": "injection", "at": "2026-12-17T01:00:00Z", "check_id": "abcdef1234567890", "injected_ids": ["m1", "m2"],
                 "prompt_origin": "user_direct", "retrieval_state": {"host_id": "h1", "model_id": "m", "memory_action": "focused_recall", "candidates": {"total": 10}}},
                {"kind": "injection", "at": "2026-12-17T02:00:00Z", "check_id": "ffff", "injected_ids": [], "retrieval_state": {"host_id": "h1"}},
                {"kind": "tool_call", "at": "2026-12-17T03:00:00Z"},
            ]
            write(root / "audit/turn-traces/2026-12-17.jsonl", "\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
            out = ep7.trace_projection(root)
            self.assertEqual(out["totals"], {"injection": 2, "tool_call": 1})
            self.assertEqual(out["by_host"], {"h1": 2})
            self.assertEqual(out["injected_zero"], 1)
            self.assertEqual(out["recent"][0]["check"], "ffff")
            self.assertEqual(out["recent"][1]["check"], "abcdef12")

    def test_trace_excludes_test_probes_from_totals_and_average(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = [
                {"kind": "injection", "at": "2026-12-17T01:00:00Z", "check_id": "real", "injected_ids": ["m1", "m2", "m3", "m4"],
                 "prompt_origin": "user_direct", "retrieval_state": {"host_id": "h1", "candidates": {"total": 10}}},
                {"kind": "injection", "at": "2026-12-17T02:00:00Z", "check_id": "probe", "injected_ids": [],
                 "prompt_origin": "test_probe", "retrieval_state": {"host_id": "h1"}},
            ]
            write(root / "audit/turn-traces/2026-12-17.jsonl", "\n".join(json.dumps(r) for r in rows))
            out = ep7.trace_projection(root)
        self.assertEqual((out["totals"], out["probe_injections"]), ({"injection": 1}, 1))
        self.assertEqual((out["injected_avg"], out["injected_zero"]), (4.0, 0))
        self.assertEqual([row["check"] for row in out["recent"]], ["real"])

    def test_trace_without_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(ep7.trace_projection(Path(tmp))["available"])

    def test_outcome_window_distribution(self):
        import datetime as dt
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "eval/outcome-signals/signals.sqlite"
            db.parent.mkdir(parents=True)
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE signals (id TEXT PRIMARY KEY, type TEXT, category TEXT, host TEXT, check_id TEXT, at TEXT, root_cause TEXT)")
            now = dt.datetime.now(dt.timezone.utc)
            conn.executemany("INSERT INTO signals VALUES (?,?,?,?,?,?,?)", [
                ("1", "correction", "dialog", "codex", "c1", now.isoformat(), None),
                ("2", "correction", "dialog", "codex", None, (now - dt.timedelta(days=3)).isoformat(), "not_followed"),
                ("3", "test_failed", "coding", "claude", None, (now - dt.timedelta(days=90)).isoformat(), None),
            ])
            conn.commit()
            conn.close()
            out = ep7.outcome_projection(root)
            self.assertEqual(out["total_all_time"], 3)
            self.assertEqual(out["window_total"], 2)
            self.assertEqual(out["by_type"], [{"type": "correction", "category": "dialog", "n": 2}])
            self.assertEqual(out["with_check_id"], 1)
            self.assertEqual(out["root_causes"], {"未标注": 1, "not_followed": 1})

    def test_outcome_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(ep7.outcome_projection(Path(tmp))["available"])


class FakeCursor:
    def __init__(self, answers):
        self.answers, self.last = answers, None

    def execute(self, sql, params=None):
        self.last = sql

    def fetchone(self):
        return ("evolving_profile",) if "current_database" in self.last else self.answers["flags"][0]

    def fetchall(self):
        for key, sql in ep7.SUPERSESSION_SQL.items():
            if sql == self.last:
                return self.answers[key]
        raise AssertionError(self.last)


class FakeConn:
    def __init__(self, answers):
        self.answers = answers

    def set_session(self, **kw):
        pass

    def cursor(self):
        return FakeCursor(self.answers)

    def close(self):
        pass


class SupersessionTest(unittest.TestCase):
    def test_counts_and_ids_only(self):
        answers = {"scopes": [("(现行)", 90), ("duplicate", 7), ("value", 3)], "flags": [(2, 4, 90)],
                   "roles": [("user", 5)], "obs_authority": [(True, 2), (False, 1)],
                   "recent": [("abcd1234", "value", "2026-12-17T00:00:00", "batch-1")],
                   "recent_conflicts": [("deadbeef", "cafebabe", "原因" * 40)], "review_reasons": [("x", 4)]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "profiles/evolving-profile-api.env", "EVOLVING_PROFILE_API_DATABASE_URL=postgresql://u:p@h/db\n")
            write(root / "guidance-v1/guidance-v1.json", json.dumps({"bank_id": "b"}))
            out = ep7.supersession_projection(root, connect=lambda dsn, connect_timeout: FakeConn(answers))
        self.assertTrue(out["available"])
        self.assertEqual((out["total"], out["active"], out["superseded"]), (100, 90, 10))
        self.assertEqual([r["label"] for r in out["by_scope"]], ["(现行)", "重复", "数值取代"])
        self.assertEqual((out["conflicts"], out["needs_review"]), (2, 4))
        self.assertEqual(out["observation_authority"], {"独立用户来源": 2, "仅助手/转述来源": 1})
        self.assertLessEqual(len(out["recent_conflicts"][0]["reason"]), 48)

    def test_no_dsn_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.pop("EVOLVING_PROFILE_API_DATABASE_URL", None)
            try:
                self.assertFalse(ep7.supersession_projection(Path(tmp))["available"])
            finally:
                if old:
                    os.environ["EVOLVING_PROFILE_API_DATABASE_URL"] = old

    def test_connection_error_is_unavailable(self):
        def boom(*a, **k):
            raise OSError("down")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "profiles/evolving-profile-api.env", "EVOLVING_PROFILE_API_DATABASE_URL=postgresql://u:p@h/db\n")
            write(root / "guidance-v1/guidance-v1.json", json.dumps({"bank_id": "b"}))
            out = ep7.supersession_projection(root, connect=boom)
        self.assertFalse(out["available"])
        self.assertNotIn("postgresql://", json.dumps(out))


class PreferenceTest(unittest.TestCase):
    def units(self):
        base = {"text": "不要用图片展示文字内容", "applies_when": ["做文档"], "exceptions": ["无"], "primary_category": "delivery"}
        return [dict(base, id="u1", governance={"kind": "hard_predicate", "scope": {"domains": ["docs"], "media": [], "project_ids": []},
                                                "tier": "stable", "dimension": "delivery",
                                                "hard_predicate": {"type": "prohibition", "basis": "explicit_short_prohibition"},
                                                "evidence_strength": {"level": "strong"}}),
                dict(base, id="u2", text="喜欢先给结论", governance={"kind": "user_preference", "scope": {"domains": [], "media": ["ppt"], "project_ids": ["p1"]},
                                                                   "tier": "situational", "dimension": "communication"})]

    def test_coverage_hard_predicates_and_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "guidance-v1/preference-review-queue.json", json.dumps({"updated_at": "t", "items": {
                "a": {"status": "not_passed", "retryable": True}, "b": {"status": "unreviewed", "retryable": True}, "c": {"status": "not_passed", "retryable": False}}}))
            write(root / "guidance-v1/codex-consolidation.json", json.dumps({"at": "t", "state_counts": {"needs_semantic_review": 7}}))
            out = ep7.preference_projection(root, units=self.units())
        self.assertEqual(out["units"], 2)
        self.assertEqual(out["tiers"], {"stable": 1, "situational": 1})
        self.assertEqual(out["coverage"]["domains"]["count"], 1)
        self.assertEqual(out["coverage"]["media"]["count"], 1)
        self.assertEqual(out["hard_predicate_count"], 1)
        self.assertEqual(out["hard_predicates"][0]["id"], "u1")
        self.assertEqual(out["review"]["queue_status"], {"not_passed": 2, "unreviewed": 1})
        self.assertEqual(out["review"]["retryable"], 2)
        self.assertEqual(out["review"]["unreviewed_candidates"], 7)

    def test_text_switch_off_removes_statements(self):
        os.environ["EP_STATUS_PROJECTION_TEXT"] = "off"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                out = ep7.preference_projection(Path(tmp), units=self.units())
            self.assertIsNone(out["hard_predicates"][0]["statement"])
            self.assertNotIn("图片", json.dumps(out, ensure_ascii=False))
        finally:
            del os.environ["EP_STATUS_PROJECTION_TEXT"]

    def test_text_is_truncated_when_on(self):
        units = self.units()
        units[0]["text"] = "禁" * 200
        units[0].pop("governance")
        with tempfile.TemporaryDirectory() as tmp:
            out = ep7.preference_projection(Path(tmp), units=units)
        for row in out["hard_predicates"]:
            self.assertLessEqual(len(row["statement"] or ""), ep7.TEXT_LIMIT)


class KbTest(unittest.TestCase):
    class Gov:
        def drift_check(self, kp):
            return {"docs": 3, "retired": 1, "items": [{"path": "kb:机密标题.md", "line_no": 3, "token": "P1", "kind": "doc", "superseded_by": None,
                                                         "text": "原文不应外带", "line": "原文不应外带"}]}

        def dependency_review(self, kp, implicit=False):
            return {"docs": 3, "edges": 1, "pending": [{"path": "kb:a.md", "reason": "upstream"}]}

        def zero_triage(self, kp, days):
            return {"counts": {"missing_alias": 1}, "missing_alias": [{"query": "一个很长的个人问题" * 10, "at": "t", "host": "h", "type": "hard", "how": "read",
                                                                       "suggest_alias": {"path": "kb:x.md"}}], "missing_content": [], "soft_zero": []}

        def merge_ledger(self, kp, limit):
            return {"counts": {"merge": 1}, "undone": 0, "pending_routes": 0, "items": [{"id": "l1", "route": "merge", "undone": False, "text": "不外带"}]}

        def review_cadence(self, kp):
            return {"mode": "shadow", "levels": {"high": 1}, "unlabeled": 0, "overdue": 0, "top": []}

        def method_quality(self, kp, days):
            return {"window_days": 90, "rule_density": {"value": 0.9, "n": 5}}

    class Kp:
        def rule_ledger(self, days):
            return {"window_days": 180, "counts": {"model_workaround": 1}, "workarounds": ["g-1"], "retire_candidates": [], "budget": {"limit": 40},
                    "items": [{"rule": "g-1", "doc": "d", "kind": "model_workaround", "harmful": 2, "helpful": 0, "text": "规则原文"}]}

    def test_projection_keeps_ids_and_counts(self):
        out = ep7.kb_projection(modules=(self.Kp(), self.Gov()))
        self.assertTrue(out["available"])
        self.assertEqual(out["drift"]["count"], 1)
        self.assertNotIn("原文不应外带", json.dumps(out, ensure_ascii=False))
        self.assertNotIn("规则原文", json.dumps(out, ensure_ascii=False))
        self.assertLessEqual(len(out["zero_triage"]["missing_alias"][0]["query"]), 40)
        self.assertIn("merge_undo", out["merge_ledger"]["undo_note"])
        self.assertEqual(out["rule_ledger"]["top_harmful"][0]["rule"], "g-1")

    def test_text_off_hides_titles_and_queries(self):
        os.environ["EP_STATUS_PROJECTION_TEXT"] = "off"
        try:
            out = ep7.kb_projection(modules=(self.Kp(), self.Gov()))
            dump = json.dumps(out, ensure_ascii=False)
            self.assertNotIn("机密标题", dump)
            self.assertNotIn("个人问题", dump)
            self.assertTrue(out["drift"]["items"][0]["path"].startswith("kb:"))
        finally:
            del os.environ["EP_STATUS_PROJECTION_TEXT"]

    def test_partial_failure_is_reported(self):
        class Broken(self.Gov):
            def drift_check(self, kp):
                raise RuntimeError("x")
        out = ep7.kb_projection(modules=(self.Kp(), Broken()))
        self.assertTrue(out["available"])
        self.assertEqual(out["errors"], ["drift:RuntimeError"])


class EvolutionBudgetEpisodeTest(unittest.TestCase):
    def test_real_registry_projection(self):
        out = ep7.evolution_projection(Path(tempfile.mkdtemp()))
        if not out["available"]:
            self.skipTest(out["reason"])
        self.assertEqual(out["counts"]["total"], len(out["mechanisms"]))
        self.assertTrue(all(m["class"] in ("补偿类", "不变类") for m in out["mechanisms"]))
        self.assertTrue(all(m["compensates"] for m in out["mechanisms"] if m["kind"] == "model_workaround"))

    def test_budget_by_caller_and_scope(self):
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=60)).isoformat()
        rows = [{"at": now, "caller": "guidance.worker", "model": "m", "status": "ok", "total_tokens": 100},
                {"at": now, "scope": "legacy_scope", "model": "m", "status": "error", "total_tokens": 50},
                {"at": old, "scope": "old", "total_tokens": 999}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "state/offledger-llm-usage.jsonl", "\n".join(json.dumps(r) for r in rows))
            out = ep7.budget_projection(root)
        self.assertEqual(out["tokens"], 150)
        self.assertEqual(out["failed"], 1)
        self.assertEqual({c["caller"] for c in out["by_caller"]}, {"guidance.worker", "legacy_scope"})

    def test_episode_fallback_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "summaries/session/a.md", "x" * 10)
            write(root / "summaries/day/b.md", "y" * 20)
            out = ep7.episode_projection(root)
        self.assertTrue(out["available"])
        self.assertEqual(out["levels"]["session"]["docs"], 1)

    def test_utility_never_raises_on_real_state_shape(self):
        out = ep7.utility_projection()
        self.assertIn("available", out)
        if out["available"]:
            self.assertFalse(out["passive"]["causal"])


class CapAndRouteTest(unittest.TestCase):
    def test_cap_halves_longest_list_and_flags(self):
        payload = {"a": [{"v": "x" * 200} for _ in range(400)], "b": [1, 2, 3]}
        out = ep7.cap(payload, 8000)
        self.assertLessEqual(ep7._size(out), 8000)
        self.assertTrue(out["truncated"])
        self.assertEqual(out["b"], [1, 2, 3])

    def test_every_route_returns_bounded_json_with_availability(self):
        ep7.clear_cache()
        for path in ep7.ROUTES:
            value = ep7.route(path)
            self.assertIn("available", value, path)
            # 开关表要给全（一行一个开关），单独放宽；其余接口仍守统一上限
            limit = {"/api/ep7/switches": ep7.MAX_BYTES * 6, "/api/ep7/evolution": ep7.EVOLUTION_MAX_BYTES,
                     "/api/ep7/checkup": ep7.MAX_BYTES * 4}.get(path, ep7.MAX_BYTES)
            self.assertLessEqual(ep7._size(value), limit, path)
            if not value["available"]:
                self.assertTrue(value.get("reason"), path)
        self.assertIsNone(ep7.route("/api/ep7/nope"))

    def test_builder_exception_becomes_unavailable(self):
        ep7.clear_cache()
        value = ep7.cached("boom", lambda: (_ for _ in ()).throw(ValueError("bad")))
        self.assertFalse(value["available"])
        ep7.clear_cache()

    def test_status_server_registers_routes(self):
        source = (Path(__file__).with_name("evolving_profile_status_server.py")).read_text(encoding="utf-8")
        self.assertIn("ep7_projection.ROUTES", source)



REGISTRY = {"mechanisms": [
    {"id": "m_env", "name": "环境开关", "category": "写入", "kind": "model_workaround", "does": "做某事", "compensates": "弱模型会乱写",
     "switch": {"type": "env", "key": "EP_TEST_FLAG_MODE", "off": "关（默认关）", "aliases": ["EP_TEST_FLAG_ALIAS"], "related": ["EP_TEST_RELATED", "some.config.key"]}},
    {"id": "m_secret", "name": "名字像密钥", "category": "写入", "kind": "data_contract", "switch": {"type": "env", "key": "EP_TEST_API_KEY", "off": "删掉"}},
    {"id": "m_cfg", "name": "配置开关", "category": "读路径", "kind": "safety_invariant",
     "switch": {"type": "config", "file": "config/sample.json", "key": "deliver.mode", "off": "annotate", "aliases": ["EP_TEST_CFG_ENV"], "related": ["other.config.key", "EP_TEST_CFG_RELATED"]}},
    {"id": "m_obj", "name": "取值是对象", "category": "读路径", "kind": "resource_limit", "switch": {"type": "config", "file": "config/sample.json", "key": "deliver"}},
    {"id": "m_code", "name": "代码常量", "category": "读路径", "kind": "resource_limit", "switch": {"type": "code", "file": "x.py", "marker": "MAX_X", "off": "改常量"}},
    {"id": "m_none", "name": "未接线", "category": "读路径", "kind": "product_feature", "switch": {"type": "none", "planned": "以后加"}},
]}


class SwitchesProjectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.saved = {k: os.environ.get(k) for k in ("EP_STATUS_LAUNCHAGENTS_DIR", "EP_TEST_FLAG_MODE", "EP_TEST_API_KEY", "EVOLVING_PROFILE_RUNTIME_ROOT")}
        os.environ["EP_STATUS_LAUNCHAGENTS_DIR"] = str(self.root / "agents")
        os.environ["EVOLVING_PROFILE_RUNTIME_ROOT"] = str(self.root / "runtime")
        for key in ("EP_TEST_FLAG_MODE", "EP_TEST_API_KEY"):
            os.environ.pop(key, None)
        self.addCleanup(self.restore)

    def restore(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def rows(self):
        out = ep7.switches_projection(self.root, registry=REGISTRY)
        self.assertTrue(out["available"])
        return out, {row["mechanism"]: row for row in out["rows"]}

    def test_env_value_comes_from_env_file_and_default_from_registry_text(self):
        write(self.root / "profiles/evolving-profile-api.env", "# 注释\nEP_TEST_FLAG_MODE=on\nOTHER_PASSWORD=不能出现\n")
        out, rows = self.rows()
        self.assertEqual(rows["m_env"]["current"], "on")
        self.assertTrue(rows["m_env"]["is_set"])
        self.assertEqual(rows["m_env"]["source"], "API 环境文件")
        self.assertEqual(rows["m_env"]["default"], "关")
        self.assertEqual(rows["m_env"]["aliases"], ["EP_TEST_FLAG_ALIAS"])
        self.assertNotIn("不能出现", json.dumps(out, ensure_ascii=False))

    def test_related_keys_never_decide_the_switch_value(self):
        """复审 A2：相关参数（related）不是同义名，它设了不能让本开关显示为开；它自己单独带生效值。"""
        write(self.root / "profiles/evolving-profile-api.env", "EP_TEST_RELATED=true\nEP_TEST_CFG_RELATED=7\n")
        _, rows = self.rows()
        env_row = rows["m_env"]
        self.assertFalse(env_row["is_set"])
        self.assertIsNone(env_row["current"])
        self.assertNotEqual(env_row["effective"]["layer"], "api_env_file")
        self.assertNotIn("name_in_use", env_row)
        rel = {r["name"]: r for r in env_row["related"]}
        self.assertEqual(rel["EP_TEST_RELATED"]["current"], "true")
        self.assertTrue(rel["EP_TEST_RELATED"]["is_set"])
        self.assertEqual(rel["EP_TEST_RELATED"]["effective"]["value"], "true")
        self.assertIsNone(rel["some.config.key"]["current"])  # 非环境变量名只列名，不当环境变量读
        self.assertEqual(rows["m_cfg"]["env_override"], ["EP_TEST_CFG_ENV"])
        self.assertFalse(rows["m_cfg"]["is_set"] and rows["m_cfg"]["source"].startswith("环境变量"))
        self.assertEqual({r["name"] for r in rows["m_cfg"]["related"]}, {"other.config.key", "EP_TEST_CFG_RELATED"})
        self.assertEqual(rows["m_secret"]["related"], [])

    def test_unset_switch_reports_unset_not_error(self):
        _, rows = self.rows()
        self.assertFalse(rows["m_env"]["is_set"])
        self.assertIsNone(rows["m_env"]["current"])

    def test_secret_named_switch_value_is_hidden_everywhere(self):
        write(self.root / "profiles/evolving-profile-api.env", "EP_TEST_API_KEY=sk-真实密钥-123456\n")
        os.environ["EP_TEST_API_KEY"] = "sk-真实密钥-123456"
        out, rows = self.rows()
        self.assertEqual(rows["m_secret"]["current"], "（已隐藏）")
        self.assertNotIn("sk-真实密钥", json.dumps(out, ensure_ascii=False))

    def test_launchagent_environment_is_read_and_url_values_hidden(self):
        plist = {"EnvironmentVariables": {"EP_TEST_FLAG_MODE": "http://user:pw@host/x", "EP_TEST_CFG_ENV": "forced"}}
        agents = self.root / "agents"
        agents.mkdir()
        import plistlib
        (agents / "com.evolving-profile.demo.plist").write_bytes(plistlib.dumps(plist))
        _, rows = self.rows()
        self.assertEqual(rows["m_env"]["current"], "（已隐藏）")
        self.assertEqual(rows["m_env"]["source"], "LaunchAgent demo")

    def test_config_value_dotted_path_and_object_values_summarised(self):
        write(self.root / "runtime/config/sample.json", json.dumps({"deliver": {"mode": "legacy", "token": "x"}}))
        _, rows = self.rows()
        self.assertEqual(rows["m_cfg"]["current"], "legacy")
        self.assertEqual(rows["m_cfg"]["source"], "部署的配置文件")
        self.assertEqual(rows["m_obj"]["current"], "对象（2 项）")

    def test_env_override_beats_config_file(self):
        write(self.root / "runtime/config/sample.json", json.dumps({"deliver": {"mode": "legacy"}}))
        write(self.root / "profiles/evolving-profile-api.env", "EP_TEST_CFG_ENV=annotate\n")
        _, rows = self.rows()
        self.assertEqual(rows["m_cfg"]["current"], "annotate")
        self.assertIn("环境变量覆盖", rows["m_cfg"]["source"])

    def test_code_and_none_types_carry_no_value(self):
        out, rows = self.rows()
        self.assertEqual(rows["m_code"]["name"], "MAX_X")
        self.assertIsNone(rows["m_code"]["current"])
        self.assertEqual(rows["m_none"]["source"], "尚未接线")
        self.assertEqual(out["counts"]["total"], 6)

    def test_wiring_object_is_returned_per_switch(self):
        reg = json.loads(json.dumps(REGISTRY))
        reg["mechanisms"][0]["wiring"] = {"status": "unwired", "effect_of_flipping": "无", "note": "没有读取方"}
        out = ep7.switches_projection(self.root, registry=reg)
        rows = {r["mechanism"]: r for r in out["rows"]}
        self.assertEqual(rows["m_env"]["wiring"], {"status": "unwired", "effect_of_flipping": "无", "note": "没有读取方"})
        self.assertEqual(rows["m_env"]["wiring_status"], "unwired")
        self.assertIsNone(rows["m_cfg"]["wiring"])
        self.assertEqual(rows["m_cfg"]["wiring_status"], "unrecorded")

    def test_effective_value_follows_layer_priority(self):
        import plistlib
        write(self.root / "profiles/evolving-profile-api.env", "EP_TEST_FLAG_MODE=envfile\n")
        agents = self.root / "agents"
        agents.mkdir()
        (agents / "com.evolving-profile.demo.plist").write_bytes(plistlib.dumps({"EnvironmentVariables": {"EP_TEST_FLAG_MODE": "plist"}}))
        out, rows = self.rows()
        eff = rows["m_env"]["effective"]
        self.assertEqual((eff["value"], eff["layer"]), ("envfile", "api_env_file"))
        self.assertEqual(eff["shadowed"], ["launchagent"])
        # 启动脚本目录不存在：脚本层 unknown，结论标为不确定
        self.assertFalse(eff["certain"])
        self.assertIn("启动脚本", eff["unknown_layers"])
        self.assertEqual(out["layer_status"]["launch_script"], "unknown")

    def test_launch_script_export_beats_env_file_and_unresolved_is_marked(self):
        write(self.root / "profiles/evolving-profile-api.env", "EP_TEST_FLAG_MODE=envfile\n")
        write(self.root / "bin/start.zsh", "export EP_TEST_FLAG_MODE=fromscript\nexport EP_TEST_CFG_ENV=$OTHER\n")
        out, rows = self.rows()
        self.assertEqual(rows["m_env"]["effective"]["layer"], "launch_script")
        self.assertEqual(rows["m_env"]["effective"]["value"], "fromscript")
        self.assertEqual(rows["m_env"]["current"], "fromscript")
        self.assertIn("读不出", rows["m_cfg"]["effective"]["value"])
        self.assertEqual(out["layer_status"]["launch_script"], "read")

    def test_script_default_form_is_its_own_lower_layer_and_conditional_is_flagged(self):
        write(self.root / "bin/start.zsh", 'if [[ "$HOST" == "x" ]]; then\n  export EP_TEST_FLAG_MODE="${EP_TEST_FLAG_MODE:-on}"\nfi\n')
        _, rows = self.rows()
        eff = rows["m_env"]["effective"]
        self.assertEqual((eff["value"], eff["layer"]), ("on", "launch_script_default"))
        self.assertTrue(eff["conditional"])
        self.assertFalse(eff["certain"])
        write(self.root / "profiles/evolving-profile-api.env", "EP_TEST_FLAG_MODE=off\n")  # 环境文件比 :- 默认值优先
        _, rows = self.rows()
        self.assertEqual((rows["m_env"]["effective"]["value"], rows["m_env"]["effective"]["layer"]), ("off", "api_env_file"))

    def test_switch_file_layer_sits_below_launchagent_and_above_script_default(self):
        import plistlib
        write(self.root / "config/switches.env", "# 开关\nEP_TEST_FLAG_MODE=fromfile\nEP_TEST_API_KEY=sk-不收\nOTHER=1\n")
        out, rows = self.rows()
        eff = rows["m_env"]["effective"]
        self.assertEqual((eff["value"], eff["layer"], eff["layer_label"]), ("fromfile", "ep_switch_file", "EP 开关文件"))
        self.assertEqual(rows["m_env"]["source"], "EP 开关文件")
        self.assertEqual(out["layer_status"]["ep_switch_file"], "read")
        self.assertEqual(out["switch_file"]["keys"], 1)
        self.assertEqual(out["switch_file"]["skipped"], 2)
        self.assertIn("ep_switch_file", out["layer_priority"])
        self.assertNotIn("sk-不收", json.dumps(out, ensure_ascii=False))
        self.assertFalse(rows["m_secret"]["is_set"])  # 密钥类键文件层根本不收
        # 启动脚本 `:-` 默认值在开关文件之下
        write(self.root / "bin/start.zsh", 'export EP_TEST_FLAG_MODE="${EP_TEST_FLAG_MODE:-scriptdefault}"\n')
        _, rows = self.rows()
        self.assertEqual(rows["m_env"]["effective"]["layer"], "ep_switch_file")
        self.assertIn("launch_script_default", rows["m_env"]["effective"]["shadowed"])
        # LaunchAgent 显式值在开关文件之上
        agents = self.root / "agents"
        agents.mkdir()
        (agents / "com.evolving-profile.demo.plist").write_bytes(plistlib.dumps({"EnvironmentVariables": {"EP_TEST_FLAG_MODE": "plist"}}))
        _, rows = self.rows()
        eff = rows["m_env"]["effective"]
        self.assertEqual((eff["value"], eff["layer"]), ("plist", "launchagent"))
        self.assertIn("ep_switch_file", eff["shadowed"])

    def test_missing_switch_file_is_an_unset_layer_not_an_error(self):
        out, rows = self.rows()
        self.assertEqual(out["layer_status"]["ep_switch_file"], "read")
        self.assertEqual(out["switch_file"]["status"], "missing")
        states = {e["layer"]: e["state"] for e in rows["m_env"]["effective"]["layers"]}
        self.assertEqual(states["ep_switch_file"], "not_set")

    def test_config_effective_falls_back_to_deployed_file(self):
        write(self.root / "runtime/config/sample.json", json.dumps({"deliver": {"mode": "legacy"}}))
        _, rows = self.rows()
        eff = rows["m_cfg"]["effective"]
        self.assertEqual((eff["value"], eff["layer"]), ("legacy", "config_file"))

    def test_route_is_registered(self):
        self.assertIn("/api/ep7/switches", ep7.ROUTES)

    def test_data_gates_count_samples_against_thresholds(self):
        saved = os.environ.get("EVOLVING_PROFILE_STATE_ROOT")
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(self.root)
        try:
            write(self.root / "eval/utility/router-shadow.jsonl", "{}\n{}\n\n{}\n")
            gates = {g["id"]: g for g in ep7.data_gates_projection(self.root)}
        finally:
            if saved is None:
                os.environ.pop("EVOLVING_PROFILE_STATE_ROOT", None)
            else:
                os.environ["EVOLVING_PROFILE_STATE_ROOT"] = saved
        self.assertEqual(gates["router_shadow"]["current"], 3)
        self.assertFalse(gates["router_shadow"]["reached"])
        self.assertIsNone(gates["arbiter_labels"]["current"])
        self.assertIsNone(gates["arbiter_labels"]["progress"])


class UtilityProjectionTest(unittest.TestCase):
    def fake_modules(self, pairs):
        class Cfg:
            @staticmethod
            def load_config():
                return {"data": {"window_days": 30}, "report": {"min_samples_per_host": 30, "passive_min_turns_per_arm": 30}, "paths": {"credits_db": "x"}}

            @staticmethod
            def resolve_path(cfg, key):
                return Path("/nonexistent/credits.sqlite")

        class Data:
            load_turns = staticmethod(lambda since=None: {})
            load_signals = staticmethod(lambda: [])
            covered_sessions = staticmethod(lambda: set())
            signals_by_check = staticmethod(lambda signals: {})

        class Report:
            @staticmethod
            def active_report(store, cfg):
                return {"replayed_pairs": pairs, "hosts": {"claude": {"pairs": pairs, "sample_insufficient": True, "min_required": 30}},
                        "memory_tier_counts_zh": {}, "memory_events": 0, "memories_with_credit": 0, "top_harmful": []}

            @staticmethod
            def passive_report(turns, signals, covered, cfg):
                return {"by_family": {}, "overall": None, "dropped_turns": {}, "caveat": "只是相关"}

        class Store:
            def __init__(self, path):
                self.conn = sqlite3.connect(":memory:")

        return Cfg, Data, Report, Store

    def test_small_sample_is_reported_honestly(self):
        out = ep7.utility_projection(modules=self.fake_modules(4))
        self.assertTrue(out["available"])
        self.assertFalse(out["credits_db_present"])
        self.assertEqual(out["active"]["replayed_pairs"], 4)
        self.assertTrue(out["active"]["hosts"][0]["sample_insufficient"])
        self.assertFalse(out["passive"]["causal"])

    def test_missing_module_is_unavailable_not_error(self):
        def boom():
            raise ImportError("none")
        original = ep7._utility_modules
        ep7._utility_modules = boom
        try:
            out = ep7.utility_projection()
        finally:
            ep7._utility_modules = original
        self.assertFalse(out["available"])

    def _with_root(self, root, fn):
        saved = os.environ.get("EVOLVING_PROFILE_STATE_ROOT")
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(root)
        try:
            return fn()
        finally:
            if saved is None:
                os.environ.pop("EVOLVING_PROFILE_STATE_ROOT", None)
            else:
                os.environ["EVOLVING_PROFILE_STATE_ROOT"] = saved

    def test_nightly_fields_without_state_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self._with_root(tmp, lambda: ep7._utility_nightly({}, 0))
        self.assertTrue(out["available"])
        self.assertFalse(out["state_present"])
        self.assertIsNone(out["last_night"])
        self.assertEqual(out["window"], {"timezone": "Asia/Shanghai", "start": "00:10", "end": "05:00"})
        prog = out["progress"]
        self.assertEqual((prog["pairs_total"], prog["target_pairs"], prog["pairs_remaining"]), (0, 200, 200))
        self.assertIsNone(prog["eta_date"])
        self.assertEqual(prog["pace_pairs_per_night"], 0)

    def test_nightly_last_night_and_eta(self):
        import datetime as dt
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
            runs = []
            for back in range(7):
                night = (today - dt.timedelta(days=back)).isoformat()
                runs.append({"night": night, "status": "ok", "pairs_ingested": 10, "tokens": {"run": 1, "judge": 1, "probe": 1, "total": 3}})
            runs.append({"night": (today - dt.timedelta(days=30)).isoformat(), "status": "ok", "pairs_ingested": 999})
            last = {"night": today.isoformat(), "status": "skipped", "skip_reason": "budget_paused", "pairs_ingested": 0,
                    "tokens": {"probe": 0, "run": 0, "judge": 0, "total": 0}, "api_key": "不应出现"}
            write(root / "eval/utility/nightly/runs.jsonl", "\n".join(json.dumps(r) for r in runs) + "\nnot json\n")
            write(root / "eval/utility/nightly/state.json", json.dumps({"last_night": today.isoformat(), "last_run": last}))
            out = self._with_root(root, lambda: ep7._utility_nightly({}, 60))
        self.assertEqual(out["last_night"]["status"], "skipped")
        self.assertEqual(out["last_night"]["skip_reason"], "budget_paused")
        self.assertNotIn("api_key", out["last_night"])
        prog = out["progress"]
        self.assertEqual((prog["pairs_total"], prog["pairs_remaining"]), (60, 140))
        self.assertEqual(prog["pairs_in_window"], 70)
        self.assertEqual(prog["pace_pairs_per_night"], 10.0)
        self.assertEqual(prog["eta_nights"], 14)
        self.assertEqual(prog["eta_date"], (today + dt.timedelta(days=14)).isoformat())

    def test_utility_projection_carries_nightly(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self._with_root(tmp, lambda: ep7.utility_projection(modules=self.fake_modules(4)))
        self.assertIn("nightly", out)
        self.assertEqual(out["nightly"]["progress"]["pairs_total"], 4)


class UsageAlertTest(unittest.TestCase):
    NOW = 1_797_600_000.0          # 2026-12-18T12:00:00Z

    def _row(self, minutes_ago, status="ok", tokens=100, caller="events.summarize"):
        at = ep7._utc(self.NOW - minutes_ago * 60)
        return json.dumps({"at": at, "caller": caller, "status": status, "total_tokens": tokens})

    def _root(self, tmp, rows, logs=None):
        root = Path(tmp)
        write(root / "state/offledger-llm-usage.jsonl", "\n".join(rows) + "\n")
        for name, (text, age_minutes) in (logs or {}).items():
            path = root / "logs" / name
            write(path, text)
            os.utime(path, (self.NOW - age_minutes * 60, self.NOW - age_minutes * 60))
        return root

    def test_quiet_day_has_no_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._root(tmp, [self._row(i) for i in range(30)] + [self._row(5, "error", 0)])
            out = ep7.usage_alert(root, self.NOW)
        self.assertEqual((out["level"], out["active"], out["reasons"]), ("none", False, []))
        self.assertEqual(out["today"]["error_calls"], 1)

    def test_error_tokens_over_a_fifth_warns_with_callers_and_earliest_time(self):
        rows = [self._row(100, tokens=1000, caller="ok.caller"), self._row(50, "error", 400, "bad.caller"), self._row(20, "error", 300, "bad.caller"),
                self._row(90, "error", 999, "old.caller")]
        with tempfile.TemporaryDirectory() as tmp:
            out = ep7.usage_alert(self._root(tmp, rows), self.NOW)
        self.assertEqual(out["level"], "warn")
        self.assertIn("出错词元", out["reasons"][0])
        self.assertEqual(out["affected_callers"], [{"caller": "bad.caller", "errors": 2}])        # 一小时外的不算受影响调用方
        self.assertEqual(out["earliest_at"], ep7._utc(self.NOW - 50 * 60))
        self.assertGreater(out["today"]["error_token_share"], 0.2)

    def test_error_call_share_applies_even_when_errors_record_zero_tokens(self):
        rows = [self._row(i + 70) for i in range(20)] + [self._row(i + 1, "error", 0, "x") for i in range(10)]
        with tempfile.TemporaryDirectory() as tmp:
            out = ep7.usage_alert(self._root(tmp, rows), self.NOW)
        self.assertEqual(out["level"], "warn")
        self.assertIn("出错调用", out["reasons"][0])
        few = [self._row(1, "error", 0), self._row(2)]
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(ep7.usage_alert(self._root(tmp, few), self.NOW)["level"], "none")    # 样本太少不告警

    def test_quota_and_arrears_errors_in_recent_logs_are_critical(self):
        logs = {"api-shadow.log": (f"{ep7._utc(self.NOW - 600)[:19]}Z request failed: insufficient_user_quota\nnoise\n", 5),
                "worker.log": ("Arrearage: account overdue\n", 10),
                "old.log": ("insufficient_user_quota\n", 600)}                 # 超过一小时没写过的日志不扫
        with tempfile.TemporaryDirectory() as tmp:
            out = ep7.usage_alert(self._root(tmp, [self._row(3)], logs), self.NOW)
        self.assertEqual(out["level"], "critical")
        self.assertEqual({h["log"] for h in out["log_hits"]}, {"api-shadow", "worker"})
        self.assertEqual(out["earliest_at"], ep7._utc(self.NOW - 600))
        self.assertIn("欠费类", out["reasons"][0])

    def test_old_lines_in_a_recently_written_log_do_not_count(self):
        old = ep7._utc(self.NOW - 7200)[:19]
        logs = {"api-shadow.log": (f"{old}Z insufficient_user_quota\n", 2)}
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(ep7.usage_alert(self._root(tmp, [self._row(3)], logs), self.NOW)["level"], "none")

    def test_traceback_lines_inherit_the_timestamp_of_the_log_line_above(self):
        def local(minutes_ago):          # 无时区日志时间按本机时区理解
            import datetime as _dt
            return _dt.datetime.fromtimestamp(self.NOW - minutes_ago * 60).strftime("%Y-%m-%d %H:%M:%S,123")
        stale = f"{local(300)} - ERROR - worker - failed\nTraceback...\nerror code: insufficient_user_quota\n"
        fresh = f"{local(300)} - ERROR - x\nerror code: insufficient_user_quota\n{local(4)} - ERROR - y\nTraceback\nerror code: insufficient_user_quota\n"
        with tempfile.TemporaryDirectory() as tmp:       # 文件刚写过，但堆栈里的错误是五小时前的
            self.assertEqual(ep7.usage_alert(self._root(tmp, [self._row(3)], {"w.log": (stale, 1)}), self.NOW)["level"], "none")
        with tempfile.TemporaryDirectory() as tmp:
            out = ep7.usage_alert(self._root(tmp, [self._row(3)], {"w.log": (fresh, 1)}), self.NOW)
        self.assertEqual((out["level"], out["log_hits"][0]["count"]), ("critical", 1))

    def test_consecutive_403_needs_three_hits(self):
        two = {"a.log": ("HTTP Error 403: Forbidden\nHTTP Error 403: Forbidden\n", 3)}
        three = {"a.log": ("HTTP Error 403: Forbidden\n" * 3, 3)}
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(ep7.usage_alert(self._root(tmp, [self._row(3)], two), self.NOW)["level"], "none")
        with tempfile.TemporaryDirectory() as tmp:
            out = ep7.usage_alert(self._root(tmp, [self._row(3)], three), self.NOW)
        self.assertEqual((out["level"], out["log_hits"][0]["count"]), ("warn", 3))

    def test_huge_log_is_only_read_from_the_tail(self):
        big = "x" * 100 + "\n"
        text = "Arrearage early\n" + big * (ep7.ALERT_LOG_TAIL_BYTES // len(big) + 10)
        with tempfile.TemporaryDirectory() as tmp:
            out = ep7.usage_alert(self._root(tmp, [self._row(3)], {"big.log": (text, 2)}), self.NOW)
        self.assertEqual(out["level"], "none")          # 开头的那行在尾部窗口之外

    def test_missing_files_do_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = ep7.usage_alert(Path(tmp), self.NOW)
        self.assertEqual(out["level"], "none")
        self.assertFalse(out["usage_file_present"])


class FreshnessRouteTest(unittest.TestCase):
    def tearDown(self):
        ep7.clear_cache()

    def test_route_registered_and_overview_carries_counts_and_alert(self):
        self.assertIn("/api/ep7/freshness", ep7.ROUTES)
        fake = {"checked": 5, "stale": 2, "possible": 1, "pending_hot_reload": 0, "ok": 2, "processes": [], "services_not_running": [], "generated_at": "t"}
        import process_freshness
        original = process_freshness.collect
        process_freshness.collect = lambda **kw: fake
        self.addCleanup(lambda: setattr(process_freshness, "collect", original))
        ep7.clear_cache()
        out = ep7.freshness_projection()
        self.assertTrue(out["available"])
        self.assertEqual(out["headline"], "有 2 个进程未加载最新代码或配置")
        overview = ep7.overview_projection()
        self.assertEqual(overview["freshness"]["stale_processes"], 2)
        self.assertIn("level", overview["budget_alert"])

    def test_no_running_processes_is_unavailable_not_an_error(self):
        import process_freshness
        original = process_freshness.collect
        process_freshness.collect = lambda **kw: {"checked": 0, "services_not_running": ["a"]}
        self.addCleanup(lambda: setattr(process_freshness, "collect", original))
        self.assertFalse(ep7.freshness_projection()["available"])



def test_overview_serves_last_result_while_recomputing():
    import threading, time
    ep7.clear_cache()
    seen, gate = [], threading.Event()

    def build():
        seen.append(1)
        if len(seen) > 1:
            gate.wait(5)
        return ep7.ok(n=len(seen))
    assert ep7.cached_or_last("swr", build, ttl=0.01)["n"] == 1   # 第一次没有旧结果：原地等
    time.sleep(0.03)
    for _ in range(3):
        value = ep7.cached_or_last("swr", build, ttl=0.01)
        assert value["n"] == 1 and value["refreshing"] is True    # 重算卡住也不等
        time.sleep(0.02)
    gate.set()
    for _ in range(100):
        with ep7._LOCK:
            if ep7._CACHE["swr"][1]["n"] >= 2:
                break
        time.sleep(0.02)
    assert ep7._CACHE["swr"][1]["n"] == 2 and "refreshing" not in ep7._CACHE["swr"][1]
    ep7.clear_cache()

if __name__ == "__main__":
    unittest.main()


class CorrectionsAndNewStateTests(unittest.TestCase):
    """第三轮：存量修正记录、交接卡来源、过程记忆日志、按调用方的每日用量。"""

    class _Cur:
        def __init__(self, answers):
            self.answers, self.last = answers, None

        def execute(self, sql, params=None):
            self.last = sql

        def fetchone(self):
            return ("evolving_profile",)

        def fetchall(self):
            return self.answers[0] if "ep_supersession_batch" in self.last else self.answers[1]

    class _Conn:
        def __init__(self, answers):
            self.answers = answers

        def set_session(self, **kw):
            pass

        def cursor(self):
            return CorrectionsAndNewStateTests._Cur(self.answers)

        def close(self):
            pass

    def _root(self, tmp):
        root = Path(tmp)
        write(root / "profiles/evolving-profile-api.env", "EVOLVING_PROFILE_API_DATABASE_URL=postgresql://u:p@h/db\n")
        write(root / "guidance-v1/guidance-v1.json", json.dumps({"bank_id": "b"}))
        return root

    def test_corrections_merge_db_dedupe_and_files(self):
        answers = ([("backfill-dup:1", 200, "2026-12-10T00:00:00", "2026-12-10T01:00:00", 150), ("online", 3, None, None, 3)],
                   [("hg-1", "compact_summary", 40, 40, "2026-12-12"), ("hg-2", None, 5, 2, "2026-12-13")])
        with tempfile.TemporaryDirectory() as tmp:
            root = self._root(tmp)
            write(root / "process-memory/records.json", json.dumps({"records": [
                {"dedupe_batch": "dedupe_a", "updated_at": "2026-12-11"}, {"dedupe_batch": "dedupe_a", "updated_at": "2026-12-12"},
                {"dedupe_rep_batch": "dedupe_a", "updated_at": "2026-12-13"}, {"text": "无标记"}]}))
            write(root / "corrections/adjudicate-journal.jsonl", json.dumps({"batch_id": "b9", "op": "x"}) + "\n" + json.dumps({"op": "rollback"}) + "\n")
            write(root / "audit/native-receipt-event-backfill.json", json.dumps({"status": "applied", "backfilled_rows": 30, "generated_at": "2026-11-08"}))
            write(root / "audit/unrelated.json", "{}")
            out = ep7.corrections_projection(root, connect=lambda dsn, connect_timeout: self._Conn(answers))
        self.assertTrue(out["available"])
        rows = {r["batch"]: r for r in out["batches"]}
        self.assertEqual(rows["backfill-dup:1"]["kind"], "取代/去重裁决")
        self.assertEqual(rows["backfill-dup:1"]["count"], 200)
        self.assertTrue(rows["hg-1"]["rollbackable"])
        self.assertFalse(rows["hg-2"]["rollbackable"])  # 只有 2/5 带前像
        self.assertEqual((rows["dedupe_a"]["count"], rows["dedupe_a"]["representatives"], rows["dedupe_a"]["last_at"]), (2, 1, "2026-12-13"))
        files = {f["file"]: f for f in out["files"]}
        self.assertEqual(files["corrections/adjudicate-journal.jsonl"]["rollback_rows"], 1)
        self.assertEqual(files["audit/native-receipt-event-backfill.json"]["rows"], 30)
        self.assertNotIn("audit/unrelated.json", files)

    def test_corrections_lists_events_backfill_manifests_as_batches(self):
        """复审 B6：事件 is_automated 回填的清单放在 corrections/ 里，要作为一批列出来（含老清单：表头没有批次号）。"""
        header_old = {"type": "header", "database": "db1", "schema": "ep_events", "tool": "backfill_is_automated"}
        header_new = dict(header_old, batch_id="events-flag-20261218T000000Z")
        ev = lambda i: {"type": "event", "event_id": f"e{i}", "prior": {"is_automated": False}}  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp:
            root = self._root(tmp)
            write(root / "corrections/events-flag-old.jsonl", "\n".join(json.dumps(r) for r in [header_old, ev(1), ev(2), {"type": "resume", "database": "db1"}, ev(3)]) + "\n")
            write(root / "corrections/events-flag-new.jsonl", "\n".join(json.dumps(r) for r in [header_new, ev(1)]) + "\n")
            out = ep7.corrections_projection(root, connect=lambda dsn, connect_timeout: self._Conn(([], [])))
        rows = {r["batch"]: r for r in out["batches"]}
        self.assertEqual(rows["events-flag-20261218T000000Z"]["count"], 1)
        old = rows["events-flag-old"]  # 没有批次号时用文件名
        self.assertEqual((old["count"], old["rollbackable"]), (3, True))
        self.assertIn("事件", old["kind"])
        self.assertIn("backfill_is_automated.py --rollback", old["rollback_basis"])

    def test_corrections_database_down_keeps_other_sources(self):
        def boom(*a, **k):
            raise OSError("down")
        with tempfile.TemporaryDirectory() as tmp:
            root = self._root(tmp)
            write(root / "process-memory/records.json", json.dumps({"records": [{"dedupe_batch": "d1"}]}))
            out = ep7.corrections_projection(root, connect=boom)
        self.assertTrue(out["available"])
        self.assertFalse(out["sources"]["database"]["available"])
        self.assertEqual([r["batch"] for r in out["batches"]], ["d1"])

    def test_handoff_reports_no_persisted_card_and_source_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "summaries/session/2026-12/a.md", "---\nlevel: session\nkey: codex:1\ngenerated_at: 2026-12-17T00:00:00+00:00\n---\nx")
            out = ep7.handoff_projection(root)
        self.assertTrue(out["available"])
        self.assertIsNone(out["last_card"])
        self.assertEqual(out["card_sources"]["session_summaries"], 1)
        self.assertEqual(out["card_sources"]["newest_generated_at"], "2026-12-17T00:00:00+00:00")
        self.assertIn("回执文件还不存在", out["persisted_reason"])
        self.assertEqual(out["recent_cards"], [])
        self.assertEqual(out["receipt_switches"]["EVOLVING_PROFILE_HANDOFF_RECEIPT_BODY"]["value"], "off")

    def test_handoff_reads_recent_receipts_without_body(self):
        rows = [{"at": f"2026-12-18T00:0{i}:00+00:00", "session_hash": f"h{i}", "host": "claude-code", "found": i != 1,
                 "source": "episode_v1" if i != 1 else None, "degraded": False, "truncated": False, "chars": 100 + i,
                 "columns": {"goal": {"count": 1, "chars": 9}}, "body_sha256": "a" * 64, **({"body": "秘密正文"} if i == 2 else {})}
                for i in range(4)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "audit/handoff-card-receipts.jsonl", "\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
            out = ep7.handoff_projection(root, recent=3)
        self.assertEqual([c["session_hash"] for c in out["recent_cards"]], ["h3", "h2", "h1"])      # 新的在前
        self.assertEqual(out["last_card"]["session_hash"], "h3")
        self.assertTrue(out["recent_cards"][1]["body_stored"])
        self.assertNotIn("秘密正文", json.dumps(out, ensure_ascii=False))
        self.assertEqual(out["by_source"], {"episode_v1": 3, "not_found": 1})
        self.assertIsNone(out["persisted_reason"])

    def test_process_journal_counts_pending_and_host_switch(self):
        saved = {k: os.environ.get(k) for k in ("EP_STATUS_CLAUDE_SETTINGS", "EP_STATUS_CODEX_CONFIG", "EP_STATUS_LAUNCHAGENTS_DIR")}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in saved.items()])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.environ["EP_STATUS_LAUNCHAGENTS_DIR"] = str(root / "agents")
            write(root / "claude.json", json.dumps({"env": {"EVOLVING_PROFILE_PROCESS_JOURNAL": "1"}}))
            os.environ["EP_STATUS_CLAUDE_SETTINGS"] = str(root / "claude.json")
            os.environ["EP_STATUS_CODEX_CONFIG"] = str(root / "missing.toml")
            write(root / "process-memory/records.journal.jsonl",
                  json.dumps({"records": [{}, {}]}) + "\n" + json.dumps({"records": [{}]}) + "\n{半行")
            out = ep7.process_journal_projection(root)
        self.assertEqual((out["pending_commits"], out["pending_records"]), (2, 3))
        self.assertTrue(out["hosts"]["claude-code"]["enabled"])
        self.assertIsNone(out["hosts"]["codex"]["enabled"])
        self.assertEqual(out["hosts"]["codex"]["state"], "unknown")
        self.assertTrue(out["enabled_anywhere"])

    def test_process_journal_absent_is_zero_and_default_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["EP_STATUS_CLAUDE_SETTINGS"] = str(Path(tmp) / "none.json")
            self.addCleanup(lambda: os.environ.pop("EP_STATUS_CLAUDE_SETTINGS", None))
            out = ep7.process_journal_projection(Path(tmp))
        self.assertEqual((out["journal_bytes"], out["pending_records"]), (0, 0))
        self.assertFalse(out["journal_exists"])

    def test_budget_per_day_by_caller_and_entry_rows(self):
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        rows = [{"at": now, "caller": "kb.review", "priority": "background", "status": "ok", "total_tokens": 100},
                {"at": now, "caller": "kb.review", "priority": "background", "status": "ok", "total_tokens": 50},
                {"at": now, "scope": "old_scope", "status": "ok", "total_tokens": 10}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "state/offledger-llm-usage.jsonl", "\n".join(json.dumps(r) for r in rows))
            out = ep7.budget_projection(root)
        day = out["per_day_by_caller"][0]
        self.assertEqual(day["callers"]["kb.review"], {"calls": 2, "tokens": 150})
        self.assertEqual(out["entry_rows"], {"unified_entry": 2, "no_priority_field": 1})
        self.assertEqual(out["review_callers"], ["kb.review"])
        self.assertAlmostEqual(out["by_caller"][0]["share"], 150 / 160, places=3)

    def test_routes_registered(self):
        for path in ("/api/ep7/handoff", "/api/ep7/corrections", "/api/ep7/process-journal"):
            self.assertIn(path, ep7.ROUTES)


class MemberUsageTests(unittest.TestCase):
    """主模型与备用模型各自的 token 汇总（今天、近 7 天、近 14 天，按 Asia/Shanghai 自然日）。"""

    NOW = __import__("datetime").datetime(2026, 12, 18, 6, 0, tzinfo=__import__("datetime").timezone.utc)  # 上海 14:00

    def _root(self, tmp, fallbacks=None, rows=(), env=True):
        root = Path(tmp)
        providers = {"primary": {"name": "main-co", "base_url": "https://api.example.test/v1", "model": "big-1", "api_key": "k"},
                     "fallbacks": fallbacks if fallbacks is not None else [
                         {"name": "alt-a", "base_url": "https://docs.example.test/zh/get-api-key", "model": "small-1", "api_key": "k"},
                         {"name": "alt-b", "base_url": "https://llm.example.test/compatible-mode/v1", "model": "small-1", "api_key": "k"}]}
        write(root / "config/runtime-settings.json", json.dumps({"providers": providers}))
        write(root / "state/offledger-llm-usage.jsonl", "\n".join(json.dumps(r) for r in rows))
        if env:
            write(root / "profiles/evolving-profile-api.env", "EVOLVING_PROFILE_API_DATABASE_URL=postgres://nowhere/x\n")
        return root

    @staticmethod
    def _db(rows=None, database="evolving_profile", fail=False):
        class Cur:
            def __init__(self): self.last = ""
            def execute(self, sql, params=None): self.last = sql
            def fetchone(self): return (database,)
            def fetchall(self): return list(rows or [])
        class Conn:
            def set_session(self, **kwargs): pass
            def cursor(self): return Cur()
            def close(self): pass
        def connect(dsn, connect_timeout=3):
            if fail:
                raise OSError("down")
            return Conn()
        return connect

    def _usage(self, tmp, db_rows=None, offledger=(), **kwargs):
        root = self._root(tmp, rows=offledger, **{k: v for k, v in kwargs.items() if k in ("fallbacks", "env")})
        return ep7.member_usage_projection(root, now=self.NOW, connect=self._db(db_rows, **{k: v for k, v in kwargs.items() if k in ("fail", "database")}))

    @staticmethod
    def _group(out, window, key):
        return next(g for g in out["windows"][window]["groups"] if g["key"] == key)

    def test_primary_success_counts_only_primary(self):
        db = [("2026-12-18", "big-1", False, "0", "false", False, 3, 1000, 200)]
        with tempfile.TemporaryDirectory() as tmp:
            out = self._usage(tmp, db)
        primary = self._group(out, "today", "primary")
        self.assertEqual((primary["input_tokens"], primary["output_tokens"], primary["total_tokens"], primary["calls"]), (1000, 200, 1200, 3))
        for key in ("fallback_1", "fallback_2"):
            self.assertEqual(self._group(out, "today", key)["total_tokens"], 0)
        self.assertTrue(out["complete"])

    def test_failed_primary_then_fallback_each_side_counts_its_own(self):
        db = [("2026-12-18", "big-1", True, "0", "false", False, 1, 50, 0),
              ("2026-12-18", "small-1", False, "2", "true", False, 1, 400, 40)]
        with tempfile.TemporaryDirectory() as tmp:
            out = self._usage(tmp, db)
        primary, second = self._group(out, "today", "primary"), self._group(out, "today", "fallback_2")
        self.assertEqual((primary["calls"], primary["failed"], primary["total_tokens"], primary["fallback_calls"]), (1, 1, 50, 0))
        self.assertEqual((second["calls"], second["failed"], second["total_tokens"], second["fallback_calls"]), (1, 0, 440, 1))
        self.assertEqual(self._group(out, "today", "fallback_1")["calls"], 0)

    def test_estimated_rows_are_flagged(self):
        rows = [{"at": "2026-12-18T05:00:00+00:00", "model": "big-1", "status": "ok", "prompt_tokens": 90, "completion_tokens": 10,
                 "slot": 0, "role": "primary", "via_fallback": False, "estimated": True}]
        with tempfile.TemporaryDirectory() as tmp:
            out = self._usage(tmp, [], rows)
        primary = self._group(out, "today", "primary")
        self.assertEqual((primary["estimated_calls"], primary["total_tokens"]), (1, 100))

    def test_legacy_rows_are_classified_by_model_or_listed_apart(self):
        db = [("2026-12-18", "big-1", False, None, "", False, 2, 100, 10),      # 旧记录，模型名只对上主模型
              ("2026-12-18", "small-1", False, None, "", False, 4, 40, 4),     # 两个备用同模型：分不出第几个
              ("2026-12-18", "mystery-9", False, None, "", False, 5, 7, 1),    # 对不上任何配置
              ("2026-12-18", "", True, None, "", False, 6, 0, 0)]              # 错误行没有模型名
        with tempfile.TemporaryDirectory() as tmp:
            out = self._usage(tmp, db)
        self.assertEqual(self._group(out, "today", "primary")["calls"], 2)
        self.assertEqual(self._group(out, "today", "fallback_unspecified")["calls"], 4)
        legacy = self._group(out, "today", "legacy_unclassified")
        self.assertEqual((legacy["calls"], legacy["label"]), (11, "未归类（旧记录）"))
        self.assertEqual(self._group(out, "today", "fallback_1")["calls"], 0)

    def test_windows_use_shanghai_days(self):
        # 2026-12-17 16:30 UTC 已经是上海 12-18 00:30：算今天；12-17 15:30 UTC 是上海 12-17 23:30：算昨天
        rows = [{"at": "2026-12-17T16:30:00+00:00", "model": "big-1", "status": "ok", "prompt_tokens": 1, "completion_tokens": 1},
                {"at": "2026-12-17T15:30:00+00:00", "model": "big-1", "status": "ok", "prompt_tokens": 10, "completion_tokens": 10},
                {"at": "2026-12-10T15:30:00+00:00", "model": "big-1", "status": "ok", "prompt_tokens": 100, "completion_tokens": 100}]
        with tempfile.TemporaryDirectory() as tmp:
            out = self._usage(tmp, [], rows)
        self.assertEqual(self._group(out, "today", "primary")["total_tokens"], 2)
        self.assertEqual(self._group(out, "d7", "primary")["total_tokens"], 22)
        self.assertEqual(self._group(out, "d14", "primary")["total_tokens"], 222)

    def test_doc_page_fallback_is_listed_as_disabled_with_zero_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self._usage(tmp, [])
        disabled = self._group(out, "today", "fallback_1")
        self.assertEqual(disabled["status"], "disabled")
        self.assertEqual(disabled["disabled_reason"], "已停用（地址不是接口地址）")
        self.assertEqual(disabled["total_tokens"], 0)
        self.assertEqual(self._group(out, "today", "fallback_2")["status"], "active")

    def test_db_unreadable_marks_incomplete_but_keeps_script_side_numbers(self):
        rows = [{"at": "2026-12-18T05:00:00+00:00", "model": "big-1", "status": "ok", "prompt_tokens": 5, "completion_tokens": 5}]
        with tempfile.TemporaryDirectory() as tmp:
            out = self._usage(tmp, [], rows, fail=True)
        self.assertTrue(out["available"])
        self.assertFalse(out["complete"])
        self.assertFalse(out["sources"]["db"]["available"])
        self.assertEqual(self._group(out, "today", "primary")["total_tokens"], 10)

    def test_wrong_database_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self._usage(tmp, [("2026-12-18", "big-1", False, "0", "false", False, 1, 1, 1)], database="other_db")
        self.assertFalse(out["sources"]["db"]["available"])
        self.assertEqual(self._group(out, "today", "primary")["total_tokens"], 0)

    def test_budget_projection_carries_usage_and_stays_inside_size_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._root(tmp, rows=[{"at": "2026-12-18T05:00:00+00:00", "model": "big-1", "status": "ok", "prompt_tokens": 1, "completion_tokens": 1}], env=False)
            out = ep7.budget_projection(root)
        self.assertIn("member_usage", out)
        self.assertLessEqual(ep7._size(ep7.cap(dict(out))), ep7.MAX_BYTES)

    def test_unknown_model_name_label_is_not_a_bare_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._root(tmp, rows=[{"at": "2026-12-18T05:00:00+00:00", "status": "error"}], env=False)
            out = ep7.budget_projection(root)
        self.assertNotIn("unknown", out["by_model"])


class VersionProjectionTests(unittest.TestCase):
    def _run(self, version, manifest):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            (base / "config").mkdir()
            if version is not None:
                (base / "VERSION").write_text(version + "\n", encoding="utf-8")
            if manifest is not None:
                (base / "config/release-manifest.json").write_text(json.dumps({"product_version": manifest, "build_id": "b1"}), encoding="utf-8")
            old = ep7.ROOT
            ep7.ROOT = base
            try:
                return ep7.version_projection()
            finally:
                ep7.ROOT = old

    def test_consistent(self):
        out = self._run("7.0.0", "7.0.0")
        self.assertEqual((out["version"], out["consistent"], out["build_id"]), ("7.0.0", True, "b1"))

    def test_mismatch_returns_both(self):
        out = self._run("7.0.1", "7.0.0")
        self.assertIsNone(out["version"])
        self.assertFalse(out["consistent"])
        self.assertEqual(out["mismatch"], {"VERSION": "7.0.1", "release-manifest.json": "7.0.0"})

    def test_missing_one_is_not_guessed(self):
        out = self._run("7.0.0", None)
        self.assertIsNone(out["version"])
        self.assertEqual(out["version_file"], "7.0.0")
        self.assertIsNone(out["manifest_version"])

    def test_route_registered(self):
        self.assertIn("/api/ep7/version", ep7.ROUTES)


class ToolUsageTests(unittest.TestCase):
    """第二轮：工具用量按旧名/四入口分开与合并统计，通道子记录单列，选错（先空后换）分析。"""

    def _write(self, root, rows):
        audit = Path(root) / "audit"
        audit.mkdir(parents=True)
        (audit / "mcp-tool-activity.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

    def test_legacy_and_entry_names_split_and_merge(self):
        import datetime as _d
        now = ep7._now()
        before = (_d.datetime.now(_d.timezone.utc) - _d.timedelta(seconds=30)).isoformat(timespec="seconds")
        rows = [
            {"at": before, "tool": "user_recall", "via_alias": True, "alias_of": "ep_find", "tool_surface": "both", "check_id": "c1", "returned_count": 0},
            {"at": now, "tool": "ep_find", "via_alias": False, "tool_surface": "both", "check_id": "c1", "returned_count": 3, "tool_call_id": "t1"},
            {"at": now, "record_type": "facade_channel", "tool": "ep_find:user_recall", "channel_tool": "user_recall", "channel_kind": "fact",
             "parent_tool": "ep_find", "parent_tool_call_id": "t1", "returned_count": 3, "latency_ms": 900, "timed_out": False},
            {"at": now, "record_type": "facade_channel", "tool": "ep_find:agent_recall", "channel_tool": "agent_recall", "channel_kind": "process",
             "parent_tool": "ep_find", "parent_tool_call_id": "t1", "returned_count": 0, "latency_ms": 4000, "timed_out": True},
            {"at": now, "tool": "mcp__evolving_profile_controller__agent_recall", "check_id": "c2", "returned_count": 1},
        ]
        with tempfile.TemporaryDirectory() as root:
            self._write(root, rows)
            value = ep7.tool_usage_projection(Path(root), legacy_map={"user_recall": "ep_find", "agent_recall": "ep_find"})
        self.assertTrue(value["available"])
        self.assertEqual(value["total_calls"], 3)
        self.assertEqual(value["empty_returns"]["metric_changed_on"], "2026-12-18")  # 复审三级 5：空返回口径变更日期随接口返回
        self.assertIn("returned_count", value["empty_returns"]["note"])
        self.assertEqual(value["legacy_name_calls"], 2)
        self.assertEqual(value["entry_calls"], 1)
        self.assertTrue(value["by_tool"]["user_recall"]["legacy_name"])
        self.assertEqual(value["merged"]["ep_find"]["calls"], 3)
        self.assertEqual(value["merged"]["ep_find"]["via_legacy_name"], 2)
        self.assertEqual(value["by_channel"]["agent_recall"]["timed_out"], 1)
        self.assertEqual(value["by_channel"]["agent_recall"]["empty_while_other_hit"], 1)
        self.assertEqual(value["by_channel"]["user_recall"]["latency_ms_p50"], 900)
        self.assertEqual(value["wrong_choice"]["raw"], {"user_recall→ep_find": 1})
        self.assertEqual(value["wrong_choice"]["merged"], {})  # 合并看是同一个入口，不算换工具
        self.assertEqual(value["by_surface"], {"both": 2, "legacy": 1})
        self.assertEqual(value["surface_detail"]["inferred_legacy"], 1)
        self.assertEqual(value["surface_detail"]["unrecorded"], 0)

    def test_surface_inference_and_unrecorded_share(self):
        now = ep7._now()
        rows = [
            {"at": now, "tool": "user_recall", "returned_count": 1},                       # 无字段、名字在对照表 -> 推断 legacy
            {"at": now, "tool": "mystery_tool", "returned_count": 1},                      # 推断不了 -> unrecorded
            {"at": now, "tool": "user_recall", "tool_surface": "legacy", "returned_count": 1},  # 有记录
            {"at": now, "tool": "old_alias", "alias_of": "ep_find", "returned_count": 1},   # alias_of 也算旧名
        ]
        with tempfile.TemporaryDirectory() as root:
            self._write(root, rows)
            value = ep7.tool_usage_projection(Path(root), legacy_map={"user_recall": "ep_find"})
        detail = value["surface_detail"]
        self.assertEqual(value["by_surface"], {"legacy": 3, "unrecorded": 1})
        self.assertEqual((detail["recorded"], detail["inferred_legacy"], detail["unrecorded"]), ({"legacy": 1}, 2, 1))
        self.assertEqual(detail["unrecorded_share"], 0.25)
        self.assertEqual(detail["unrecorded_tools"], {"mystery_tool": 1})

    def test_missing_log_is_unavailable(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(ep7.tool_usage_projection(Path(root))["available"])

    def test_real_legacy_map_is_importable(self):
        mapping = ep7._legacy_map()
        if mapping:
            self.assertEqual(mapping.get("user_recall"), "ep_find")
            self.assertEqual(mapping.get("update_task_state"), "ep_write")
