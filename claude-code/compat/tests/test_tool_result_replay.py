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

    def test_api_replays_never_repeat_earlier_turns(self):
        # The host replays the conversation before every API call; its own entries are the record.
        said = {"type": "user", "message": {"role": "user", "content": "连接这个mcp吧"}}
        reply = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "端口上没有程序在监听"}]}}
        replay_user = blob([{"type": "text", "text": "连接这个mcp吧"}])
        replay_assistant = {**blob([{"type": "text", "text": "端口上没有程序在监听"}]), "message": {"role": "assistant", "content": [{"type": "text", "text": "端口上没有程序在监听"}]}}
        got = self.read(said, reply, replay_user, replay_assistant,
                        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "y"},
                                                                                {"type": "text", "text": "用户插话"}]}})
        self.assertEqual(got, [("user", "连接这个mcp吧"), ("assistant", "端口上没有程序在监听"), ("user", "用户插话")])

    def test_words_after_a_leading_host_reminder_are_kept(self):
        reminder = {"type": "text", "text": "<system-reminder>\nLinked sessions now: wp-1 (idle)\n</system-reminder>"}
        got = self.read(
            {"type": "user", "message": {"role": "user", "content": [reminder, {"type": "text", "text": "继续"}]}},
            {"type": "user", "message": {"role": "user", "content": "<system-reminder>x</system-reminder>\n<system-reminder>y</system-reminder>\n同意停止"}})
        self.assertEqual(got, [("user", "继续"), ("user", "同意停止")])

    def test_reminder_only_entries_events_and_blob_replays_stay_out(self):
        got = self.read(
            {"type": "user", "message": {"role": "user", "content": "<system-reminder>only context</system-reminder>"}},
            {"type": "user", "message": {"role": "user", "content": "<system-reminder>c</system-reminder>\n<side-sessions-event>done</side-sessions-event>"}},
            blob([{"type": "text", "text": "<system-reminder>c</system-reminder>"}, {"type": "text", "text": "继续"}]))
        self.assertEqual(got, [])


    def test_message_typed_while_the_assistant_works_is_a_user_turn(self):
        def queued(text):
            return {"type": "attachment", "timestamp": "2026-11-16T01:56:14Z", "attachment": {"type": "queued_command",
                    "prompt": [{"type": "text", "text": "<system-reminder>linked sessions</system-reminder>\n" + text}]}}
        got = self.read(
            {"type": "user", "message": {"role": "user", "content": "跑测试"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "开始"}]}},
            queued("全部换成 haiku 继续跑吧"),
            blob([{"type": "tool_result", "tool_use_id": "t1", "content": "x"},
                  {"type": "text", "text": "The user sent a new message while you were working:\n全部换成 haiku 继续跑吧"}]),
            queued("<task-notification>\n<task-id>b1</task-id>\n</task-notification>"))
        self.assertEqual(got, [("user", "跑测试"), ("assistant", "开始"), ("user", "全部换成 haiku 继续跑吧")])


    def test_subagent_hand_back_behind_a_reminder_is_not_the_person(self):
        got = self.read({"type": "user", "message": {"role": "user", "content":
            "<system-reminder>x</system-reminder>\n<agent-message from=\"a1\">\n[Subagent hand-back] done\n</agent-message>"}})
        self.assertEqual([role for role, _ in got], ["assistant"])
        queued = self.read({"type": "attachment", "attachment": {"type": "queued_command", "prompt":
            "<agent-message from=\"a2\">\n[Subagent hand-back] report\n</agent-message>"}})
        self.assertEqual([role for role, _ in queued], ["assistant"])
        monitor = self.read({"type": "user", "message": {"role": "user", "content":
            "<task-notification>\n<task-id>b1</task-id>\n<summary>Monitor event</summary>\n<event>20%</event>\n</task-notification>"}})
        self.assertEqual([role for role, _ in monitor], ["assistant"])



if __name__ == "__main__":
    unittest.main()
