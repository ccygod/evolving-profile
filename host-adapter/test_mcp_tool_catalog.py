import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.context_summary import write_context_index  # noqa: E402


class McpToolCatalogTest(unittest.TestCase):
    def test_runtime_recovery_tool_is_listed_and_callable(self):
        root = Path(__file__).resolve().parents[1]
        # The adapter runs on an empty state directory under a throwaway HOME, and its services point at a
        # port nobody listens on: this test used to write its calls into the owner's live audit log.
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        home, state = Path(sandbox.name) / "home", Path(sandbox.name) / "state"
        home.mkdir()
        state.mkdir()
        config = state / "guidance-v1/guidance-v1.json"
        config.parent.mkdir()
        config.write_text(json.dumps({"schema": 1, "bank_id": "bank-test", "registry": str(config.with_name("guidance.sqlite3")),
                                      "read_mode": "canary", "write_mode": "shadow", "active_release": None}), encoding="utf-8")
        index = state / "context/context-index.json"
        write_context_index(index, [{"session_id": "s-1", "title": "商务智能与数据分析 课程", "status": "active",
                                     "summary": {"compact": "某市财经大学 商务智能与数据分析 备课"}}], [])
        env = {k: v for k, v in os.environ.items() if not k.startswith(("EVOLVING_PROFILE_", "HINDSIGHT_", "EP_"))}
        env.update({
            "HOME": str(home),
            "EVOLVING_PROFILE_STATE_ROOT": str(state),
            "EVOLVING_PROFILE_BANK_ID": "bank-test",
            "EVOLVING_PROFILE_CONTEXT_INDEX": str(index),
            "EVOLVING_PROFILE_GUIDANCE_CONFIG": str(config),
            "EVOLVING_PROFILE_TOPIC_CATALOG": str(state / "catalog/topics.sqlite3"),
            "EP_SYNTHETIC_TYPE": "hook_probe",
            "EP_MCP_LIVE_RELOAD": "0",
            "EVOLVING_PROFILE_CONTROLLER_URL": "http://127.0.0.1:9",
            "EVOLVING_PROFILE_STATUS_API_URL": "http://127.0.0.1:9",
            "EVOLVING_PROFILE_SOURCE_API_URL": "http://127.0.0.1:9",
            "PYTHONPATH": ":".join(str(root / part) for part in ("host-adapter", "guidance", "controller", "ham-os")),
            "EVOLVING_PROFILE_GUIDANCE_SRC": str(root / "guidance"),
        })
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "refresh_runtime_guidance", "arguments": {
                "task": {"objective": "恢复视觉验收", "current_user_message": "恢复视觉验收", "phase": "verify"},
                "runtime_event": {"capability": "computer_use", "failure": "transport_closed", "occurrence": 1, "required_for": "visual_acceptance"},
            }}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "user_preference", "arguments": {
                "memory_policy": "allowed", "loaded": [], "task": {"objective": "偏好", "phase": "understand", "current_constraints": [], "domains": [], "media": [], "resolved_entities": [], "unresolved_references": []},
                "check_id": "catalog-check-1",
            }}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "search_scenario_summary", "arguments": {
                "query": "某市财经大学 商务智能与数据分析", "context_type": "session", "limit": 8,
            }}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "catalog_search", "arguments": {
                "query": "商务智能与数据分析", "scope": "scenarios", "limit": 8,
            }}},
        ]
        completed = subprocess.run(
            [sys.executable, str(root / "host-adapter/evolving_profile_controller_mcp.py")],
            input="\n".join(json.dumps(item) for item in requests) + "\n",
            text=True,
            capture_output=True,
            env=env,
            timeout=20,
            check=True,
        )
        self.assertEqual([p for p in home.rglob("*") if p.is_file()], [])
        self.assertIn("catalog-check-1", (state / "audit/mcp-tool-activity.jsonl").read_text(encoding="utf-8"))
        rows = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
        tools = {item["name"] for item in next(row for row in rows if row.get("id") == 2)["result"]["tools"]}
        self.assertIn("refresh_runtime_guidance", tools)
        self.assertTrue({'catalog_list','catalog_search','catalog_read','record_evidence_decision','update_task_state','user_recall','user_research','user_preference','agent_recall','agent_research'} <= tools)
        self.assertNotIn('read_context_summary', tools)
        self.assertIn('search_scenario_summary', tools)
        self.assertNotIn('get_task_guidance', tools)
        self.assertNotIn('read_guidance', tools)
        self.assertNotIn('read_guidance_unit', tools)
        self.assertNotIn('search_scenario_contexts', tools)
        self.assertIn('rag_search', tools)
        listed = {item['name']: item for item in next(row for row in rows if row.get('id') == 2)['result']['tools']}
        for tool in ('read_scenario_summary', 'scenario_gate'):
            self.assertIn(tool, listed)
            self.assertIn('check_id', listed[tool]['inputSchema']['properties'])
        self.assertIn('episode_id', listed['read_scenario_summary']['inputSchema']['properties'])
        preference = next(item for item in next(row for row in rows if row.get("id") == 2)["result"]["tools"] if item["name"] == "user_preference")
        self.assertIn("check_id", preference["inputSchema"]["required"])
        self.assertEqual(preference["inputSchema"]["properties"]["check_id"]["type"], "string")
        payload = json.loads(next(row for row in rows if row.get("id") == 3)["result"]["content"][0]["text"])
        self.assertEqual(payload["mode"], "runtime_guidance_refresh")
        self.assertEqual(payload["persistence"], "none_current_turn_only")
        preference_reply = next(row for row in rows if row.get("id") == 4)
        self.assertIn("content", preference_reply["result"])
        scenario = json.loads(next(row for row in rows if row.get("id") == 5)["result"]["content"][0]["text"])
        self.assertEqual(scenario["schema"], "evolving-profile.search-scenario-summary.v1")
        self.assertTrue(scenario["coverage"]["navigation_only"])
        self.assertEqual([item["session_id"] for item in scenario["items"]], ["s-1"])
        self.assertTrue(all("summary" not in item for item in scenario["items"]))
        scenario_catalog = json.loads(next(row for row in rows if row.get("id") == 6)["result"]["content"][0]["text"])
        self.assertEqual(scenario_catalog["schema"], "evolving-profile.scenario-context-search.v1")
        self.assertTrue(scenario_catalog["coverage"]["navigation_only"])
        self.assertTrue(all("summary" not in item for item in scenario_catalog["items"]))


if __name__ == "__main__":
    unittest.main()
