"""强路由门槛：只有真正的盘点/时间段查全问法才"必须"穷举，其余降为弱提示。

夹具是虚构问法或对真实问法句式的虚构改写（保留"哪些/所有/列出/月份/哪个对话"等触发特征，对象、日期与措辞都换掉），
不含任何真实提问原文。"""
import datetime as dt
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import recall
from lib.coverage_intent import STRICT_ENV, TZ, detect, weak_hint

NOW = dt.datetime(2026, 12, 10, 10, 0, tzinfo=TZ)
CID = "e" * 32
ENV = {"EVOLVING_PROFILE_TOOL_SURFACE_MODE": "legacy", "EVOLVING_PROFILE_MODEL_TIER_DELIVERY": "0"}

STRONG = [
    "梳理上周做了哪些工作", "这个月都做了什么", "我一共有多少个会话", "把我之前聊过的所有关于报价的会话列出来",
    "上个月给哪些客户做过方案", "最近三个月的工作汇总一下", "统计一下今年做过的项目", "我之前做过哪些宣传册",
    "虚构课题甲做过哪些工作，全部列出", "在 EP 里帮我查 3、4、5 月份，给哪些客户做了哪些工作", "把EP里所有的供应商名单列给我",
    "之前涉及园艺课程提纲是哪个对话来着", "哪些项目是去年做的", "帮我复盘本周", "把所有的 session 都翻一遍，从EP上次升级到现在",
]
WEAK_OR_NONE = [
    "把所有测试都跑一遍", "全部做完吧", "修复所有的类型错误", "你刚才做了什么修改", "这个函数做了什么", "把所有项目的版本号升一下",
    "梳理一下这段代码的逻辑", "所有的客户都要在表格里显示", "无论是我的全部待办还是团队全部待办，都增加一个时间筛选",
    "统计学院的课程安排调整一下", "这个项目 7 天的待办情况让哪些人看到", "你做了哪些改动", "本周所有文件都改完",
    "你说的这个方案做了几轮，工作量大吗",
]


class StrictGateTests(unittest.TestCase):
    def test_real_inventory_questions_are_strong(self):
        for text in STRONG:
            c = detect(text, NOW)
            self.assertIsNotNone(c, text)
            self.assertEqual(c["strength"], "strong", text)

    def test_task_instructions_with_inventory_words_are_not_strong(self):
        for text in WEAK_OR_NONE:
            c = detect(text, NOW)
            self.assertTrue(c is None or c["strength"] == "weak", text)

    def test_downgraded_prompt_is_weak_loose_with_window(self):
        c = detect("本周所有文件都改完", NOW)
        self.assertEqual((c["strength"], c["weak_source"]), ("weak", "loose"))
        self.assertEqual(c["window"]["start"], "2026-12-07")

    def test_switch_off_restores_old_threshold(self):
        with patch.dict(os.environ, {STRICT_ENV: "0"}):
            for text in WEAK_OR_NONE[:3] + ["全部做完吧"]:
                c = detect(text, NOW)
                if c:
                    self.assertEqual(c.get("strength"), "strong", text)
            self.assertEqual(detect("全部做完吧", NOW)["strength"], "strong")

    def test_agent_subject_question_needs_memory_or_window_context(self):
        self.assertNotEqual((detect("你做了哪些改动", NOW) or {}).get("strength"), "strong")
        self.assertEqual(detect("上周你做了哪些改动", NOW)["strength"], "strong")

    def test_weak_hint_is_short_and_has_no_parameters(self):
        hint = weak_hint(detect("本周所有文件都改完", NOW))
        self.assertLessEqual(len(hint), 110)
        self.assertNotIn("limit", hint)
        self.assertNotIn("{", hint)
        self.assertIn("ep_exhaustive_search", hint)
        self.assertNotIn("必须", hint)

    def test_uploaded_files_wrapper_is_quoted(self):
        c = detect("<uploaded_files><file_path>/x/sessions/a.md</file_path></uploaded_files> 看哪些session", NOW)
        self.assertEqual(c["strength"], "strong")  # 用户原话里的"哪些session"仍算


class RouteTextTests(unittest.TestCase):
    def route_text(self, prompt, route="recall"):
        with patch.dict(os.environ, ENV):
            return recall.format_memory_route_context({"check_id": CID, "recommended_route": route, "raw_prompt": prompt})

    def test_strong_keeps_required_exhaustive_route(self):
        out = self.route_text("梳理上周做了哪些工作")
        self.assertIn("必须先调用 ep_exhaustive_search", out)
        self.assertIn('"recommended_route": "exhaustive"', out)

    def test_loose_prompt_gets_short_hint_and_probe_route(self):
        out = self.route_text("本周所有文件都改完")
        self.assertNotIn("必须先调用 ep_exhaustive_search", out)
        self.assertNotIn('"recommended_route": "exhaustive"', out)
        self.assertIn('"source": "loose"', out)
        self.assertIn("提示：提问里有时间段或盘点字样", out)
        self.assertNotIn('"limit": 200', out)
        self.assertNotIn("max_output_chars", out)

    def test_switch_off_keeps_old_forced_route(self):
        with patch.dict(os.environ, {STRICT_ENV: "0"}):
            out = self.route_text("全部做完吧")
        self.assertIn("必须先调用 ep_exhaustive_search", out)


if __name__ == "__main__":
    unittest.main()
