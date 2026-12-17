"""T5/T6：暴露方式三态、别名计数与参数摘要进活动日志、T1 缺陷（task/arguments 类型）回归、占用下降。"""
import contextlib
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lib import tool_facade_surface as s

ROOT = Path(__file__).resolve().parents[1]


class SurfaceModeTests(unittest.TestCase):
    def test_repo_default_is_legacy(self):
        with tempfile.TemporaryDirectory() as home:
            self.assertEqual(s.resolve_surface({}, home=Path(home))["mode"], "legacy")

    def test_env_beats_config_and_host_beats_default(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "surface.json"
            path.write_text(json.dumps({"default": "both", "hosts": {"claude-desktop": "facade"}}))
            env = {s.SURFACE_CONFIG_ENV: str(path), "EVOLVING_PROFILE_HOST_ID": "claude-desktop"}
            self.assertEqual(s.resolve_surface(env)["mode"], "facade")
            self.assertEqual(s.resolve_surface({**env, "EVOLVING_PROFILE_HOST_ID": "codex"})["mode"], "both")
            self.assertEqual(s.resolve_surface({**env, s.SURFACE_ENV: "legacy"})["mode"], "legacy")

    def test_invalid_value_falls_back_to_legacy(self):
        out = s.resolve_surface({s.SURFACE_ENV: "everything"})
        self.assertEqual((out["mode"], out["source"]), ("legacy", "invalid_value_fallback"))

    def _tools(self):
        return [{"name": name, "description": "旧说明", "inputSchema": {"type": "object"}} for name in s.LEGACY_MAP] + \
               [{"name": "some_unmapped_tool", "description": "未映射", "inputSchema": {"type": "object"}}]

    def test_legacy_is_unchanged(self):
        tools = self._tools()
        self.assertEqual(s.apply_surface(tools, "legacy"), tools)

    def test_both_lists_everything_and_hints_old_tools(self):
        out = s.apply_surface(self._tools(), "both")
        names = [t["name"] for t in out]
        self.assertEqual(len(names), len(s.LEGACY_MAP) + 1 + 4)
        self.assertEqual(len(s.LEGACY_MAP), 43)
        recall = next(t for t in out if t["name"] == "user_recall")
        self.assertTrue(recall["description"].startswith("建议改用 ep_find"))
        self.assertIn("旧说明", recall["description"])

    def test_facade_hides_mapped_tools_but_keeps_unmapped(self):
        names = [t["name"] for t in s.apply_surface(self._tools(), "facade")]
        self.assertEqual(names, ["ep_find", "ep_read", "ep_status", "ep_write", "some_unmapped_tool"])

    def test_instructions_follow_mode(self):
        self.assertEqual(s.instructions_for("legacy", "旧"), "旧")
        self.assertTrue(s.instructions_for("facade", "旧").startswith("[ep-four-entry-contract"))
        self.assertIn("ep_find", s.instructions_for("both", "旧"))

    def test_contract_is_short_and_names_the_four_entries(self):
        text = s.contract_text()
        for name in ("ep_find", "ep_read", "ep_status", "ep_write", "outcome", "coverage", "next", "check_id"):
            self.assertIn(name, text)
        self.assertLess(len(text), 1200)

    def test_facade_footprint_is_at_least_half_smaller(self):
        mcp = importlib.import_module("evolving_profile_controller_mcp")
        from lib.host_integration.policy import READ_TOOLS, INBOX_WRITE_TOOLS
        allowed = READ_TOOLS | INBOX_WRITE_TOOLS
        legacy = [t for t in mcp._advertised_tool_list() if t["name"] in allowed and t["name"] in s.LEGACY_MAP]
        self.assertEqual(len(legacy), 30)
        before = s.surface_footprint(mcp._with_verbose_option(legacy))["total"]["estimate"]
        after = s.surface_footprint(mcp._with_verbose_option(s.FACADE_TOOLS))["total"]["estimate"]
        self.assertLessEqual(after, before * 0.5)


class ActivityLogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = importlib.import_module("evolving_profile_controller_mcp")

    def _reply(self, home, tool, arguments, value):
        output = io.StringIO()
        result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
        with patch.object(self.module.Path, "home", return_value=Path(home)), \
             patch.object(self.module, "CURRENT_TOOL_CALL", {"name": tool, "arguments": arguments}), \
             patch.object(self.module, "project_tool_review", return_value={"status": "disabled"}), \
             patch.dict(os.environ, {s.SURFACE_ENV: "both"}), contextlib.redirect_stdout(output):
            self.module.reply("id-1", result=result)
        return json.loads((Path(home) / ".evolving-profile/audit/mcp-tool-activity.jsonl").read_text().splitlines()[-1])

    def test_legacy_name_is_counted_as_alias_with_argument_summary(self):
        with tempfile.TemporaryDirectory() as home:
            event = self._reply(home, "user_recall", {"query": "私人问题原文", "max_results": 6}, {"memories": [{"id": "m1"}]})
        self.assertTrue(event["via_alias"])
        self.assertEqual(event["alias_of"], "ep_find")
        self.assertEqual(event["tool_surface"], "both")
        self.assertEqual(event["argument_summary"]["query"], {"type": "str", "len": 6})
        self.assertNotIn("私人问题原文", json.dumps(event["argument_summary"], ensure_ascii=False))

    def test_entry_call_logs_items_as_returned(self):
        with tempfile.TemporaryDirectory() as home:
            event = self._reply(home, "ep_find", {"query": "q"}, {"entry": "ep_find", "items": [{"id": "m1"}, {"id": "pm_2"}]})
        self.assertFalse(event["via_alias"])
        self.assertEqual(event["returned_count"], 2)
        self.assertEqual(event["memory_ids"], ["m1", "pm_2"])

    def test_tools_that_used_to_log_zero_get_a_real_count(self):
        with tempfile.TemporaryDirectory() as home:
            event = self._reply(home, "ep_exhaustive_search", {}, {"work_ledger": {"returned": 3}, "memory_units": {"returned": 2}})
        self.assertEqual(event["returned_count"], 5)

    def test_route_receipt_counts_entry_calls_as_checked_channels(self):
        receipt = self.module._route_receipt_counts({"history_plan": {"mandatory_history_tools": ["user_recall"]},
                                                     "tool_events": [{"tool": "ep_find", "returned_count": 2}]})
        self.assertEqual(receipt["coverage_contract"]["channels_checked"], ["ep_find"])
        self.assertEqual(receipt["coverage_contract"]["candidate_state"], "candidate_unverified")


class FacadeChannelLogTests(unittest.TestCase):
    """第二轮：每次 ep_find 写主记录之外，再按通道写子记录；宿主收到紧凑形态。"""

    @classmethod
    def setUpClass(cls):
        cls.module = importlib.import_module("evolving_profile_controller_mcp")

    def test_facade_call_writes_channel_rows_and_returns_compact_items(self):
        from test_tool_facade import FakeBackend
        with tempfile.TemporaryDirectory() as home, \
             patch.object(self.module.Path, "home", return_value=Path(home)), \
             patch.object(self.module, "CURRENT_TOOL_CALL", {"name": "ep_find", "tool_call_id": "tc-1"}), \
             patch.object(self.module, "_facade_backend", return_value=FakeBackend()), \
             patch.dict(os.environ, {s.SURFACE_ENV: "both"}):
            reply = self.module.facade_call("ep_find", {"query": "私人问题原文", "kinds": ["fact", "preference"], "check_id": "chk"})
            rows = [json.loads(line) for line in (Path(home) / ".evolving-profile/audit/mcp-tool-activity.jsonl").read_text().splitlines()]
        body = json.loads(reply["content"][0]["text"])
        self.assertNotIn("_channels", body)
        self.assertIn("row_defaults", body)
        self.assertEqual([r["tool"] for r in rows], ["ep_find:user_recall", "ep_find:user_preference"])
        for row in rows:
            self.assertEqual((row["record_type"], row["parent_tool"], row["parent_tool_call_id"], row["check_id"]),
                             ("facade_channel", "ep_find", "tc-1", "chk"))
            self.assertEqual(row["tool_surface"], "both")
            self.assertIn("latency_ms", row)
            self.assertIn("timed_out", row)
            self.assertNotIn("私人问题原文", json.dumps(row, ensure_ascii=False))

    def test_channel_log_switch_off_writes_nothing(self):
        from test_tool_facade import FakeBackend
        with tempfile.TemporaryDirectory() as home, \
             patch.object(self.module.Path, "home", return_value=Path(home)), \
             patch.object(self.module, "_facade_backend", return_value=FakeBackend()), \
             patch.dict(os.environ, {"EVOLVING_PROFILE_FACADE_CHANNEL_LOG": "0"}):
            self.module.facade_call("ep_find", {"query": "q", "kinds": ["fact"]})
            self.assertFalse((Path(home) / ".evolving-profile/audit/mcp-tool-activity.jsonl").exists())

    def test_process_write_permission_follows_governance(self):
        with patch.dict(os.environ, {"EVOLVING_PROFILE_HOST_ID": "claude-desktop"}):
            self.assertFalse(self.module._facade_authorize("update_task_state"))
            self.assertTrue(self.module._facade_authorize("kb_note"))
        with patch.dict(os.environ, {"EVOLVING_PROFILE_HOST_ID": "codex"}):
            self.assertTrue(self.module._facade_authorize("update_task_state"))


class StdioTests(unittest.TestCase):
    """真实起一个适配器进程（HOME 指向临时目录，活动日志不落到真实状态目录）。"""

    def _run(self, requests, extra_env=None):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ)
            env.update({"HOME": home, "EP_MCP_LIVE_RELOAD": "0",
                        "PYTHONPATH": ":".join(str(ROOT / p) for p in ("host-adapter", "guidance", "controller")),
                        "EVOLVING_PROFILE_GUIDANCE_SRC": str(ROOT / "guidance"), **(extra_env or {})})
            done = subprocess.run([sys.executable, str(ROOT / "host-adapter/evolving_profile_controller_mcp.py")],
                                  input="\n".join(json.dumps(r) for r in requests) + "\n", text=True,
                                  capture_output=True, env=env, timeout=60)
            rows = {row.get("id"): row for row in map(json.loads, filter(str.strip, done.stdout.splitlines()))}
            log = Path(home) / ".evolving-profile/audit/mcp-tool-activity.jsonl"
            events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            return rows, events

    def test_string_task_and_non_object_arguments_are_caller_contract_errors(self):
        rows, events = self._run([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "user_preference", "arguments": {"task": "当前任务", "check_id": "c"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "refresh_runtime_guidance", "arguments": {"task": "当前任务", "runtime_event": {"failure": "x"}}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "user_recall", "arguments": "一句话"}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "ep_find", "arguments": {"query": 5}}},
        ])
        for rid in (1, 2, 3, 4):
            self.assertEqual(rows[rid]["error"]["code"], -32602, rows[rid])
            self.assertNotIn("has no attribute", rows[rid]["error"]["message"])
        self.assertEqual([e["error_kind"] for e in events], ["caller_contract"] * 4)
        self.assertTrue(all("argument_summary" in e for e in events))

    def test_tools_list_follows_surface_mode_and_aliases_stay_callable(self):
        listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        init = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}
        rows, _ = self._run([init, listing])
        legacy = {t["name"] for t in rows[1]["result"]["tools"]}
        self.assertIn("user_recall", legacy)
        self.assertNotIn("ep_find", legacy)
        rows, _ = self._run([init, listing, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                             "params": {"name": "ep_status", "arguments": {"topic": "contract"}}},
                             {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                              "params": {"name": "read_memory_instructions", "arguments": {}}}],
                            {s.SURFACE_ENV: "facade"})
        facade = {t["name"] for t in rows[1]["result"]["tools"]}
        self.assertTrue({"ep_find", "ep_read", "ep_status", "ep_write"} <= facade)
        self.assertFalse(facade & set(s.LEGACY_MAP))
        self.assertTrue(rows[0]["result"]["instructions"].startswith("[ep-four-entry-contract"))
        body = json.loads(rows[2]["result"]["content"][0]["text"])
        self.assertEqual(body["outcome"], "hit")
        self.assertNotIn("error", rows[3])  # 旧名不再列出也照常可调

    def test_governed_host_lists_entries(self):
        listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        rows, _ = self._run([listing], {s.SURFACE_ENV: "facade", "EVOLVING_PROFILE_HOST_ID": "claude-desktop",
                                        "EVOLVING_PROFILE_OWNER_ID": "o", "EVOLVING_PROFILE_INSTALLATION_ID": "i"})
        self.assertEqual({t["name"] for t in rows[1]["result"]["tools"]}, {"ep_find", "ep_read", "ep_status", "ep_write"})

    def test_governed_host_cannot_reach_process_writes_through_ep_write(self):
        call = {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "ep_write", "arguments": {"target": "task_state", "payload": {"session_id": "s"}}}}
        rows, _ = self._run([call], {s.SURFACE_ENV: "facade", "EVOLVING_PROFILE_HOST_ID": "claude-desktop",
                                     "EVOLVING_PROFILE_OWNER_ID": "o", "EVOLVING_PROFILE_INSTALLATION_ID": "i"})
        self.assertEqual((rows[5]["error"]["code"], rows[5]["error"]["message"]), (-32001, "tool_not_authorized"))

    def test_codex_facade_lists_only_the_four_entries(self):
        listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        rows, _ = self._run([listing], {s.SURFACE_ENV: "facade", "EVOLVING_PROFILE_HOST_ID": "codex"})
        self.assertEqual({t["name"] for t in rows[1]["result"]["tools"]}, {"ep_find", "ep_read", "ep_status", "ep_write"})


if __name__ == "__main__":
    unittest.main()
