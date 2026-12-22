"""EP 7.0（U 工作流）桥接：模型标识补全、压缩后首轮信号、旧说明替身失效、转录转换器认得 7.0 的注入标签。"""
import json, os, subprocess, sys, tempfile, time, unittest, uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "host-adapter"))
import hook_bridge_desktop as hb
import desktop_rollout as dr

BRIDGE = ROOT / "hook_bridge_desktop.py"
FAKE_ADAPTER = '''import json, os, sys
payload = json.load(sys.stdin)
with open(os.environ["FAKE_CAPTURE"], "a", encoding="utf-8") as f:
    f.write(json.dumps({"script": os.path.basename(sys.argv[0]), "payload": payload,
        "env": {k: os.environ.get(k) for k in ("EVOLVING_PROFILE_MODEL_ID", "EVOLVING_PROFILE_POST_COMPACT", "EVOLVING_PROFILE_COMPACT_SEQ", "HINDSIGHT_AGENT_NAME")}}) + "\\n")
'''


class BridgeFlow(unittest.TestCase):
    """真起桥接子进程；HOME 指向临时目录，里面放一个只记录输入的假适配器。"""

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.home = Path(os.path.realpath(self.t.name))
        ad = self.home / ".evolving-profile" / "runtime" / "host-adapter"
        ad.mkdir(parents=True)
        for name in ("session_start.py", "recall.py", "pre_tool_use.py", "post_tool_use.py", "pre_compact.py", "retain.py"):
            (ad / name).write_text(FAKE_ADAPTER, encoding="utf-8")
        self.capture = self.home / "capture.jsonl"
        self.sid = str(uuid.uuid4())
        self.transcript = self.home / "t.jsonl"
        self.transcript.write_text(json.dumps({"role": "user", "content": "你好"}) + "\n", encoding="utf-8")

    def tearDown(self):
        self.t.cleanup()

    def fire(self, event, **extra):
        payload = {"session_id": self.sid, "transcript_path": str(self.transcript), "cwd": "/work", **extra}
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "EVOLVING", "HINDSIGHT"))}
        env.update({"HOME": str(self.home), "CLAUDE_CODE_ENTRYPOINT": "claude-desktop", "FAKE_CAPTURE": str(self.capture)})
        p = subprocess.run([sys.executable, str(BRIDGE), event], input=json.dumps(payload), text=True, capture_output=True,
                           timeout=60, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        rows = [json.loads(l) for l in self.capture.read_text().splitlines()] if self.capture.exists() else []
        return rows[-1] if rows else None

    def test_prompt_event_gets_the_model_seen_on_earlier_events(self):
        self.fire("session", model="claude-opus-5-5", source="startup")
        got = self.fire("recall", prompt="继续")                       # UserPromptSubmit 的输入本身不带 model
        self.assertEqual(got["payload"]["model"], "claude-opus-5-5")
        self.assertEqual(got["env"]["EVOLVING_PROFILE_MODEL_ID"], "claude-opus-5-5")
        self.assertEqual(got["payload"]["host_id"], "claude-desktop")
        self.assertEqual(got["env"]["HINDSIGHT_AGENT_NAME"], "claude-desktop")

    def test_posttool_skips_the_transcript_snapshot(self):
        got = self.fire("posttool", tool_name="Bash", tool_input={"command": "ls"})
        self.assertEqual(got["payload"]["transcript_path"], str(self.transcript))   # passed through, not rewritten
        self.assertFalse((self.home / ".evolving-profile" / "claude-code" / "transcripts" / "revisions").exists())
        got = self.fire("recall", prompt="继续")
        self.assertIn("revisions", got["payload"]["transcript_path"])

    def test_posttool_context_reaches_the_agent(self):
        ad = self.home / ".evolving-profile" / "runtime" / "host-adapter" / "post_tool_use.py"
        ad.write_text(FAKE_ADAPTER + 'print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", '
                      '"additionalContext": "<evolving_profile_error_recall>上次这样修好</evolving_profile_error_recall>"}}))\n',
                      encoding="utf-8")
        payload = {"session_id": self.sid, "transcript_path": str(self.transcript), "cwd": "/work", "tool_name": "Bash"}
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "EVOLVING", "HINDSIGHT"))}
        env.update({"HOME": str(self.home), "CLAUDE_CODE_ENTRYPOINT": "claude-desktop", "FAKE_CAPTURE": str(self.capture)})
        p = subprocess.run([sys.executable, str(BRIDGE), "posttool"], input=json.dumps(payload), text=True,
                           capture_output=True, timeout=60, env=env)
        out = json.loads(p.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PostToolUse")
        self.assertIn("上次这样修好", out["additionalContext"])

    def test_tool_failure_becomes_an_error_response_and_injects(self):
        ad = self.home / ".evolving-profile" / "runtime" / "host-adapter" / "post_tool_use.py"
        ad.write_text(FAKE_ADAPTER + 'print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", '
                      '"additionalContext": "<evolving_profile_error_recall>换个路径</evolving_profile_error_recall>"}}))\n',
                      encoding="utf-8")
        payload = {"session_id": self.sid, "transcript_path": str(self.transcript), "cwd": "/work",
                   "tool_name": "Bash", "tool_input": {"command": "nope"}, "error": "Exit code 127\ncommand not found"}
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "EVOLVING", "HINDSIGHT"))}
        env.update({"HOME": str(self.home), "CLAUDE_CODE_ENTRYPOINT": "claude-desktop", "FAKE_CAPTURE": str(self.capture)})
        p = subprocess.run([sys.executable, str(BRIDGE), "posttoolfail"], input=json.dumps(payload), text=True,
                           capture_output=True, timeout=60, env=env)
        got = [json.loads(l) for l in self.capture.read_text().splitlines()][-1]
        self.assertEqual(got["payload"]["tool_response"]["is_error"], True)
        self.assertIn("127", got["payload"]["tool_response"]["error"])
        out = json.loads(p.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PostToolUseFailure")
        self.assertIn("换个路径", out["additionalContext"])

    def test_model_change_mid_session_is_followed(self):
        self.fire("session", model="claude-opus-5-5")
        self.fire("posttool", model="claude-sonnet-5-5", tool_name="Bash")
        self.assertEqual(self.fire("recall", prompt="x")["payload"]["model"], "claude-sonnet-5-5")

    def test_subagent_model_never_overwrites_the_main_agent(self):
        self.fire("session", model="claude-opus-5-5")
        self.fire("posttool", model="claude-haiku-5-5", agent_id="sub1", tool_name="Bash")
        self.assertEqual(self.fire("recall", prompt="x")["payload"]["model"], "claude-opus-5-5")

    def test_transcript_tail_is_the_last_resort(self):
        self.transcript.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "claude-fable-5-2",
                                                                              "content": "好"}}) + "\n", encoding="utf-8")
        self.assertEqual(self.fire("recall", prompt="x")["payload"]["model"], "claude-fable-5-2")

    def test_no_model_anywhere_leaves_it_unset_for_the_adapter_to_mark_unidentified(self):
        got = self.fire("recall", prompt="x")
        self.assertNotIn("model", got["payload"])
        self.assertIsNone(got["env"]["EVOLVING_PROFILE_MODEL_ID"])

    def test_compact_signal_reaches_session_start_and_first_prompt_only(self):
        self.fire("session", model="m-1", source="startup")
        self.assertNotIn("ep_post_compact", self.fire("recall", prompt="a")["payload"])
        pre = self.fire("precompact", trigger="auto")
        self.assertEqual(pre["payload"]["ep_pre_compact"]["trigger"], "auto")
        s = self.fire("session", source="compact")
        self.assertEqual(s["payload"]["ep_post_compact"]["phase"], "session_start")
        self.assertEqual(s["env"]["EVOLVING_PROFILE_POST_COMPACT"], "1")
        first = self.fire("recall", prompt="压缩后的第一句")
        self.assertEqual(first["payload"]["ep_post_compact"], {"post_compact": True, "phase": "first_prompt", "trigger": "auto", "seq": 1})
        self.assertEqual(first["env"]["EVOLVING_PROFILE_POST_COMPACT"], "1")
        second = self.fire("recall", prompt="第二句")
        self.assertNotIn("ep_post_compact", second["payload"])
        self.assertIsNone(second["env"]["EVOLVING_PROFILE_POST_COMPACT"])

    def test_relayed_report_after_compaction_does_not_use_up_the_first_prompt(self):
        report = '<agent-message from="a1">\n虚构回报：全部通过。\n</agent-message>'
        self.fire("precompact", trigger="auto")
        relayed = self.fire("recall", prompt=report)
        self.assertEqual(relayed["payload"]["ep_post_compact"]["phase"], "relayed_message")
        self.assertNotIn("ep_post_compact", self.fire("recall", prompt=report)["payload"])  # 交接卡只随转发消息带一次
        note = '<task-notification>\n<task-id>x</task-id>\n<status>completed</status>\n</task-notification>'
        self.assertNotIn("ep_post_compact", self.fire("recall", prompt=note)["payload"])
        self.assertEqual(self.fire("recall", prompt="用户自己的第一句")["payload"]["ep_post_compact"]["phase"], "first_prompt")

    def test_second_compaction_gets_its_own_sequence(self):
        for _ in range(2):
            self.fire("precompact", trigger="manual")
            self.fire("recall", prompt="x")
        self.fire("precompact", trigger="auto")
        self.assertEqual(self.fire("recall", prompt="y")["payload"]["ep_post_compact"]["seq"], 3)

    def test_first_prompt_flag_works_when_session_start_compact_never_fires(self):
        self.fire("precompact", trigger="auto")
        self.assertEqual(self.fire("recall", prompt="x")["payload"]["ep_post_compact"]["phase"], "first_prompt")

    def test_session_start_compact_without_precompact_is_still_flagged(self):
        got = self.fire("session", source="compact")
        self.assertTrue(got["payload"]["ep_post_compact"]["post_compact"])

    def test_subagent_compaction_does_not_flag_the_main_session(self):
        self.fire("precompact", trigger="auto", agent_id="sub1")
        self.assertNotIn("ep_post_compact", self.fire("recall", prompt="x")["payload"])

    def test_ordinary_resume_and_clear_are_not_compaction(self):
        for source in ("startup", "resume", "clear"):
            self.assertNotIn("ep_post_compact", self.fire("session", source=source)["payload"])

    def test_stale_marker_is_not_taken_for_a_compaction_first_prompt(self):
        self.fire("precompact", trigger="auto")
        key = hb._safe_key(self.sid)
        state_file = self.home / ".evolving-profile" / "claude-code" / "compact-state" / (key + ".json")
        state = json.loads(state_file.read_text())
        state["precompact_at"] = time.time() - 3 * 86400
        state_file.write_text(json.dumps(state))
        self.assertNotIn("ep_post_compact", self.fire("recall", prompt="x")["payload"])

    def test_precompact_drops_the_instruction_stub_marker(self):
        marker = self.home / ".evolving-profile" / "claude-code" / "instruction-seen" / hb._safe_key(self.sid)
        marker.parent.mkdir(parents=True)
        marker.write_text("1")
        self.fire("precompact", trigger="auto")
        self.assertFalse(marker.exists())


NEW_BLOCKS = (
    '<ep_prompt_binding check_id="810d3cb907d344aea32835a98b2d400c">Use this ID …</ep_prompt_binding>\n'
    '<evolving_profile_memory_use_instruction version="v2" sha256="abc" deduped="full text delivered at SessionStart of this session"/>\n'
    '<evolving_profile_guidance_entry mode="navigation_plus_get_preference_candidate_packet" deduped="与本会话此前送达的版本相同，仍然有效，不再重复"/>\n'
    '<evolving_profile_navigation_map deduped="与本会话此前送达的版本相同，仍然有效，不再重复"/>\n'
    '<evolving_profile_memories>候选 <i>1</i></evolving_profile_memories>\n'
    '<evolving_profile_memory_route check_id="810d3cb907d344aea32835a98b2d400c">护栏</evolving_profile_memory_route>\n')


class RolloutSelfPollution(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.home = Path(os.path.realpath(self.t.name))

    def tearDown(self):
        self.t.cleanup()

    def read(self, rows):
        p = self.home / "t.jsonl"
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        return dr.read_messages(str(p))

    def test_dedup_markers_and_pairs_are_stripped_in_front_of_the_users_words(self):
        for wrapper in ("{}", "<system-reminder>\n{}</system-reminder>\n"):
            with self.subTest(wrapper=wrapper):
                text = wrapper.replace("{}", NEW_BLOCKS) + "继续做 U 工作流"
                msgs = self.read([{"type": "user", "message": {"role": "user", "content": text}, "timestamp": "2026-12-17T01:00:00Z"},
                                  {"type": "assistant", "message": {"role": "assistant", "content": "好"}, "timestamp": "2026-12-17T01:00:05Z"}])
                self.assertEqual([(r, t) for r, t, _ in msgs], [("user", "继续做 U 工作流"), ("assistant", "好")])

    def test_injection_alone_in_an_entry_leaves_nothing(self):
        self.assertEqual(self.read([{"type": "user", "message": {"role": "user", "content": NEW_BLOCKS}}]), [])

    def test_hook_attachment_entries_are_ignored(self):
        rows = [{"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [NEW_BLOCKS]}},
                {"type": "user", "message": {"role": "user", "content": "你好"}}]
        self.assertEqual([(r, t) for r, t, _ in self.read(rows)], [("user", "你好")])

    def test_text_without_injection_is_untouched(self):
        text = "用 <b>加粗</b> 和 <ep_foo> 这个词怎么写"           # 不在开头，不是 EP 的块
        self.assertEqual(dr._strip_leading_host_blocks(text), text)

    def test_self_closing_marker_is_not_greedy_across_later_blocks(self):
        text = '<evolving_profile_navigation_map deduped="x"/>用户的话 <evolving_profile_navigation_map>后面的</evolving_profile_navigation_map>'
        self.assertTrue(dr._strip_leading_host_blocks(text).startswith("用户的话"))

    def test_bridge_bank_capture_shares_the_same_parser(self):
        p = self.home / "t.jsonl"
        p.write_text(json.dumps({"type": "user", "timestamp": "2026-12-01T10:00:00.000Z", "message": {"role": "user", "content": NEW_BLOCKS + "继续"}}, ensure_ascii=False) + "\n")
        hb.TRANSCRIPTS = self.home / "transcripts"
        target, n, state = hb.normalize_transcript(str(p), "sid-1")
        lines = [json.loads(l) for l in Path(target).read_text().splitlines()]
        self.assertEqual(lines, [{"role": "user", "content": "继续", "timestamp": "2026-12-01T10:00:00.000Z"}])


if __name__ == "__main__":
    unittest.main()
