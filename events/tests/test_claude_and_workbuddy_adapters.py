import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from adapters import claude_native, workbuddy  # noqa: E402


def test_claude_native_skips_meta_sidechain_and_empty_user_text(tmp_path):
    p = tmp_path / "cc.jsonl"
    rows = [
        {"type": "user", "sessionId": "s1", "uuid": "u0", "isMeta": True, "message": {"role": "user", "content": "meta prompt"}},
        {"type": "user", "sessionId": "s1", "uuid": "u1", "isSidechain": True, "message": {"role": "user", "content": "subagent"}},
        {"type": "user", "sessionId": "s1", "uuid": "u2", "message": {"role": "user", "content": "   "}},
        {"type": "user", "sessionId": "s1", "uuid": "u3", "message": {"role": "user", "content": "real question"}},
        {"type": "assistant", "sessionId": "s1", "uuid": "a1", "message": {"role": "assistant", "content": [{"type": "text", "text": "real answer"}]}},
    ]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    stats = {}
    events = list(claude_native.parse(str(p), stats=stats))
    assert [e["event_type"] for e in events] == ["user_message", "assistant_message"]
    assert events[0]["body"] == "real question"
    assert stats["ignored"].get("claude/meta_or_sidechain") == 2
    assert stats["ignored"].get("claude/empty_user_text") == 1


def test_workbuddy_skips_transcript_without_real_user_message(tmp_path):
    p = tmp_path / "wb-empty.jsonl"
    rows = [
        {"type": "message", "role": "user", "content": "<system-reminder>system only</system-reminder>"},
        {"type": "message", "role": "assistant", "content": "assistant only"},
    ]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    stats = {}
    events = list(workbuddy.parse(str(p), stats=stats))
    assert events == []
    assert stats["ignored"].get("workbuddy/no_user_message") == 1


def test_workbuddy_drops_host_recaps_and_unwraps_user_query(tmp_path):
    p = tmp_path / "wb-recap.jsonl"
    rows = [
        {"type": "message", "role": "user", "id": "u1", "timestamp": 1, "content": [{"type": "input_text", "text": "<user_query>\n把端口改成 8443\n</user_query>"}]},
        {"type": "message", "role": "assistant", "id": "a1", "timestamp": 2, "content": [{"type": "output_text", "text": "已改。"}]},
        {"type": "message", "role": "user", "id": "u2", "timestamp": 3, "content": [{"type": "input_text", "text": "<cb_summary> Summary of the conversation so far ... <previous_assistant_message>已改。</previous_assistant_message> </cb_summary>"}]},
        {"type": "message", "role": "user", "id": "u3", "timestamp": 4, "content": [{"type": "input_text", "text": "<task-notification><status>completed</status></task-notification>"}]},
    ]
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")
    stats = {}
    events = list(workbuddy.parse(str(p), stats=stats))
    users = [e["body"] for e in events if e["event_type"] == "user_message"]
    assert users == ["把端口改成 8443"]
    assert stats["ignored"]["workbuddy/host_injected/cb_summary"] == 1
    assert stats["ignored"]["workbuddy/host_injected/task-notification"] == 1


def test_workbuddy_session_of_only_recaps_has_no_real_user_message(tmp_path):
    p = tmp_path / "wb-only-recap.jsonl"
    p.write_text(json.dumps({"type": "message", "role": "user", "id": "u", "timestamp": 1,
                             "content": "<conversation_history_summary>x</conversation_history_summary>"}) + "\n")
    stats = {}
    assert list(workbuddy.parse(str(p), stats=stats)) == []
    assert stats["ignored"]["workbuddy/no_user_message"] == 1
