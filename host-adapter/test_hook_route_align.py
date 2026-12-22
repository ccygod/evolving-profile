"""C9：钩子点名与内部路由器对齐——偏好类改点 user_preference、过程经验类改点 agent_recall；开关关时原样。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import recall

CID = "c" * 32


def route_text(prompt, route="recall"):
    return recall.format_memory_route_context({"check_id": CID, "recommended_route": route, "raw_prompt": prompt})


@patch.dict(os.environ, {"EVOLVING_PROFILE_INJECTION_SLIM": "0"})
class HookRouteAlignTests(unittest.TestCase):
    def test_off_keeps_original(self):
        with patch.dict(os.environ, {"EVOLVING_PROFILE_HOOK_ROUTE_ALIGN": "0", "EVOLVING_PROFILE_TOOL_SURFACE_MODE": "legacy"}):
            out = route_text("我写汇报材料时偏好什么格式？")
        self.assertIn("单点历史问题必须实际调用 user_recall", out)
        self.assertNotIn("route_aligned_by", out)

    def test_preference_question_points_to_user_preference(self):
        with patch.dict(os.environ, {"EVOLVING_PROFILE_HOOK_ROUTE_ALIGN": "1", "EVOLVING_PROFILE_TOOL_SURFACE_MODE": "legacy"}):
            out = route_text("我写汇报材料时偏好什么格式？")
        self.assertIn("必须实际调用 user_preference", out)
        self.assertIn('"probe_route": "recall"', out)

    def test_process_question_points_to_agent_recall(self):
        with patch.dict(os.environ, {"EVOLVING_PROFILE_HOOK_ROUTE_ALIGN": "1", "EVOLVING_PROFILE_TOOL_SURFACE_MODE": "legacy"}):
            out = route_text("上次部署虚构服务报错之后你是怎么修复的？")
        self.assertIn("agent_recall", out)

    def test_plain_fact_unchanged(self):
        with patch.dict(os.environ, {"EVOLVING_PROFILE_HOOK_ROUTE_ALIGN": "1", "EVOLVING_PROFILE_TOOL_SURFACE_MODE": "legacy"}):
            self.assertIsNone(recall._aligned_route("虚构项目的合同金额是多少？"))


if __name__ == "__main__":
    unittest.main()
