import json

from lib import followup_anchor as fa


def said(text, asked="把全部备份都检查一遍，看看还有什么能清理"):
    return [{"role": "user", "content": asked}, {"role": "assistant", "content": text}]


def test_short_reply_takes_the_question_it_answers():
    text = "检查完了。\n\n`★ Insight ─────`\n要不要看这个？\n`─────────`\n\n要我备份后删除这些评测纪要吗？"
    anchor = fa.build_anchor("备份后删除", said(text))
    assert anchor["parts"]["asked"].endswith("要我备份后删除这些评测纪要吗？")
    assert "看这个" not in anchor["text"]
    assert fa.anchored_query("备份后删除", anchor).startswith("备份后删除（接上文：")


def test_number_picks_that_option():
    text = "1. **先补数据字典**\n2. 扩到两百套\n\n你选哪个？"
    assert fa.build_anchor("推荐1", said(text))["parts"]["asked"] == "先补数据字典"
    assert fa.build_anchor("2", said(text))["parts"]["asked"] == "扩到两百套"


def test_long_or_first_message_is_left_alone():
    assert fa.build_anchor("请把这份材料里关于内存占用的部分重新整理成一页给领导看的说明", said("要继续吗？")) == {}
    assert fa.build_anchor("备份后删除", []) == {}
    assert fa.anchored_query("备份后删除", {}) == "备份后删除"


def test_statement_falls_back_to_headline_and_last_real_request():
    parts = fa.build_anchor("接着做", said("注入改动已经部署完成。后面还有两步。"))["parts"]
    assert parts == {"asked": "注入改动已经部署完成。", "request": "把全部备份都检查一遍，看看还有什么能清理"}


def test_relayed_agent_report_and_links_are_not_context():
    rows = said("要不要现在重启数据库，让新的缓存大小生效？") + [{"role": "assistant", "content": "<agent-message from=\"x\">要删吗？"}]
    assert "重启数据库" in fa.build_anchor("好", rows)["text"]
    assert "http" not in fa.build_anchor("接着做", said("已完成全部改动。", "https://example.com/a 看看这份报告然后继续干活"))["text"]


def test_antigravity_rows_are_read(tmp_path):
    path = tmp_path / ".gemini" / "t.jsonl"
    path.parent.mkdir()
    rows = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\n列出要爬的网站\n</USER_REQUEST>"},
            {"type": "GENERIC", "content": "工具输出"}, {"type": "PLANNER_RESPONSE", "content": "直接开跑第三批吗？"}]
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n{broken", encoding="utf-8")
    assert fa.antigravity_tail(str(path)) == [{"role": "user", "content": "列出要爬的网站"},
                                              {"role": "assistant", "content": "直接开跑第三批吗？"}]
    assert fa.antigravity_tail(str(tmp_path / "other.jsonl")) == []


def test_hook_searches_with_the_anchor(monkeypatch, tmp_path):
    import io

    import pytest

    import recall

    seen = {}

    class Reached(BaseException):
        pass

    def capture(query, intent, resolved_full_prompt=""):
        seen["query"] = resolved_full_prompt
        raise Reached

    monkeypatch.setenv("EVOLVING_PROFILE_SHADOW_REPLAY", "0")
    monkeypatch.setattr(recall, "load_config", lambda: {
        "autoRecall": True, "agentOwnedGuidance": True, "recallContextTurns": 3,
        "promptIngressAuditPath": str(tmp_path / "ingress.jsonl")})
    monkeypatch.setattr(recall, "ham_emit", lambda *a, **k: {"capture_durable": True})
    monkeypatch.setattr(recall, "route_requires_ep_history", lambda *a, **k: True)
    monkeypatch.setattr(recall, "record_memory_route_probe", lambda *a, **k: {}, raising=False)
    monkeypatch.setattr(recall, "prepare_agent_owned_entry", lambda *a, **k: {"context": "", "receipt": {}})
    monkeypatch.setattr(recall, "get_api_url", lambda *a, **k: "http://127.0.0.1:9")
    monkeypatch.setattr(recall, "ensure_bank_mission", lambda *a, **k: None)
    monkeypatch.setattr(recall, "index_session_transcript", lambda *a, **k: {})
    monkeypatch.setattr(recall, "retrieve_context_bundle", lambda *a, **k: {"messages": [], "receipt": {}})
    monkeypatch.setattr(recall, "read_transcript", lambda *a, **k: said("检查完了。要我备份后删除这些评测对话纪要吗？"))
    monkeypatch.setattr(recall, "build_contextual_recall_query", capture)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"prompt": "备份后删除", "session_id": "s", "cwd": "/fixture", "transcript_path": str(tmp_path / "t.jsonl")})))
    with pytest.raises(Reached):
        recall.main()
    assert "评测对话纪要" in seen["query"] and seen["query"].startswith("备份后删除")


def test_what_the_host_inserts_is_not_the_persons_request():
    rows = said("全部改完了，一切正常。") + [
        {"role": "user", "content": "<system-reminder>\nThe user started this session without choosing a folder"},
        {"role": "user", "content": "<task-notification>\n<status>completed</status>\n</task-notification>"}]
    assert fa.build_anchor("接着做", rows)["parts"]["request"].startswith("把全部备份都检查一遍")
    mixed = said("好了，都处理完了。", "把会议纪要整理成一页发给我看 <system-reminder>host text</system-reminder>")
    assert "host text" not in fa.build_anchor("接着做", mixed)["text"]


def test_long_follow_up_takes_the_last_real_request_not_a_bare_go_ahead():
    from lib.context_coordination import build_contextual_intent_envelope as envelope
    rows = said("都好了。") + [{"role": "user", "content": "按你推荐的来"},
                             {"role": "user", "content": "<agent-message from=\"a\">子智能体的报告</agent-message>"}]
    asked = "继续看，把剩下的几项也都一起检查完，然后详细告诉我每一项的结果"
    full = envelope(asked, rows, {})["full_prompt"]
    assert full.startswith(asked) and "把全部备份都检查一遍" in full
    assert "按你推荐的来" not in full and "子智能体" not in full


def test_long_follow_up_without_an_earlier_request_stays_as_typed():
    from lib.context_coordination import build_contextual_intent_envelope as envelope
    asked = "继续看，把剩下的几项也都一起检查完，然后详细告诉我每一项的结果"
    assert envelope(asked, [{"role": "user", "content": "接着做"}], {})["full_prompt"] == asked


def test_the_apps_own_continue_sentence_is_not_the_request():
    from lib.context_coordination import build_contextual_intent_envelope as envelope
    from lib.content import extract_task_user_request
    for notice in ("The app was quit while you were working. Please continue from where you left off.",
                   "<system-reminder>host</system-reminder>\n\nSomething new broke while you were working. Please continue from where you left off.",
                   "Claude Code restarted while your background agents were working, which stopped them. Please resume each one from where it left off."):
        rows = said("乱推修好了，已在本机上线。") + [{"role": "user", "content": notice}]
        assert fa.build_anchor("接着修", rows)["parts"]["request"].startswith("把全部备份都检查一遍")
        assert "while you" not in envelope("继续看，把剩下的几项也都一起检查完，然后详细告诉我每一项的结果", rows, {})["full_prompt"]
        assert extract_task_user_request(notice) == ""
    kept = "The export stopped while you were working. Please continue from where you left off, but use the new template"
    assert fa.said_by_person(kept) and extract_task_user_request(kept)
