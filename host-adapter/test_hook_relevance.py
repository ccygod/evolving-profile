"""钩子注入与主动检索共用相关度函数；零重合候选降级标注（不丢弃）。夹具全部虚构。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import recall
from lib import recall_relevance as rr
from lib.recall_delivery import demoted_preview


def item(text, ident, source="batch"):
    return {"id": ident, "text": text, "type": "world", "metadata": {"source": source}}


RELATED = item("[交付产物 · PNG] 03_Demo2_加载控制台.png | 路径: /x/demos/", "r1")
UNRELATED = item("[交付产物 · SQL] migrate_supersession.sql | 路径: /x/api/", "u1")
AUTH = item("用户偏好简洁回答", "authority:a1", source="deterministic-authority")


class SubTokenTests(unittest.TestCase):
    def test_compound_identifier_matches_its_parts(self):
        self.assertIn("demo", rr._terms("03_demo2_加载控制台.png"))
        self.assertIn("gemini", rr._terms("认知科学_gemini_deep_research.md"))
        self.assertTrue({"demo"} & rr._terms("demo2呢"))

    def test_switch_off_keeps_whole_token_only(self):
        with patch.dict(os.environ, {rr.SUBTOKEN_ENV: "0"}):
            self.assertNotIn("gemini", rr._terms("认知科学_gemini_deep_research.md"))


class SharedRelevanceTests(unittest.TestCase):
    def test_same_function_as_active_retrieval(self):
        record = {"text": RELATED["text"]}
        shared = rr.shared_relevance("demo2呢", record)
        direct = rr.classify_candidate("demo2呢", record)
        self.assertEqual((shared["level"], shared["score"]), (direct["level"], direct["score"]))
        self.assertFalse(shared["zero_overlap"])

    def test_zero_overlap_needs_both_classifier_and_lexical(self):
        self.assertTrue(rr.shared_relevance("全部执行", {"text": UNRELATED["text"]})["zero_overlap"])
        # 分类器判无关但词面有共同锚点（demo vs Demo 2）：不算零重合
        self.assertFalse(rr.shared_relevance("demo先不用做", {"text": "Demo 2 只剩三维实验室"})["zero_overlap"])

    def test_percent_encoded_paths_are_decoded_for_lexical_match(self):
        text = "[交付产物 · PPTX] %E5%A4%A9%E6%B4%A5%E8%B4%A2%E7%BB%8F%E5%A4%A7%E5%AD%A6.pptx"
        self.assertTrue(rr.lexical_overlap("天津财经大学", text))


class AnnotateTests(unittest.TestCase):
    def run_annotate(self, mode, results, evidence=None, query="demo2呢"):
        with patch.dict(os.environ, {rr.HOOK_RELEVANCE_ENV: mode}):
            return recall.annotate_hook_relevance(query, results, evidence or [])

    def test_demote_marks_numbers_and_orders_last_without_dropping(self):
        out, ev, summary = self.run_annotate("demote", [UNRELATED, RELATED, AUTH])
        self.assertEqual(len(out), 3)
        self.assertEqual(out[-1]["id"], "u1")
        self.assertIn("弱关联1", out[-1]["text"])
        self.assertLess(len(out[-1]["text"]), len(UNRELATED["text"]) + 40)
        rel = out[-1]["metadata"]["_ccy_relevance"]
        self.assertTrue(rel["demoted"] and rel["zero_overlap"] and rel["original_chars"] == len(UNRELATED["text"]))
        self.assertEqual(summary["demoted"], 1)
        self.assertEqual(summary["candidates"], 2)  # 权威快照不参与
        self.assertNotIn("_ccy_relevance", AUTH["metadata"])

    def test_related_candidate_keeps_text_and_gets_relevance_record(self):
        out, _, _ = self.run_annotate("demote", [RELATED])
        self.assertEqual(out[0]["text"], RELATED["text"])
        rel = out[0]["metadata"]["_ccy_relevance"]
        self.assertEqual(rel["level"], "strong")
        self.assertEqual(rel["confidence"], "high")
        self.assertFalse(rel.get("demoted"))

    def test_annotate_mode_labels_but_never_changes_text(self):
        out, _, summary = self.run_annotate("annotate", [UNRELATED, RELATED])
        self.assertEqual([i["text"] for i in out], [UNRELATED["text"], RELATED["text"]])
        self.assertTrue(out[0]["metadata"]["_ccy_relevance"]["zero_overlap"])
        self.assertEqual(summary["demoted"], 0)

    def test_demote_all_demotes_classifier_unrelated_even_with_lexical_overlap(self):
        shared = item("智能体", "d1")
        out, _, summary = self.run_annotate("demote_all", [shared], query="智能体")
        self.assertEqual(summary["demoted"], 1)
        out, _, summary = self.run_annotate("demote", [shared], query="智能体")
        self.assertEqual(summary["demoted"], 0)

    def test_off_returns_input_unchanged(self):
        results = [UNRELATED, RELATED]
        out, _, summary = self.run_annotate("off", results)
        self.assertEqual(out, results)
        self.assertNotIn("_ccy_relevance", UNRELATED["metadata"])
        self.assertEqual(summary["mode"], "off")

    def test_input_items_are_not_mutated(self):
        before = dict(UNRELATED)
        self.run_annotate("demote", [UNRELATED])
        self.assertEqual(UNRELATED, before)

    def test_receipt_item_carries_relevance(self):
        out, _, _ = self.run_annotate("demote", [UNRELATED])
        receipt = recall.feedback_item(out[0])
        self.assertTrue(receipt["relevance"]["demoted"])
        self.assertEqual(receipt["relevance"]["confidence"], "low")

    def test_empty_query_skips(self):
        out, _, summary = self.run_annotate("demote", [UNRELATED], query="")
        self.assertEqual(out[0]["text"], UNRELATED["text"])
        self.assertEqual(summary["candidates"], 0)

    def test_demoted_preview_is_short_and_numbered(self):
        text = demoted_preview("字" * 500, 3)
        self.assertIn("弱关联3", text)
        self.assertLess(len(text), 90)


if __name__ == "__main__":
    unittest.main()


class PacketFullPromptTests(unittest.TestCase):
    REPORT = '<agent-message from="x1"> [Subagent hand-back] ' + "报告正文" * 800 + " </agent-message>"

    def test_quoted_report_is_not_echoed(self):
        out = recall.bounded_packet_full_prompt(self.REPORT)
        self.assertLess(len(out), 120)
        self.assertIn("agent-message", out)
        self.assertNotIn("报告正文", out)

    def test_long_plain_prompt_is_hard_capped(self):
        out = recall.bounded_packet_full_prompt("字" * 5000)
        self.assertLessEqual(len(out), recall.PACKET_FULL_PROMPT_MAX + 1)
        self.assertTrue(out.endswith("…"))

    def test_short_prompt_unchanged_and_user_words_kept_beside_report(self):
        self.assertEqual(recall.bounded_packet_full_prompt("你好"), "你好")
        out = recall.bounded_packet_full_prompt(self.REPORT + " 虚构项目的金额是多少？")
        self.assertEqual(out, "虚构项目的金额是多少？")


class FoldSameTextTests(unittest.TestCase):
    def rows(self):
        return [
            {"id": "a", "text": "同一句话 内容", "confidence": "low", "_rank": 0},
            {"id": "b", "text": "同一句话  内容", "confidence": "high", "_rank": 3},
            {"id": "c", "text": "不同", "confidence": "low", "_rank": 1},
            {"id": "d", "text": "同一句话内容", "confidence": "low", "_rank": 2},
        ]

    def test_keeps_highest_confidence_and_lists_copies(self):
        from lib.recall_delivery import fold_same_text
        kept, folded = fold_same_text(self.rows())
        self.assertEqual([r["id"] for r in kept], ["b", "c"])
        self.assertEqual(kept[0]["same_text_count"], 2)
        self.assertEqual(sorted(kept[0]["same_text_ids"]), ["a", "d"])
        self.assertEqual(sorted(folded), ["a", "d"])

    def test_id_list_capped_but_count_total(self):
        from lib.recall_delivery import fold_same_text
        rows = [{"id": str(i), "text": "x", "confidence": "low", "_rank": i} for i in range(9)]
        kept, _ = fold_same_text(rows)
        self.assertEqual(kept[0]["same_text_count"], 8)
        self.assertEqual(len(kept[0]["same_text_ids"]), 5)

    def test_switch_off_keeps_first_only(self):
        from lib.recall_delivery import dedupe_verbatim
        with patch.dict(os.environ, {"EVOLVING_PROFILE_FOLD_SAME_TEXT": "0"}):
            kept, _ = dedupe_verbatim(self.rows())
        self.assertEqual([r["id"] for r in kept], ["a", "c"])
        self.assertNotIn("same_text_count", kept[0])

    def test_no_text_never_folded_and_input_unmodified(self):
        from lib.recall_delivery import fold_same_text
        rows = [{"id": "1", "text": ""}, {"id": "2", "text": ""}]
        self.assertEqual(len(fold_same_text(rows)[0]), 2)
        src = self.rows(); fold_same_text(src)
        self.assertNotIn("same_text_count", src[0])


class SameTextReachesTheModelTests(unittest.TestCase):
    """复审 B4：折叠注释要到模型面前——紧凑投影保留字段，钩子注入把"另有 N 条同文"写进正文。"""

    def test_compact_projection_keeps_fold_fields(self):
        from lib.host_projection import _memory
        row = {"id": "b", "text": "同一句话", "same_text_count": 2, "same_text_ids": ["a", "d"], "_rank": 3}
        out = _memory(row)
        self.assertEqual(out["same_text_count"], 2)
        self.assertEqual(out["same_text_ids"], ["a", "d"])
        self.assertNotIn("same_text_count", _memory({"id": "c", "text": "不同"}))

    def test_hook_fold_renders_copy_note_in_text(self):
        from lib.recall_delivery import fold_same_text_for_hook
        kept, folded = fold_same_text_for_hook(FoldSameTextTests().rows())
        self.assertEqual(sorted(folded), ["a", "d"])
        self.assertTrue(kept[0]["text"].endswith("（另有 2 条同文：a、d）") or kept[0]["text"].endswith("（另有 2 条同文：d、a）"))
        self.assertEqual(kept[1]["text"], "不同")
        rows = [{"id": str(i), "text": "x", "confidence": "low", "_rank": i} for i in range(9)]
        kept, _ = fold_same_text_for_hook(rows)
        self.assertTrue(kept[0]["text"].startswith("x（另有 8 条同文：") and kept[0]["text"].endswith("等）"))

    def test_hook_uses_the_rendering_fold(self):
        src = (Path(__file__).resolve().parent / "recall.py").read_text(encoding="utf-8")
        self.assertIn("fold_same_text_for_hook as fold_same_text", src)
