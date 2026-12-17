"""T2 内部路由器：显式参数优先、拿不准多查、T1 选错样本（虚构措辞）当用例。"""
import unittest

from lib import tool_router as r


def plan(**kw):
    base = {"recommended_route": "recall", "memory_policy": {"history_allowed": True}, "history_dependency": "possible",
            "focus_terms": []}
    base.update(kw)
    return {"plan": base, "process": {}, "coverage": None}


class ExplicitWinsTests(unittest.TestCase):
    def test_explicit_kinds_are_taken_as_is(self):
        out = r.route("Agent 过去怎么修复 MCP 超时的", kinds=["kb"], signals=plan())
        self.assertEqual(out["kinds"], ["kb"])
        self.assertTrue(out["explicit"]["kinds"])
        self.assertEqual(out["fallback_kinds"], [])

    def test_kind_aliases_and_all(self):
        self.assertEqual(r.normalize_kinds("facts,knowledge"), ["fact", "kb"])
        self.assertEqual(r.normalize_kinds(["all"]), list(r.MAIN_KINDS))
        with self.assertRaises(ValueError):
            r.normalize_kinds(["nonsense"])

    def test_explicit_mode_and_exhaustive(self):
        out = r.route("随便问问", kinds=["fact"], mode="literal", terms=["原话"], signals=plan())
        self.assertEqual(out["fact_modes"], ["literal"])
        out = r.route("随便问问", kinds=["fact"], exhaustive=False, signals=plan(recommended_route="research"))
        self.assertEqual(out["depth"], "point")
        self.assertEqual(out["fact_modes"], ["point"])

    def test_scope_string_is_a_kind(self):
        self.assertEqual(r.route("x", scope="catalog", signals=plan())["kinds"], ["catalog"])

    def test_explicit_kinds_ignore_memory_ban(self):
        banned = plan(memory_policy={"history_allowed": False})
        self.assertEqual(r.route("不要查历史记忆", kinds=["fact"], signals=banned)["kinds"], ["fact"])


class DefaultRoutingTests(unittest.TestCase):
    def test_fact_is_always_in(self):
        self.assertIn("fact", r.route("孩子准备上哪个小学", signals=plan())["kinds"])

    def test_scenario_question_from_t1_samples(self):
        # T1 4.1：事实召回为空、改查会话纪要才命中（"哪个对话里谈过 X"）
        out = r.route("哪个对话里谈过某培训大纲", signals=plan())
        self.assertEqual(out["kinds"][:1], ["fact"])
        self.assertIn("scenario", out["kinds"])

    def test_process_question_goes_to_process_too(self):
        out = r.route("某服务断电后起不来怎么处理的", signals=plan())
        self.assertIn("process", out["kinds"])
        self.assertIn("fact", out["kinds"])

    def test_hook_process_hint_is_reused(self):
        sig = plan(); sig["process"] = {"required": True, "primary_tool": "agent_research"}
        out = r.route("跨任务看看", signals=sig)
        self.assertIn("process", out["kinds"])
        self.assertEqual(out["process_mode"], "research")

    def test_preference_question(self):
        self.assertIn("preference", r.route("写文档的时候数字有啥讲究", signals=plan())["kinds"])
        self.assertIn("preference", r.route("x", signals=plan(recommended_route="get_preference"))["kinds"])

    def test_record_question_keeps_literal_fallback(self):
        # T1 4.1：个人记录为空、改字面检索才命中
        out = r.route("那辆车的车牌是多少", signals=plan(focus_terms=["车牌"]))
        self.assertIn("record", out["kinds"])
        self.assertEqual(out["fallback_literal_terms"], ["车牌"])

    def test_kb_question(self):
        self.assertIn("kb", r.route("知识库里关于沉淀的规则", signals=plan())["kinds"])

    def test_inventory_window_goes_exhaustive(self):
        sig = plan(recommended_route="research", history_dependency="complex")
        sig["coverage"] = {"route": "exhaustive", "window": {"start": "2026-11-01", "end": "2026-11-07"}}
        out = r.route("上周都做了哪些项目", signals=sig)
        self.assertEqual(out["depth"], "exhaustive")
        self.assertEqual(out["fact_modes"], ["research", "inventory"])
        self.assertEqual(out["time_window"]["start"], "2026-11-01")

    def test_quoted_literal_request(self):
        out = r.route("找一下“预算口径”这句原话", signals=plan())
        self.assertIn("literal", out["fact_modes"])
        self.assertEqual(out["literal_terms"], ["预算口径"])

    def test_memory_ban_drops_history_kinds(self):
        out = r.route("不要查历史记忆，按偏好写", signals=plan(memory_policy={"history_allowed": False}))
        self.assertNotIn("fact", out["kinds"])
        self.assertTrue(out["blocked"])
        self.assertEqual(out["fallback_kinds"], [])

    def test_fallback_neighbours_listed(self):
        out = r.route("孩子准备上哪个小学", signals=plan())
        self.assertEqual(out["fallback_kinds"], ["scenario", "process"])

    def test_router_off_switch_queries_all_main_kinds(self):
        out = r.route("孩子准备上哪个小学", signals=plan(), env={r.ROUTER_MODE_ENV: "all"})
        self.assertEqual(out["kinds"], list(r.MAIN_KINDS))
        self.assertEqual(out["router_mode"], "all")

    def test_collaboration_conventions_also_query_preference(self):
        for text in ("周报里的图表要不要加图例", "帮我订会议室要注意什么", "我对配色提过什么要求", "做完的活什么时候才算交付"):
            with self.subTest(text=text):
                self.assertIn("preference", r.route(text, signals=plan())["kinds"])

    def test_procedure_and_switch_questions_also_query_process(self):
        for text in ("发布前的检查流程是什么", "为什么没用新的缓存方案", "把队列换成另一个实现行不行"):
            with self.subTest(text=text):
                self.assertIn("process", r.route(text, signals=plan())["kinds"])

    def test_real_hook_signals_load_without_network(self):
        out = r.route("上周都做了哪些项目")
        self.assertIn("fact", out["kinds"])
        self.assertEqual(out["depth"], "exhaustive")


if __name__ == "__main__":
    unittest.main()
