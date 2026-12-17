"""T4 命令行 ep 与 T7 评测适配器。"""
import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("ep_cli", HERE / "ep-cli.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


def run(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(argv)
    return code, out.getvalue()


class CliTests(unittest.TestCase):
    def test_help_lists_every_subcommand_and_moved_tool(self):
        code, text = run([])
        self.assertEqual(code, 0)
        for name in list(cli.PASSTHROUGH) + ["find", "read", "status", "route", "guide", "ledger", "reflect", "kb-status", "surface", "tools"]:
            self.assertIn(name, text)
        for command in cli.MOVED_TOOLS.values():
            self.assertIn(command.split()[1], text)

    def test_passthrough_scripts_exist(self):
        for script, _ in cli.PASSTHROUGH.values():
            self.assertTrue((HERE / script).is_file(), script)

    def test_passthrough_runs_the_script_with_the_rest_of_argv(self):
        with patch.object(cli.subprocess, "call", return_value=0) as call:
            self.assertEqual(cli.main(["mechanisms", "check", "--json"]), 0)
        args = call.call_args[0][0]
        self.assertTrue(args[1].endswith("mechanism-registry.py"))
        self.assertEqual(args[2:], ["check", "--json"])

    def test_route_is_offline(self):
        code, text = run(["route", "上周都做了哪些项目"])
        self.assertEqual(json.loads(text)["depth"], "exhaustive")

    def test_guide_contract(self):
        code, text = run(["guide", "--contract"])
        self.assertIn("ep_find", text)

    def test_tools_footprint_by_mode(self):
        _, text = run(["tools", "--mode", "facade", "--governed"])
        value = json.loads(text)
        self.assertEqual(value["names"], ["ep_find", "ep_read", "ep_status", "ep_write"])
        _, text = run(["tools", "--mode", "legacy", "--governed"])
        self.assertEqual(len(json.loads(text)["names"]), 30)

    def test_ledger_and_reflect_reach_the_kb_functions(self):
        with patch.object(cli, "_kb", return_value={"ok": True}) as kb:
            run(["ledger", "--days", "30"]); run(["reflect"]); run(["kb-status"])
        self.assertEqual([c[0][0] for c in kb.call_args_list], ["kb_ledger", "kb_reflect", "kb_status"])

    def test_shell_wrapper_shows_help(self):
        done = subprocess.run([str(HERE / "ep"), "--help"], capture_output=True, text=True, timeout=60,
                              env={"EP_PYTHON": sys.executable, "PATH": "/usr/bin:/bin", "HOME": str(Path.home())})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("ep_find", done.stdout)


class EvalAdapterTests(unittest.TestCase):
    def test_candidates_keep_ids_sources_and_full_text(self):
        from lib.tool_facade_eval import _candidates
        value = {"items": [{"id": "m1", "kind": "fact", "via": "user_recall", "preview": "截断", "confidence": "low"},
                           {"id": "chunk:c9", "kind": "fact", "via": "find_sources", "document_id": "d9", "preview": "原话"},
                           {"id": "pref:u:1", "kind": "preference", "via": "user_preference", "preview": "偏好"}],
                 "backend_results": [{"via": "user_recall", "value": {"memories": [
                     {"id": "m1", "text": "完整正文", "document_id": "d1", "chunk_id": "c1", "source_memory_ids": ["s1"]}]}}]}
        cands = _candidates(value)
        self.assertEqual(cands[0]["text"], "完整正文")
        self.assertEqual((cands[0]["document_id"], cands[0]["chunk_id"], cands[0]["refs"]), ("d1", "c1", ["s1"]))
        self.assertEqual((cands[1]["id"], cands[1]["chunk_id"]), ("c9", "c9"))
        self.assertEqual(cands[2]["id"], "u:1")

    def test_facade_readers_match_live_reader_signature(self):
        from lib import tool_facade_eval as e
        from lib.memory_eval import TOOLS

        class Env:
            mcp = None
        with patch.object(e, "eval_backend", return_value={"user_recall": lambda a: {"memories": [{"id": "m1", "text": "t"}]}}), \
             patch("lib.tool_router.hook_signals", return_value={"plan": {}, "process": {}, "coverage": None}):
            readers = e.facade_readers(Env())
            self.assertEqual(set(readers), set(TOOLS))
            read = readers["user_recall"]({"question": "q", "tool": "user_preference"})
        self.assertEqual([c["id"] for c in read["candidates"]], ["m1"])
        self.assertIsNone(read["error"])
        self.assertIn("payload_text", read)


if __name__ == "__main__":
    unittest.main()
