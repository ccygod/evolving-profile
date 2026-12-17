"""桥接层说明书去重标记：压缩删掉标记后，下一次整段送达要把标记写回来；与适配器账本的兜底重送不打架。夹具虚构。"""
import json, os, sys, tempfile, unittest, uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "host-adapter"))
import hook_bridge_desktop as hb

FULL = '<evolving_profile_memory_use_instruction version="v1" sha256="%s" host="x">' + "长" * 3000 + '</evolving_profile_memory_use_instruction>'
ADAPTER_MARK = '<evolving_profile_memory_use_instruction version="v1" sha256="aaa" deduped="与本会话此前送达的版本相同，仍然有效，不再重复"/>'


def ctx(sha="aaa", body=None):
    return '<ep_prompt_binding check_id="1">k</ep_prompt_binding>\n' + (body or FULL % sha) + '\n<evolving_profile_memory_route>keep</evolving_profile_memory_route>'


class InstructionMarker(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.old_base = hb.BASE
        hb.BASE = Path(self.t.name)
        self.sid = "s-" + uuid.uuid4().hex[:8]
        os.environ.pop("EP_FULL_INSTRUCTION", None)

    def tearDown(self):
        hb.BASE = self.old_base
        self.t.cleanup()

    def marker(self):
        return hb._marker(self.sid)

    def test_marker_comes_back_after_compaction_without_session_start(self):
        hb.dedupe_instruction("session", self.sid, ctx())
        hb.forget_instruction_marker(self.sid)                       # PreCompact
        self.assertFalse(self.marker().exists())
        out, saved = hb.dedupe_instruction("recall", self.sid, ctx())  # 压缩后首轮：整段送达，原样放行并重写标记
        self.assertEqual((out, saved), (ctx(), 0))
        self.assertTrue(self.marker().exists())
        out, saved = hb.dedupe_instruction("recall", self.sid, ctx())  # 第二轮起换替身
        self.assertGreater(saved, 2500)
        self.assertNotIn("长", out)
        self.assertIn('sha256="aaa"', out)

    def test_adapter_one_line_mark_is_left_alone_and_does_not_write_marker(self):
        context = ctx(body=ADAPTER_MARK)
        self.assertEqual(hb.dedupe_instruction("recall", self.sid, context), (context, 0))
        self.assertFalse(self.marker().exists())

    def test_changed_version_is_passed_through_and_recorded(self):
        hb.dedupe_instruction("session", self.sid, ctx("aaa"))
        out, saved = hb.dedupe_instruction("recall", self.sid, ctx("bbb"))
        self.assertEqual(saved, 0)
        self.assertIn("长", out)
        out, saved = hb.dedupe_instruction("recall", self.sid, ctx("bbb"))
        self.assertGreater(saved, 2500)

    def test_periodic_redelivery_matches_adapter_ledger_interval(self):
        hb.dedupe_instruction("session", self.sid, ctx())
        results = [hb.dedupe_instruction("recall", self.sid, ctx())[1] for _ in range(hb.REDELIVER_AFTER_PROMPTS + 1)]
        self.assertTrue(all(r > 0 for r in results[:hb.REDELIVER_AFTER_PROMPTS - 1]))
        self.assertEqual(results[hb.REDELIVER_AFTER_PROMPTS - 1], 0)   # 第 12 轮整段放行
        self.assertGreater(results[-1], 0)                             # 之后又换回替身

    def test_legacy_timestamp_marker_still_stubs(self):
        self.marker().parent.mkdir(parents=True)
        self.marker().write_text("1760000000.0")
        out, saved = hb.dedupe_instruction("recall", self.sid, ctx())
        self.assertGreater(saved, 2500)

    def test_kill_switch(self):
        hb.dedupe_instruction("session", self.sid, ctx())
        os.environ["EP_FULL_INSTRUCTION"] = "1"
        try:
            self.assertEqual(hb.dedupe_instruction("recall", self.sid, ctx()), (ctx(), 0))
        finally:
            os.environ.pop("EP_FULL_INSTRUCTION", None)

    def test_other_events_without_full_block_untouched(self):
        hb.dedupe_instruction("session", self.sid, ctx())
        plain = "<x>no instruction</x>"
        self.assertEqual(hb.dedupe_instruction("pretool", self.sid, plain), (plain, 0))


class LayeredWithAdapterLedger(unittest.TestCase):
    """两层同时去重：适配器账本在前（出一行标记），桥接层在后；压缩后两层同一时刻（PreCompact）一起清零。"""

    def test_after_compaction_both_layers_resend_once_then_both_quiet(self):
        from lib import injection_layout as il
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            hb_old = hb.BASE
            hb.BASE = base / "bridge"
            sid = "layered-" + uuid.uuid4().hex[:6]
            try:
                def adapter_turn():
                    ledger = il.InjectionLedger(base / "ledger", sid, instruction_dedupe=True)
                    head, tail, _ = il.arrange(ctx(), ledger=ledger)
                    ledger.save()
                    return head + "\n" + tail

                def turn():
                    out = adapter_turn()
                    return hb.dedupe_instruction("recall", sid, out)[0]

                first = turn()
                self.assertIn("长", first)                       # 第 1 轮整段
                for _ in range(3):
                    self.assertNotIn("长", turn())                # 之后只剩一行
                il.reset(base / "ledger", sid)                    # PreCompact：适配器账本清零
                hb.forget_instruction_marker(sid)                 # PreCompact：桥接层标记清零
                self.assertIn("长", turn())                       # 压缩后首轮重送一次
                for _ in range(3):
                    self.assertNotIn("长", turn())                # 再往后两层都安静
            finally:
                hb.BASE = hb_old


if __name__ == "__main__":
    unittest.main()


class DesktopSessionModel(unittest.TestCase):
    """桌面端 UserPromptSubmit 不带 model：第一个提问时没有工具事件，也没有助手消息，只剩桌面端自己的会话记录可用。"""

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.root = Path(self.t.name) / "claude-code-sessions"
        d = self.root / "acct" / "proj"
        d.mkdir(parents=True)
        self.sid = "cli-" + uuid.uuid4().hex[:8]
        (d / "local_a.json").write_text(json.dumps({"cliSessionId": self.sid, "model": "claude-fable-5-2", "lastActivityAt": 5}))
        (d / "local_b.json").write_text(json.dumps({"cliSessionId": "other", "model": "claude-haiku-5-5", "lastActivityAt": 9}))
        (d / "local_c.json").write_text("not json")
        self.old_base, self.old_agent = hb.BASE, hb.AGENT
        hb.BASE = Path(self.t.name) / "base"
        hb.MODEL_DIR = hb.BASE / "session-model"
        os.environ[hb.DESKTOP_SESSIONS_ENV] = str(self.root)

    def tearDown(self):
        os.environ.pop(hb.DESKTOP_SESSIONS_ENV, None)
        hb.BASE, hb.AGENT = self.old_base, self.old_agent
        hb.MODEL_DIR = hb.BASE / "session-model"
        self.t.cleanup()

    def test_lookup_by_cli_session_id(self):
        self.assertEqual(hb.model_from_desktop_session(self.sid), "claude-fable-5-2")
        self.assertEqual(hb.model_from_desktop_session("missing"), "")

    def test_missing_directory_is_empty(self):
        self.assertEqual(hb.model_from_desktop_session(self.sid, root=Path(self.t.name) / "nope"), "")

    def test_first_prompt_without_cache_or_transcript_uses_desktop_record_then_caches(self):
        hb.AGENT = "claude-desktop"
        model, src = hb.session_model("recall", {"prompt": "你好", "transcript_path": ""}, self.sid)
        self.assertEqual((model, src), ("claude-fable-5-2", "desktop_session"))
        self.assertEqual(hb.session_model("recall", {"prompt": "再来"}, self.sid)[1], "session_cache")

    def test_other_hosts_do_not_read_the_desktop_record(self):
        hb.AGENT = "claude-code"
        self.assertEqual(hb.session_model("recall", {"prompt": "x", "transcript_path": ""}, self.sid), ("", "none"))

    def test_subagent_never_takes_the_session_model(self):
        hb.AGENT = "claude-desktop"
        self.assertEqual(hb.session_model("recall", {"agent_id": "sub"}, self.sid), ("", "subagent_no_model"))
