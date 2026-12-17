"""WP-706：每个宿主入口落下的宿主 / 模型标签正确；识别不出记 unidentified:<入口名>，不再默认 codex / unknown。"""
import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib.host_identity import is_unidentified, resolve_host_id, resolve_model_id  # noqa: E402

CLEAN = {"PATH": os.environ.get("PATH", "")}
ENTRIES = ("session_start", "recall", "retain", "post_tool_use", "pre_tool_use", "pre_compact", "retention_worker", "ham_adapter")


class HostIdentityTest(unittest.TestCase):
    def test_every_entry_uses_explicit_env_host(self):
        for host in ("claude-desktop", "claude-cli", "antigravity", "trae", "doubao", "workbuddy", "codex"):
            for entry in ENTRIES:
                self.assertEqual(resolve_host_id(entry, {}, {"EVOLVING_PROFILE_HOST_ID": host}), host)
                self.assertEqual(resolve_host_id(entry, {}, {"HINDSIGHT_AGENT_NAME": host}), host)

    def test_unidentified_names_the_entry_and_never_codex(self):
        for entry in ENTRIES:
            value = resolve_host_id(entry, {"session_id": "s"}, CLEAN)
            self.assertEqual(value, "unidentified:" + entry)
            self.assertTrue(is_unidentified(value))
            self.assertNotIn(value, ("codex", "unknown"))

    def test_claude_markers_do_not_become_codex(self):
        self.assertEqual(resolve_host_id("retain", {}, {"CLAUDE_CODE_ENTRYPOINT": "local-agent"}), "claude-desktop")
        self.assertEqual(resolve_host_id("retain", {}, {"CLAUDE_CODE_IS_COWORK": "1"}), "claude-desktop")
        self.assertEqual(resolve_host_id("retain", {}, {"CLAUDE_CODE_ENTRYPOINT": "cli"}), "claude-cli")
        self.assertEqual(resolve_host_id("retain", {}, {"CLAUDECODE": "1"}), "claude-code")
        self.assertEqual(resolve_host_id("retain", {"transcript_path": "/h/.claude/projects/x/s.jsonl"}, CLEAN), "claude-code")

    def test_codex_recognised_by_its_own_markers(self):
        self.assertEqual(resolve_host_id("session_start", {"transcript_path": "/h/.codex/sessions/rollout-1.jsonl"}, CLEAN), "codex")
        self.assertEqual(resolve_host_id("session_start", {}, {"CODEX_THREAD_ID": "t"}), "codex")

    def test_model_identity(self):
        self.assertEqual(resolve_model_id("recall", {"model": "m-1"}, CLEAN), "m-1")
        self.assertEqual(resolve_model_id("recall", {}, {"ANTHROPIC_MODEL": "claude-x"}), "claude-x")
        self.assertEqual(resolve_model_id("recall", {}, CLEAN), "unidentified:recall")


class EntryLabelTest(unittest.TestCase):
    def test_claude_bridge_detect_host(self):
        bridge = HERE.parent / "claude-code" / "hook_bridge_desktop.py"
        if not bridge.is_file():
            self.skipTest("the Claude bridge lives outside an installed runtime")
        spec = importlib.util.spec_from_file_location("hbd", HERE.parent / "claude-code" / "hook_bridge_desktop.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.detect_host({"CLAUDE_CODE_ENTRYPOINT": "local-agent"}), "claude-desktop")
        self.assertEqual(mod.detect_host({"CLAUDE_CODE_ENTRYPOINT": "cli"}), "claude-cli")
        self.assertEqual(mod.detect_host({}), "claude-code")
        self.assertEqual(mod.detect_host({"EP_HOST": "trae"}), "trae")

    def _ingress_row(self, env, transcript_path=None, model=None):
        import recall
        with tempfile.TemporaryDirectory() as tmp:
            audit = Path(tmp) / "ingress.jsonl"
            with mock.patch.dict(os.environ, env, clear=True):
                ok = recall.record_prompt_ingress({"promptIngressAuditPath": str(audit)}, "hello world", "s1", "/w",
                                                  transcript_path=transcript_path, model=model)
            self.assertTrue(ok)
            return json.loads(audit.read_text().splitlines()[-1])

    def test_recall_prompt_ingress_label_per_host(self):
        for host in ("claude-desktop", "claude-cli", "antigravity", "trae", "doubao"):
            row = self._ingress_row({"EVOLVING_PROFILE_HOST_ID": host}, model="m")
            self.assertEqual(row["host_id"], host)
            self.assertEqual(row["source"], host + "-userpromptsubmit")
        self.assertEqual(self._ingress_row({"CLAUDE_CODE_ENTRYPOINT": "local-agent"})["host_id"], "claude-desktop")
        self.assertEqual(self._ingress_row({}, transcript_path="/h/.codex/sessions/r.jsonl")["host_id"], "codex")

    def test_recall_unidentified_and_model(self):
        row = self._ingress_row({})
        self.assertEqual(row["host_id"], "unidentified:recall_prompt_ingress")
        self.assertEqual(row["model"], "unidentified:recall_prompt_ingress")
        self.assertEqual(self._ingress_row({}, model="gpt-x")["model"], "gpt-x")

    def test_no_default_codex_or_unknown_host_fallback_in_entries(self):
        pattern = re.compile(r"(HOST_ID|AGENT_NAME)['\"]\)\s*(or|,)\s*['\"](codex|unknown)['\"]")
        offenders = []
        for name in ("session_start.py", "recall.py", "retain.py", "post_tool_use.py", "pre_tool_use.py", "pre_compact.py", "retention_worker.py"):
            text = (HERE / name).read_text(encoding="utf-8")
            if pattern.search(text):
                offenders.append(name)
        ham = (HERE.parent / "ham-os" / "ham" / "adapter.py").read_text(encoding="utf-8")
        if pattern.search(ham) or "or 'codex').strip() or 'codex'" in ham:
            offenders.append("ham/adapter.py")
        self.assertEqual(offenders, [])

    def test_ham_adapter_agent_id(self):
        sys.path.insert(0, str(HERE.parent / "ham-os"))
        from ham import adapter
        with mock.patch.dict(os.environ, {"HINDSIGHT_AGENT_NAME": "claude-desktop"}, clear=True):
            self.assertEqual(adapter._agent_id({}), "claude-desktop")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(adapter._agent_id({}), "unidentified:ham_adapter")

    def test_kb_host_unidentified(self):
        import evolving_profile_controller_mcp as mcp
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(mcp._kb_host(), "unidentified:kb_controller_mcp")
        with mock.patch.dict(os.environ, {"EVOLVING_PROFILE_HOST_ID": "Trae-IDE"}, clear=True):
            self.assertEqual(mcp._kb_host(), "trae")
        with mock.patch.dict(os.environ, {"HINDSIGHT_AGENT_NAME": "claude-desktop"}, clear=True):
            self.assertEqual(mcp._kb_host(), "claude")


if __name__ == "__main__":
    unittest.main()
