"""谁说的、是不是重复：三条链路共用的判断（样例全为虚构）。"""
import datetime as dt

import pytest

from lib import message_origin as mo

SID, OTHER = "aaaaaaaa-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000002"
REMINDER = "<system-reminder>\n虚构提醒\n</system-reminder>\n"


def claude(text, **entry):
    return mo.claude_user({"type": "user", "uuid": "u1", "sessionId": SID, **entry}, text, own_session=SID)


@pytest.mark.parametrize("text", ["继续", REMINDER + "继续", '<pasted_content id="1">\n口述的一段话\n</pasted_content>',
                                  "<div>这段 HTML 哪里错了</div>", "请解释 <task-notification> 这个标签", "# 需求\n一共三条",
                                  "Something went wrong while you were working on it, 你看看日志"])
def test_what_a_person_sends_stays_theirs(text):
    for entry in ({}, {"origin": {"kind": "human"}}):
        assert claude(text, **entry).by_person


def test_the_hosts_own_record_beats_the_shape_of_the_text():
    quoted = '<agent-message from="x">你看这条报告对不对</agent-message>'
    assert claude(quoted, origin={"kind": "human"}).by_person
    assert claude("帮我看看进度", origin={"kind": "peer", "from": "local_x"}).kind == mo.AGENT
    assert claude("请从断点继续", origin={"kind": "auto-continuation"}).kind == mo.HOST


@pytest.mark.parametrize("text, kind, reason", [
    ("<task-notification><task-id>1</task-id><status>completed</status></task-notification>", mo.AGENT, "task_notification"),
    ('<agent-message from="x">[Subagent hand-back]\n报告</agent-message>', mo.AGENT, "hand_back"),
    ("Background (from the session that started this one):\n背景\n\n任务", mo.AGENT, "spawn_prompt"),
    ("[Request interrupted by user for tool use]", mo.HOST, "interrupted_notice"),
    ("I hit my usage limit while you were working, but it has reset now. Please continue from where you left off.", mo.HOST, "resume_notice"),
    ("<command-name>/model</command-name>\n<command-args>some-model</command-args>", mo.HOST, "command_record"),
    (REMINDER, mo.HOST, "injection_only"),
])
def test_what_hosts_write(text, kind, reason):
    found = claude(text)
    assert (found.kind, found.reason) == (kind, reason)


def test_words_given_to_a_command_are_the_persons():
    found = claude("<command-message>x</command-message>\n<command-name>/weekly-report</command-name>\n<command-args>只写本周做完的</command-args>")
    assert found.by_person and found.text == "/weekly-report 只写本周做完的"


def test_a_recap_is_told_by_the_flag_or_by_its_place():
    recap = mo.COMPACT_SUMMARY_PREFIX + " that ran out of context."
    assert claude(recap, isCompactSummary=True, origin={"kind": "human"}).reason == "compact_summary"
    assert mo.claude_user({}, recap, after_boundary=True).reason == "compact_summary"
    assert claude(recap).by_person and claude(recap, isCompactSummary=False).by_person       # pasted by hand


def test_a_forked_claude_entry_names_the_session_it_was_said_in():
    found = mo.claude_user({"uuid": "u1", "sessionId": OTHER}, "第一句", own_session=SID)
    assert (found.message_id, found.inherited_from) == ("u1", OTHER)
    assert claude("第一句").inherited_from is None
    assert mo.claude_user({"uuid": "u1"}, "第一句", own_session=SID).inherited_from is None      # nothing recorded: not a copy


def uuid7(moment):
    ms = "%012x" % int(moment.timestamp() * 1000)
    return "%s-%s-7000-8000-000000000000" % (ms[:8], ms[8:])


def test_codex_subagents_and_copied_history():
    start = dt.datetime(2026, 11, 7, 5, 0, tzinfo=dt.timezone.utc)
    meta = {"id": SID, "forked_from_id": OTHER, "timestamp": start.isoformat(), "source": {"subagent": {"thread_spawn": {}}}}
    session = mo.CodexSession(meta)
    say = lambda moment: {"id": "msg_1", "internal_chat_message_metadata_passthrough": {"turn_id": uuid7(moment)}}  # noqa: E731
    copied = mo.codex_user(say(start - dt.timedelta(hours=1)), "把报表改成按月", session)
    assert copied.by_person and copied.inherited_from == OTHER                 # the person's words, seen again
    own = mo.codex_user(say(start + dt.timedelta(seconds=5)), "只读审查，不要改文件", session)
    assert (own.kind, own.reason, own.inherited_from) == (mo.AGENT, "subagent_prompt", None)
    assert mo.codex_user({}, "只读审查，不要改文件", mo.CodexSession({"source": "vscode"})).by_person
    assert mo.codex_user({}, "<heartbeat>x</heartbeat>").kind == mo.HOST


def test_other_hosts():
    ask = {"content": "<USER_REQUEST>\n检查日志\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>", "step_index": 3}
    assert mo.antigravity_user({**ask, "source": "USER_EXPLICIT"})[:2] == (mo.HUMAN, "检查日志")
    assert mo.antigravity_user({**ask, "source": "SYSTEM"}).kind == mo.HOST
    assert mo.workbuddy_user({}, "<user_query>做个表</user_query>")[:2] == (mo.HUMAN, "做个表")
    assert mo.workbuddy_user({}, '<teammate-message from="a">完成</teammate-message>').kind == mo.AGENT
    assert mo.workbuddy_user({}, '请读取文件夹 "/x/y" 里的 任务.txt，严格按里面的要求完成').kind == mo.TEST
    assert mo.workbuddy_user({}, "请读取文件夹 /x/y 里的任务清单，告诉我还差几项").by_person


def test_typed_by_agent_needs_the_same_words_at_about_the_same_time():
    at = dt.datetime(2026, 12, 21, 8, 0, tzinfo=dt.timezone.utc)
    text = "帮我把这份讲义做成一份教学演示文稿，要美观"
    typing = '{"actions": [{"action": "type", "text": "帮我把这份讲义做成一份教学\\n演示文稿，要美观，有图表"}]}'
    rows = [(1, at, text), (2, at, "好的")]
    assert mo.typed_by_agent(rows, [(at - dt.timedelta(minutes=2), typing)]) == {1}
    assert not mo.typed_by_agent(rows, [(at - dt.timedelta(hours=2), typing)])
    assert not mo.typed_by_agent(rows, [(at + dt.timedelta(minutes=9), typing)])
    assert not mo.typed_by_agent([(1, at, "帮我把这份讲义做成一张海报，竖版的那种，颜色淡一点")], [(at, typing)])
