"""被转述内容（子智能体报告、粘贴、工具输出）触发的时间段/盘点判定只给弱提示，不给"必须"级强路由。夹具全部虚构。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import recall

CID = "d" * 32
REPORT = ('<agent-message from="x1"> [Subagent hand-back] The text below is the final report. '
          '2026-12-10 盘点了所有会话，梳理出本周的工作 </agent-message>')
ENV = {"EVOLVING_PROFILE_TOOL_SURFACE_MODE": "legacy", "EVOLVING_PROFILE_MODEL_TIER_DELIVERY": "0"}


def route_text(prompt, route="recall"):
    with patch.dict(os.environ, ENV):
        return recall.format_memory_route_context({"check_id": CID, "recommended_route": route, "raw_prompt": prompt})


class QuotedRouteTests(unittest.TestCase):
    def test_user_words_still_get_strong_exhaustive_route(self):
        out = route_text("梳理上周做了哪些工作")
        self.assertIn("必须先调用 ep_exhaustive_search", out)
        self.assertIn('"recommended_route": "exhaustive"', out)

    def test_pure_report_gets_weak_hint_and_no_forced_exhaustive(self):
        out = route_text(REPORT)
        self.assertNotIn("必须先调用 ep_exhaustive_search", out)
        self.assertNotIn('"recommended_route": "exhaustive"', out)
        self.assertIn("coverage_hint", out)
        self.assertIn("不是用户本轮的要求", out)
        self.assertIn("建议", out)
        self.assertNotIn("必须实际调用", out)  # 整条都是转述：原路由也降为建议

    def test_report_plus_user_trigger_is_strong(self):
        out = route_text(REPORT + " 帮我梳理上周做了哪些工作")
        self.assertIn("必须先调用 ep_exhaustive_search", out)

    def test_report_plus_plain_question_keeps_probe_route_strong(self):
        out = route_text(REPORT + " 虚构项目的合同金额是多少？")
        self.assertIn("单点历史问题必须实际调用 user_recall", out)
        self.assertIn("coverage_hint", out)  # 弱提示照给
        self.assertNotIn('"recommended_route": "exhaustive"', out)

    def test_route_query_uses_user_words_only(self):
        from lib.coverage_intent import split_quoted
        own, kinds = split_quoted(REPORT + " 虚构项目的合同金额是多少？")
        self.assertEqual(own, "虚构项目的合同金额是多少？")
        self.assertEqual(kinds, ["agent-message"])


if __name__ == "__main__":
    unittest.main()
