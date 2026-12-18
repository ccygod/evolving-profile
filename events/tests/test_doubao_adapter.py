"""Unit tests for the Doubao agent-mode adapter."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from adapters import doubao  # noqa: E402


def make_session(tmp_path, assignment, rows, conversation="38459535957201410", agent="m_0cwGPU7ArD6",
                 workspace=".doubao"):
    system = (tmp_path / "Default" / workspace / "agent_mode" / "workspace" / ".sessions" / conversation
              / "agents" / agent / "system")
    system.mkdir(parents=True)
    (system / "assignment.md").write_text(assignment, encoding="utf-8")
    trajectory = system / "trajectory.jsonl"
    trajectory.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return str(trajectory)


HEADER = "# Assignment\n- Agent ID: m_0cwGPU7ArD6\n- Role: main\n- Assigned by: user\n\n> append-only\n\n"


def test_first_request_from_assignment_and_later_ones_from_the_trajectory(tmp_path):
    path = make_session(tmp_path, HEADER
                        + "## [2026-12-10T01:53:02Z] 需求\n怎么清理本机里旧的拼音输入法\n\n---\n"
                        + "## [2026-12-10T01:58:00Z] 需求\n删掉了，谢谢\n\n---\n", [
                            {"role": "assistant", "content": "我先看一下输入法装在哪。",
                             "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Bash", "arguments": {}}}]},
                            {"role": "tool", "content": "WeType.app", "tool_call_id": "c1"},
                            {"role": "assistant", "content": "在 /Library/Input Methods 里删除 WeType.app 即可。"},
                            {"role": "user", "content": "删掉了，谢谢"},
                            {"role": "assistant", "content": "不客气。"}])
    events = list(doubao.parse(path))
    dialogue = [(e["role"], e["body"], e["occurred_at"]) for e in events if e["event_type"].endswith("_message")]
    assert dialogue == [
        ("user", "怎么清理本机里旧的拼音输入法", "2026-12-10T01:53:02Z"),
        ("assistant", "我先看一下输入法装在哪。", "2026-12-10T01:53:02Z"),
        ("assistant", "在 /Library/Input Methods 里删除 WeType.app 即可。", "2026-12-10T01:53:02Z"),
        ("user", "删掉了，谢谢", "2026-12-10T01:58:00Z"),
        ("assistant", "不客气。", "2026-12-10T01:58:00Z")]
    assert {e["session_id"] for e in events} == {"38459535957201410"} and {e["host"] for e in events} == {"doubao"}
    assert [e["event_type"] for e in events].count("tool_call") == 1
    assert len({e["native_key"] for e in events}) == len(events)


def test_requests_are_aligned_by_text_not_position(tmp_path):
    # The trajectory repeats the first request and holds a message typed mid-run with no 需求 block;
    # a later request exists only in assignment.md. Nothing is dropped and order is kept.
    path = make_session(tmp_path, HEADER
                        + "## [2026-12-04T10:00:00Z] 需求\n安装这个 skill\n"
                        + "## [2026-12-04T10:05:00Z] 需求\n继续啊\n"
                        + "## [2026-12-04T10:09:00Z] 需求\n可以，开工\n", [
                            {"role": "user", "content": "安装这个 skill"},
                            {"role": "assistant", "content": "开始安装。"},
                            {"role": "user", "content": "那你自己找能适配的环境吧"},
                            {"role": "assistant", "content": "好的。"},
                            {"role": "user", "content": "可以，开工"},
                            {"role": "assistant", "content": "开工。"}])
    users = [(e["body"], e["occurred_at"]) for e in doubao.parse(path) if e["role"] == "user"]
    assert users == [("安装这个 skill", "2026-12-04T10:00:00Z"),
                     ("那你自己找能适配的环境吧", "2026-12-04T10:00:00Z"),
                     ("继续啊", "2026-12-04T10:05:00Z"),
                     ("可以，开工", "2026-12-04T10:09:00Z")]


def test_a_subagent_is_skipped(tmp_path):
    path = make_session(tmp_path, "# Assignment\n- Role: worker\n- Assigned by: m_0cwGPU7ArD6\n\n"
                        "## [2026-12-10T01:53:02Z] 需求\n子任务\n", [{"role": "assistant", "content": "完成"}])
    stats = {}
    assert list(doubao.parse(path, stats=stats)) == []
    assert stats["ignored"] == {"doubao/subagent": 1}


def test_doubaowork_sessions_get_their_own_native_keys(tmp_path):
    path = make_session(tmp_path, HEADER + "## [2026-11-06T03:40:00Z] 需求\n你好\n",
                        [{"role": "assistant", "content": "你好！"}], workspace=".doubaowork")
    assert all(e["native_key"].startswith("doubaowork:") for e in doubao.parse(path))


def test_trae_stop_hook_keeps_the_final_answer(tmp_path):
    from adapters import trae
    raw = tmp_path / "trae" / "raw"
    raw.mkdir(parents=True)
    f = raw / "20261115.jsonl"
    f.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [
        {"ts": "2026-11-15T05:30:00-0800", "event": "recall", "raw": {"session_id": "6af9a3db", "prompt": "检查端口"}},
        {"ts": "2026-11-15T05:32:39-0800", "event": "retain",
         "raw": {"session_id": "6af9a3db", "last_assistant_message": "端口 12079 正常。"}}]) + "\n", encoding="utf-8")
    rows = [(e["event_type"], e["body"]) for e in trae.parse(str(f))]
    assert rows == [("user_message", "检查端口"), ("assistant_message", "端口 12079 正常。"), ("turn_end", None)]
