"""H3/H9 接线：两个开关默认关时 {}（回包不变）；开时按时机挑选并附裁决顺序。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import evolving_profile_controller_mcp as mcp

ROWS = [
    {"process_memory_id": "p1", "kind": "pattern", "recorded_outcome": "correct", "text": "先跑单测再改配置"},
    {"process_memory_id": "p2", "kind": "pattern", "failure_signature": ["errno_fake_42"], "text": "自动捕获失败-修复过程 errno_fake_42"},
]
OFF = {"EVOLVING_PROFILE_PROCESS_LOAD_POLICY": "0", "EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER": "0"}


class ProcessPolicyWiringTests(unittest.TestCase):
    def test_off_is_noop(self):
        with patch.dict(os.environ, OFF):
            self.assertEqual(mcp._process_load_and_order(ROWS, {"query": "x"}), {})

    def test_task_start_keeps_success_only(self):
        with patch.dict(os.environ, {**OFF, "EVOLVING_PROFILE_PROCESS_LOAD_POLICY": "1"}):
            out = mcp._process_load_and_order(ROWS, {"query": "部署新服务"})
        self.assertEqual([r["process_memory_id"] for r in out["rows"]], ["p1"])
        self.assertEqual(out["load_policy"]["held_back"], 1)

    def test_fault_picks_matching_troubleshooting(self):
        with patch.dict(os.environ, {**OFF, "EVOLVING_PROFILE_PROCESS_LOAD_POLICY": "1"}):
            out = mcp._process_load_and_order(ROWS, {"query": "报错 errno_fake_42", "phase": "recover"})
        self.assertEqual([r["process_memory_id"] for r in out["rows"]], ["p2"])
        self.assertEqual(out["rows"][0]["fault_match"]["match"], "exact")

    def test_conflict_order(self):
        with patch.dict(os.environ, {**OFF, "EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER": "1"}):
            out = mcp._process_load_and_order(ROWS, {"query": "x"})
        self.assertEqual(len(out["rows"]), 2)
        self.assertTrue(all(r["source_class"] == "skill_preference" for r in out["rows"]))
        self.assertEqual(out["conflict_order"]["order"][0], "current_instruction")


if __name__ == "__main__":
    unittest.main()
