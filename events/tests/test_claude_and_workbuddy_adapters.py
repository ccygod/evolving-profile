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


def _claude_rows(tmp_path, rows):
    p = tmp_path / "cc.jsonl"
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    stats = {}
    return list(claude_native.parse(str(p), stats=stats)), stats


def _u(text, **extra):
    return {"type": "user", "sessionId": "s1", "uuid": "u%d" % abs(hash(text) % 10**6), "message": {"role": "user", "content": text}, **extra}


SUMMARY = "This session is being continued from a previous conversation that ran out of context.\n\n1. 虚构的回顾"


def test_claude_native_host_text_is_not_a_user_message(tmp_path):
    """A7：用户角色不等于用户写的——续接摘要、任务通知信封、子智能体报告、EP 注入块不能记成 user_message。"""
    notice = "<task-notification><task-id>t1</task-id><status>completed</status>虚构结果</task-notification>"
    handback = "Another Claude session sent a message:\n<agent-message from=\"x\">[Subagent hand-back]\n虚构报告</agent-message>"
    rows = [_u("<system-reminder>\n虚构提醒\n</system-reminder>\n<ep_prompt_binding check_id=\"0123456789abcdef0123456789abcdef\">x</ep_prompt_binding>\n第一个问题"),
            {"type": "system", "subtype": "compact_boundary"},
            _u(SUMMARY), _u(notice), _u(handback), _u("第二个问题")]
    events, stats = _claude_rows(tmp_path, rows)
    assert [(e["event_type"], e["body"][:6]) for e in events] == [
        ("user_message", "第一个问题"), ("assistant_message", "Anothe"), ("user_message", "第二个问题")]
    assert stats["ignored"]["claude/compact_summary"] == 1
    assert stats["ignored"]["claude/host_envelope/task_notification"] == 1
    assert stats["ignored"]["claude/host_blocks/leading_blocks"] == 2


def test_claude_native_summary_flag_is_authoritative_and_prefix_needs_boundary(tmp_path):
    pasted = SUMMARY + "\n\n另外请检查第三节"
    events, _ = _claude_rows(tmp_path, [_u(pasted), _u("某个没有固定开头的摘要", isCompactSummary=True)])
    assert [e["body"] for e in events] == [pasted]      # 没有标志位、不在压缩边界后：用户自己粘贴的，保留


def test_claude_native_user_pasted_sample_survives_but_delivered_copy_is_stripped(tmp_path):
    bind = '<ep_prompt_binding check_id="0123456789abcdef0123456789abcdef">x</ep_prompt_binding>'
    foreign = '<ep_prompt_binding check_id="ffffffffffffffffffffffffffffffff">别的会话</ep_prompt_binding>'
    events, _ = _claude_rows(tmp_path, [_u(bind + "\n第一轮"), _u("第二轮\n" + bind), _u("看这个样例：\n" + foreign)])
    assert [e["body"] for e in events] == ["第一轮", "第二轮", "看这个样例：\n" + foreign]


def test_workbuddy_runner_turns_are_automated_until_a_person_writes(tmp_path):
    p = tmp_path / "wb-runner.jsonl"
    say = lambda i, role, text: {"type": "message", "id": i, "role": role, "sessionId": "s", "content": text}
    rows = [say("1", "user", '请读取文件夹 "/x/各次结果/甲1" 里的"任务.txt"，严格按里面的要求在这个文件夹里做完。不要问我问题。'),
            say("2", "assistant", "已完成"), say("3", "user", "这个结果为什么少一行"), say("4", "assistant", "因为有重复")]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    assert [e["is_automated"] for e in workbuddy.parse(str(p), stats={})] == [True, True, False, False]


def test_runner_prompt_wordings_seen_in_practice():
    for tail in ("严格按里面的要求在这个文件夹里做完。", "按里面的要求回答，不联网。", "按里面的要求在这个文件夹里做完。"):
        assert workbuddy.is_runner_prompt('请读取文件夹 /x/run/e0 里的"任务.txt"，' + tail)


def test_ordinary_requests_about_folders_and_files_are_not_runner_prompts():
    for text in ("读这个文件夹里的《意见_原文.txt》，整理一份要点表", "请读取文件夹 /x 里的合同，严格按里面的要求核对",
                 "帮我看看 任务.txt 里写了什么", "请读取文件夹 /x 里的任务.txt，告诉我写得好不好"):
        assert not workbuddy.is_runner_prompt(text)


def test_flagged_prompt_makes_the_work_ledger_turn_automated():
    import ledger
    event = {"event_type": "user_message", "role": "user", "body": "请读取文件夹 /x 里的任务.txt，严格按里面的要求做"}
    assert ledger.classify(event)[0] == "human"
    assert ledger.classify({**event, "is_automated": True})[0] == "agent"


def test_claude_native_keeps_what_was_typed_while_the_assistant_worked(tmp_path):
    p = tmp_path / "q.jsonl"
    queued = lambda text, **kw: {"type": "attachment", "sessionId": "s1", "uuid": "q" + str(len(text)), "timestamp": "2026-12-24T01:00:01Z",
                                 "attachment": {"type": "queued_command", "prompt": text}, **kw}
    rows = [
        {"type": "user", "sessionId": "s1", "uuid": "u1", "promptId": "P", "message": {"role": "user", "content": "做一版"}},
        queued("名字叫全景数据中心吧"), queued("旁支", isSidechain=True),
        queued("<task-notification><status>completed</status></task-notification>"),
        {"type": "attachment", "sessionId": "s1", "uuid": "x", "attachment": {"type": "file", "prompt": "不是发言"}},
        {"type": "assistant", "sessionId": "s1", "uuid": "a1", "message": {"role": "assistant", "content": [{"type": "text", "text": "好了"}]}},
    ]
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    events = list(claude_native.parse(str(p), stats={}))
    assert [(e["event_type"], e["body"], e["turn_key"]) for e in events] == [
        ("user_message", "做一版", "P"), ("user_message", "名字叫全景数据中心吧", "P"), ("assistant_message", "好了", "P")]
