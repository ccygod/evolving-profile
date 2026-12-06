import json, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import desktop_rollout as dr


def blob(content):
    return {"type": "api-request-blob", "sessionId": "s", "hash": "0" * 64, "message": {"role": "user", "content": content}}


class ToolResultReplayTest(unittest.TestCase):
    def read(self, *rows):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.jsonl"
            p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
            return [(role, text) for role, text, _ in dr.read_messages(str(p))]

    def test_host_text_beside_a_tool_result_is_not_a_user_turn(self):
        got = self.read(
            {"type": "user", "message": {"role": "user", "content": "帮我连上工具"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "好的"}]}},
            blob([{"type": "tool_result", "tool_use_id": "t1", "content": "x"}, {"type": "text", "text": "Tool loaded."}]),
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "已连接"}]}})
        self.assertEqual(got, [("user", "帮我连上工具"), ("assistant", "好的"), ("assistant", "已连接")])

    def test_human_words_survive_through_their_own_user_entry(self):
        got = self.read(
            {"type": "user", "message": {"role": "user", "content": "继续"}},
            blob([{"type": "tool_result", "tool_use_id": "t1", "content": "x"}, {"type": "text", "text": "继续"}]))
        self.assertEqual(got, [("user", "继续")])

    def test_blob_without_tool_result_and_plain_user_entries_are_unchanged(self):
        got = self.read(blob([{"type": "text", "text": "普通请求"}]),
                        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "y"},
                                                                                {"type": "text", "text": "用户插话"}]}})
        self.assertEqual(got, [("user", "普通请求"), ("user", "用户插话")])


if __name__ == "__main__":
    unittest.main()
