"""压缩续接摘要不当用户原话；剥离走共享模块（含围栏保护），取不到共享模块时内置实现兜底。数据全为虚构。"""
import json, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import desktop_rollout as dr

SUMMARY = ("This session is being continued from a previous conversation that ran out of context. "
           "The summary below covers the earlier part of the conversation.\n\n1. 虚构的回顾内容")
PAIR = '<ep_prompt_binding check_id="0123456789abcdef0123456789abcdef">x</ep_prompt_binding>'


class CompactSummaryTest(unittest.TestCase):
    def read(self, *rows):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.jsonl"
            p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
            return [(role, text) for role, text, _ in dr.read_messages(str(p))]

    def user(self, text, **extra):
        return {"type": "user", "message": {"role": "user", "content": text}, **extra}

    BOUNDARY = {"type": "system", "subtype": "compact_boundary"}

    def test_summary_by_prefix_next_to_a_compact_boundary_is_not_a_user_turn(self):
        got = self.read(self.user("第一个问题"), self.BOUNDARY, self.user(SUMMARY),
                        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "继续处理"}]}},
                        self.user("第二个问题"))
        self.assertEqual(got, [("user", "第一个问题"), ("assistant", "继续处理"), ("user", "第二个问题")])
        self.assertEqual(dr.read_messages.compact_summaries_skipped, 1)

    def test_prefix_without_flag_and_without_boundary_is_kept_with_a_warning(self):
        """A6：用户手动粘贴续接摘要并接着写新要求，不能整条被跳过。"""
        text = SUMMARY + "\n\n另外请帮我检查第三节。"
        got = self.read(self.user("第一个问题"), self.user(text))
        self.assertEqual(got, [("user", "第一个问题"), ("user", text)])
        self.assertEqual(dr.read_messages.compact_summaries_skipped, 0)
        self.assertIn(dr.COMPACT_PREFIX_KEPT_EVENT, [w["event"] for w in dr.read_messages.warnings])

    def test_explicit_false_flag_is_trusted_even_with_the_prefix(self):
        got = self.read(self.BOUNDARY, self.user(SUMMARY, isCompactSummary=False))
        self.assertEqual([r for r, _ in got], ["user"])

    def test_boundary_adjacency_ends_at_the_next_entry(self):
        got = self.read(self.BOUNDARY, self.user("真实问题"), self.user(SUMMARY))
        self.assertEqual([t for _, t in got], ["真实问题", SUMMARY])

    def test_summary_by_host_flag_is_skipped_too(self):
        got = self.read(self.user("某个提示不以固定前缀开头", isCompactSummary=True), self.user("真实问题"))
        self.assertEqual(got, [("user", "真实问题")])

    def test_summary_behind_a_leading_reminder_is_still_skipped(self):
        got = self.read(self.BOUNDARY, self.user("<system-reminder>\n提醒\n</system-reminder>\n" + SUMMARY), self.user("真实问题"))
        self.assertEqual(got, [("user", "真实问题")])

    def test_user_text_that_merely_mentions_the_phrase_is_kept(self):
        text = "请检查这句话：This session is being continued from a previous conversation 是不是宿主生成的"
        self.assertEqual(self.read(self.user(text)), [("user", text)])

    def test_counter_resets_per_read(self):
        self.read(self.user(SUMMARY, isCompactSummary=True))
        self.assertEqual(dr.read_messages.compact_summaries_skipped, 1)
        self.read(self.user("普通"))
        self.assertEqual(dr.read_messages.compact_summaries_skipped, 0)


class SharedStripTest(unittest.TestCase):
    def test_shared_module_is_loaded_from_the_source_tree(self):
        self.assertIsNotNone(dr._SHARED_STRIP)

    def test_fenced_quote_is_kept(self):
        text = f"贴一段样例：\n```xml\n{PAIR}\n```\n请帮忙看看"
        self.assertIn(PAIR, dr._strip_host_blocks_anywhere(text))

    def test_no_second_copy_of_the_patterns_when_shared_module_missing(self):
        saved = dr._SHARED_STRIP
        dr._SHARED_STRIP = None
        try:
            # C8：不再有内置兜底正则；共享模块缺失时不剥
            self.assertEqual(dr._strip_host_blocks_anywhere(f"{PAIR}\n原话"), f"{PAIR}\n原话")
            self.assertEqual(dr._strip_leading_host_blocks(f"{PAIR}\n原话"), f"{PAIR}\n原话")
            self.assertFalse(hasattr(dr, "_ANY_BLOCK") or hasattr(dr, "LEADING_HOST_BLOCK"))
        finally:
            dr._SHARED_STRIP = saved

    def test_loader_returns_none_when_no_candidate_exists(self):
        import unittest.mock as m
        with m.patch.object(Path, "is_file", return_value=False):
            self.assertIsNone(dr._load_shared_strip())


if __name__ == "__main__":
    unittest.main()
