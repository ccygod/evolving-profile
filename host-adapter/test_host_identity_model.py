"""U 工作流 A6/WP-706 收尾：规范化宿主名、模型标识取值路径、统一请求头；各路径产出的原始标识都能被归一。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import host_identity as hi  # noqa: E402
from lib.model_tiers import normalize_model_id  # noqa: E402

CLEAN = {"PATH": os.environ.get("PATH", "")}


def write_lines(rows):
    handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8")
    for row in rows:
        handle.write((row if isinstance(row, str) else json.dumps(row)) + "\n")
    handle.close()
    return handle.name


class CanonicalHostTest(unittest.TestCase):
    def test_registry_aliases_map_to_stored_labels(self):
        self.assertEqual(hi.canonical_host_id("doubao_work"), "doubao")
        self.assertEqual(hi.canonical_host_id("claude_code_cli"), "claude-cli")
        self.assertEqual(hi.canonical_host_id("Codex"), "codex")
        self.assertEqual(hi.canonical_host_id("some-new-host"), "some-new-host")
        self.assertEqual(hi.canonical_host_id("unidentified:recall"), "unidentified:recall")

    def test_env_host_goes_through_canonical(self):
        self.assertEqual(hi.resolve_host_id("recall", {}, {"EVOLVING_PROFILE_HOST_ID": "doubao_work"}), "doubao")

    def test_client_info_fallback(self):
        self.assertEqual(hi.host_from_client_info({"name": "codex-mcp-client"}), "codex")
        self.assertEqual(hi.host_from_client_info({"name": "Antigravity"}), "antigravity")
        self.assertEqual(hi.host_from_client_info({"name": "claude-code"}), "claude-code")
        self.assertIsNone(hi.host_from_client_info({"name": "mystery"}))
        self.assertIsNone(hi.host_from_client_info(None))


class ModelPathsTest(unittest.TestCase):
    def test_hook_input_string_object_and_camel_case(self):
        self.assertEqual(hi.resolve_model_id("recall", {"model": "claude-opus-5-5"}, CLEAN), "claude-opus-5-5")
        self.assertEqual(hi.resolve_model_id("recall", {"model": {"id": "claude-haiku-5-5", "display_name": "Haiku"}}, CLEAN),
                         "claude-haiku-5-5")
        self.assertEqual(hi.resolve_model_id("recall", {"modelName": "gemini-4-neon-medium"}, CLEAN), "gemini-4-neon-medium")

    def test_placeholder_values_are_not_models(self):
        self.assertEqual(hi.resolve_model_id("recall", {"model": "<synthetic>"}, CLEAN), "unidentified:recall")
        self.assertEqual(hi.resolve_model_id("recall", {"model": "unknown"}, {"ANTHROPIC_MODEL": "claude-x"}), "claude-x")

    def test_transcript_tail_claude_and_codex(self):
        claude = write_lines([{"type": "user", "message": {"role": "user", "content": "hi"}},
                              {"type": "assistant", "message": {"role": "assistant", "model": "claude-sonnet-5-5"}},
                              {"type": "assistant", "message": {"role": "assistant", "model": "<synthetic>"}}])
        codex = write_lines([{"type": "turn_context", "payload": {"model": "gpt-6.3-astra"}}, "not json"])
        try:
            self.assertEqual(hi.resolve_model_id("retain", {"transcript_path": claude}, CLEAN), "claude-sonnet-5-5")
            self.assertEqual(hi.resolve_model_id("retain", {"transcript_path": codex}, CLEAN), "gpt-6.3-astra")
            self.assertEqual(hi.resolve_model_id("retain", {"transcript_path": "/nonexistent"}, CLEAN), "unidentified:retain")
        finally:
            os.unlink(claude)
            os.unlink(codex)

    def test_input_beats_env_beats_transcript(self):
        transcript = write_lines([{"message": {"model": "from-transcript"}}])
        try:
            hook = {"transcript_path": transcript}
            self.assertEqual(hi.resolve_model_id("x", hook, {"ANTHROPIC_MODEL": "from-env"}), "from-env")
            self.assertEqual(hi.resolve_model_id("x", {**hook, "model": "from-input"}, {"ANTHROPIC_MODEL": "from-env"}), "from-input")
        finally:
            os.unlink(transcript)


class NormalizeAlignmentTest(unittest.TestCase):
    """各宿主在用的原始标识（取自近期回执与转录）都能被 normalize_model_id 归一成稳定的名字。"""
    RAW = {
        "claude-code": ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2", "claude-sonnet-5-5[1m]",
                        "us.anthropic.claude-sonnet-5-5-20261101-v1:0", "anthropic/claude-haiku-5-5"],
        "codex": ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6-luna", "gpt-5.6-terra"],
        "antigravity": ["gemini-4-neon-medium", "gemini-4-hydrogen-high", "gemini-4-hydrogen-tiered-xhigh", "claude-opus-5-5-medium"],
    }

    def test_every_raw_value_normalizes_to_a_real_name(self):
        for host, values in self.RAW.items():
            for raw in values:
                with self.subTest(host=host, raw=raw):
                    got = hi.normalize_host_model(raw, host)["normalized"]
                    self.assertFalse(hi.is_unidentified(got), got)
                    self.assertEqual(got, got.lower())
                    self.assertNotIn(".", got)
                    self.assertNotIn("[", got)

    def test_dotted_and_dashed_versions_merge(self):
        self.assertEqual(hi.normalize_host_model("gpt-6.3-astra", "codex")["normalized"],
                         hi.normalize_host_model("gpt-6-3-astra", "codex")["normalized"])

    def test_antigravity_effort_suffix_is_split_not_a_new_model(self):
        a = hi.normalize_host_model("gemini-4-hydrogen-medium", "antigravity")
        b = hi.normalize_host_model("gemini-4-hydrogen-high", "antigravity")
        c = hi.normalize_host_model("gemini-4-hydrogen-tiered-xhigh", "antigravity")
        self.assertEqual({a["normalized"], b["normalized"], c["normalized"]}, {"gemini-4-hydrogen"})
        self.assertEqual((a["effort"], b["effort"], c["effort"]), ("medium", "high", "tiered-xhigh"))
        self.assertEqual(hi.normalize_host_model("claude-opus-5-5-medium", "antigravity")["normalized"], "claude-opus-5-5")

    def test_other_hosts_keep_the_suffix(self):
        self.assertEqual(hi.normalize_host_model("some-model-high", "codex")["normalized"], normalize_model_id("some-model-high"))

    def test_known_gap_without_the_host_aware_step(self):
        """记录现状：model_tiers.normalize_model_id 本身不拆思考档位后缀；修复在 normalize_host_model 这一层。"""
        self.assertNotEqual(normalize_model_id("gemini-4-hydrogen-high"), normalize_model_id("gemini-4-hydrogen-medium"))


class HeaderTest(unittest.TestCase):
    def test_headers_carry_canonical_host_and_normalized_model(self):
        got = hi.attribution_headers("recall", {"model": "gpt-6.3-astra"}, {"EVOLVING_PROFILE_HOST_ID": "codex"})
        self.assertEqual(got, {hi.HEADER_HOST: "codex", hi.HEADER_HOST_MODEL: "gpt-6-3-astra"})

    def test_unidentified_names_the_entry(self):
        got = hi.attribution_headers("retain", {}, CLEAN)
        self.assertEqual(got[hi.HEADER_HOST], "unidentified:retain")
        self.assertEqual(got[hi.HEADER_HOST_MODEL], "unidentified:retain")

    def test_header_values_are_ascii_and_bounded(self):
        got = hi.attribution_headers("recall", {"model": "模型\r\nX-Evil: 1" + "a" * 500}, {"EVOLVING_PROFILE_HOST_ID": "h\nost"})
        for value in got.values():
            self.assertTrue(value.isascii())
            self.assertNotIn("\n", value)
            self.assertNotIn("\r", value)
            self.assertLessEqual(len(value), 120)

    def test_never_raises(self):
        self.assertIn(hi.HEADER_HOST, hi.attribution_headers(None, "not a dict", None))


if __name__ == "__main__":
    unittest.main()
