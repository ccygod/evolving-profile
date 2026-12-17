"""任务恢复检查点只展开主会话自己的操作：子智能体的工具调用带着父会话的 session_id，
靠钩子输入里的 agent_id / agent_type 区分，写入时打标，生成检查点时只计数不展开。"""
import pytest

from lib import midtask

SID = "fake-parent-session"


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("HINDSIGHT_MIDTASK_STATE_DIR", str(tmp_path))
    monkeypatch.delenv(midtask.INCLUDE_SUBAGENT_EVENTS_ENV, raising=False)


def _edit(path, agent=None, agent_type="general-purpose"):
    payload = {"session_id": SID, "tool_name": "Write", "tool_input": {"file_path": path}, "tool_response": {}}
    if agent:
        payload.update(agent_id=agent, agent_type=agent_type)
    assert midtask.record_tool_event(payload)["recorded"]


def test_subagent_events_are_tagged_and_not_expanded():
    _edit("/work/main_note.py")
    _edit("/work/sub_a.py", agent="a1")
    _edit("/work/sub_b.py", agent="b2", agent_type="Explore")
    events = midtask._load_journal(SID)["events"]
    assert "agent_id" not in events[0]
    assert events[1]["agent_id"] == "a1" and events[2]["agent_type"] == "Explore"
    text = midtask.render_checkpoint(SID, "/work")
    assert "main_note.py" in text
    assert "sub_a.py" not in text and "sub_b.py" not in text
    assert "另有 2 条来自 2 个子智能体（Explore、general-purpose）的操作，未展开" in text


def test_switch_restores_full_listing(monkeypatch):
    _edit("/work/main_note.py")
    _edit("/work/sub_a.py", agent="a1")
    monkeypatch.setenv(midtask.INCLUDE_SUBAGENT_EVENTS_ENV, "1")
    text = midtask.journal_text(SID)
    assert "sub_a.py" in text and "另有" not in text


def test_main_session_only_journal_is_unchanged():
    _edit("/work/main_note.py")
    text = midtask.journal_text(SID)
    assert "另有" not in text and text.count("\n- ") == 1


def test_subagent_flood_does_not_evict_main_events():
    _edit("/work/main_note.py")
    for i in range(midtask.MAX_EVENTS + 20):
        _edit(f"/work/sub_{i}.py", agent="a1")
    events = midtask._load_journal(SID)["events"]
    assert len(events) == midtask.MAX_EVENTS
    assert any(not e.get("agent_id") for e in events)
    assert "main_note.py" in midtask.journal_text(SID)
