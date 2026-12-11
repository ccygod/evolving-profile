"""Unit tests for the Antigravity native transcript adapter."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from adapters import antigravity  # noqa: E402


def test_parse_antigravity_transcript(tmp_path):
    log_dir = tmp_path / "brain" / "11111111-2222-3333-4444-555555555555" / ".system_generated" / "logs"
    log_dir.mkdir(parents=True)
    transcript = log_dir / "transcript.jsonl"
    rows = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
         "created_at": "2026-11-18T10:00:00Z", "content": "检查 EP 系统"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": "2026-11-18T10:00:01Z",
         "tool_calls": [{"id": "c1", "name": "read_file", "arguments": {"Path": "/tmp/a.py"}}]},
        {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
         "created_at": "2026-11-18T10:00:02Z", "content": "file content"},
        {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": "2026-11-18T10:00:03Z", "content": "已完成检查。"},
        {"step_index": 4, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
         "created_at": "2026-11-18T10:00:04Z", "content": "hook"},
    ]
    transcript.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

    stats = {}
    events = list(antigravity.parse(str(transcript), stats=stats))
    assert [e["event_type"] for e in events] == ["user_message", "tool_call", "tool_result", "assistant_message"]
    assert all(e["host"] == "antigravity" for e in events)
    assert all(e["session_id"] == "11111111-2222-3333-4444-555555555555" for e in events)
    assert events[0]["body"] == "检查 EP 系统"
    assert events[1]["tool"]["name"] == "read_file"
    assert events[2]["tool"]["ok"] is True
    assert events[3]["body"] == "已完成检查。"
    assert stats["unmapped"] == {}
    assert stats["ignored"].get("antigravity/system_message") == 1


def test_skip_antigravity_subagent_without_user_input(tmp_path):
    log_dir = tmp_path / "brain" / "078860f8-f017-47ce-8fad-15939047aee7" / ".system_generated" / "logs"
    log_dir.mkdir(parents=True)
    transcript = log_dir / "transcript.jsonl"
    rows = [
        {"step_index": 0, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE",
         "created_at": "2026-11-29T06:51:15Z", "content": "Subagent system prompt"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": "2026-11-29T06:51:16Z",
         "tool_calls": [{"id": "c1", "name": "read_file", "arguments": {"Path": "/tmp/a.py"}}],
         "content": "Subagent intermediate thought"},
    ]
    transcript.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

    stats = {}
    events = list(antigravity.parse(str(transcript), stats=stats))
    assert events == []
    assert stats["ignored"].get("antigravity/subagent_no_user_input") == 1


def test_system_error_messages_are_ignored(tmp_path):
    import json
    from adapters import antigravity
    d = tmp_path / "brain" / "s1" / ".system_generated" / "logs"
    d.mkdir(parents=True)
    f = d / "transcript.jsonl"
    rows = [{"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "content": "<USER_REQUEST>hi</USER_REQUEST>", "created_at": "2026-12-09T12:00:00Z"},
            {"step_index": 2, "source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "DONE",
             "error": "API error (attempt 1): timeout", "created_at": "2026-12-09T12:01:00Z"}]
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    st = {}
    list(antigravity.parse(str(f), stats=st))
    assert st["unmapped"] == {}
    assert st["ignored"].get("antigravity/system_error") == 1
