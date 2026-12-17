"""转换器导入失败时桥接的降级路径：跳过压缩续接摘要，并留下可检索的告警（不含原文）。数据全为虚构。"""
import json, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "host-adapter"))
import hook_bridge_desktop as hb

SUMMARY = ("This session is being continued from a previous conversation that ran out of context.\n\n"
           "1. 虚构的回顾内容")


BOUNDARY = {"type": "system", "subtype": "compact_boundary"}


def user(text, **extra):
    return {"type": "user", "message": {"role": "user", "content": text}, **extra}


class FallbackPath(unittest.TestCase):
    def run_bridge(self, rows, break_converter=True):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            src = d / "t.jsonl"
            src.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
            log = d / "hook.log"
            patches = [mock.patch.object(hb, "TRANSCRIPTS", d / "tr"), mock.patch.object(hb, "LOG", log)]
            if break_converter:
                import desktop_rollout
                patches.append(mock.patch.object(desktop_rollout, "read_messages", side_effect=RuntimeError("boom 秘密原文")))
            for p in patches:
                p.start()
            try:
                target, n, state = hb.normalize_transcript(str(src), "sid-fallback-1")
            finally:
                for p in patches:
                    p.stop()
            recs = [json.loads(l) for l in Path(target).read_text(encoding="utf-8").splitlines()]
            events = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
            return recs, events

    def test_summary_by_prefix_is_skipped(self):
        recs, _ = self.run_bridge([user("第一个问题"), BOUNDARY, user(SUMMARY), user("第二个问题")])
        self.assertEqual([r["content"] for r in recs], ["第一个问题", "第二个问题"])

    def test_summary_by_host_flag_is_skipped(self):
        recs, _ = self.run_bridge([user("没有固定开头的摘要", isCompactSummary=True), user("真实问题")])
        self.assertEqual([r["content"] for r in recs], ["真实问题"])

    def test_prefix_without_flag_or_boundary_is_kept_and_logged(self):
        text = SUMMARY + "\n\n再加一个新要求"
        recs, events = self.run_bridge([user(text)])
        self.assertEqual([r["content"] for r in recs], [text])
        self.assertIn("desktop_compact_prefix_without_flag_kept", [e["event"] for e in events])

    def test_user_text_mentioning_the_phrase_is_kept(self):
        text = "请检查：This session is being continued from a previous conversation 是什么"
        recs, _ = self.run_bridge([user(text)])
        self.assertEqual([r["content"] for r in recs], [text])

    def test_assistant_text_is_never_dropped_by_the_summary_rule(self):
        row = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": SUMMARY}]}}
        recs, _ = self.run_bridge([row])
        self.assertEqual(len(recs), 1)

    def test_fallback_leaves_a_searchable_warning_without_text(self):
        _, events = self.run_bridge([BOUNDARY, user(SUMMARY), user("问题")])
        names = [e["event"] for e in events]
        self.assertIn("desktop_converter_fallback", names)
        self.assertIn("desktop_fallback_compact_summary_skipped", names)
        raw = json.dumps(events, ensure_ascii=False)
        self.assertNotIn("秘密原文", raw)
        self.assertNotIn("虚构的回顾", raw)
        self.assertEqual(next(e for e in events if e["event"] == "desktop_converter_fallback")["error"], "RuntimeError")

    def test_normal_path_logs_no_fallback_warning(self):
        recs, events = self.run_bridge([user("问题"), BOUNDARY, user(SUMMARY)], break_converter=False)
        self.assertEqual([r["content"] for r in recs], ["问题"])
        self.assertEqual([e for e in events if "fallback" in e["event"]], [])


if __name__ == "__main__":
    unittest.main()
