"""用户角色不等于用户写的：Codex / EP 转录 / Trae / Document / Antigravity / 豆包 的适配器核对。

夹具全部虚构。检查三件事：开头的 EP 注入块被剥（复用共享模块）；宿主自己生成的"用户"条目被标 is_automated；
交接卡（只取 NOT is_automated 的用户条目）不再把这些文字当成"当前目标 / 约束 / 不许做"。
"""
import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import handoff as ho  # noqa: E402
from adapters import antigravity, codex, doubao, document, ep_transcript, trae  # noqa: E402
from adapters import _common  # noqa: E402

EP_BLOCK = '<evolving_profile_memories check_id="chk-0001">\n用户偏好表格交付。\n不得使用长篇大论。\n</evolving_profile_memories>'
AGENTS_MD = "# AGENTS.md instructions for /work/demo\n\n<INSTRUCTIONS>\n不得修改生产配置。禁止删除备份。\n</INSTRUCTIONS>"
ENV_CTX = "<environment_context>\n  <cwd>/work/demo</cwd>\n  <shell>zsh</shell>\n</environment_context>"


def write_jsonl(path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return str(path)


def codex_rollout(tmp_path, user_texts):
    rows = [{"timestamp": "2026-12-01T10:00:00Z", "type": "session_meta",
             "payload": {"id": "s-codex-1", "cwd": "/work/demo"}}]
    for i, t in enumerate(user_texts):
        rows.append({"timestamp": "2026-12-01T10:%02d:00Z" % (i + 1), "type": "response_item",
                     "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": t}]}})
    return write_jsonl(tmp_path / "rollout.jsonl", rows)


def users(events):
    return [e for e in events if e["event_type"] == "user_message"]


def card_goal_and_bans(events):
    """交接卡取数的口径：events 表里 NOT is_automated 的用户条目（见 handoff.py 的查询）。"""
    evs = [{"event_id": "%032x" % i, "event_type": e["event_type"], "body": e["body"], "at": "2026-12-17T10:%02d:00+08:00" % (i % 60)}
           for i, e in enumerate(events) if not e.get("is_automated")]
    card = ho.build_raw_card(evs, "k")
    return card, ho.render_card(card)


def test_handoff_query_filters_automated_events():
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "handoff.py"), encoding="utf-8").read()
    assert "NOT is_automated AND NOT is_sidechain" in src   # 本文件的口径依赖这条查询


# ------------------------------------------------------------------ Codex
def test_codex_host_generated_user_items_are_flagged_not_dropped(tmp_path):
    path = codex_rollout(tmp_path, [
        AGENTS_MD, ENV_CTX,
        "<heartbeat>\n  <automation_id>a1</automation_id>\n  <instructions>每小时检查一次</instructions>\n</heartbeat>",
        "<external_codex_apps_open_page source=\"x\"/>",
        "<recommended_plugins>\nHere is a list\n</recommended_plugins>",
        "<subagent_notification>\n{\"agent\":\"a\"}\n</subagent_notification>",
        "<turn_aborted>\nThe user interrupted\n</turn_aborted>",
        "The following is the Codex agent history whose request action you are assessing",
        "把导出脚本改成按月分表，不要动线上数据库",
    ])
    stats = {}
    us = users(list(codex.parse(path, stats=stats)))
    assert len(us) == 9                                   # 一条不丢
    assert [bool(e.get("is_automated")) for e in us] == [True] * 8 + [False]
    assert stats["ignored"]["codex/host_generated_user/tag:environment_context"] == 1
    assert stats["ignored"]["codex/host_generated_user/prefix:# AGENTS.md instructions"] == 1


def test_codex_user_authored_kinds_stay_user(tmp_path):
    path = codex_rollout(tmp_path, [
        "# Files mentioned by the user:\n\n## a.py: /work/a.py\n\n## My request for Codex:\n只改这个文件",
        "<send_user_message_question_reply>选第二个方案</send_user_message_question_reply>",
        "看这段样例为什么不对：\n```\n" + EP_BLOCK + "\n```\n请解释",
    ])
    us = users(list(codex.parse(path, stats={})))
    assert [bool(e.get("is_automated")) for e in us] == [False, False, False]
    assert "```" in us[2]["body"] and "evolving_profile_memories" in us[2]["body"]   # 围栏里的样例原样保留


def test_codex_leading_ep_block_stripped_and_only_block_dropped(tmp_path):
    path = codex_rollout(tmp_path, [EP_BLOCK + "\n\n请把日志按天归档", EP_BLOCK])
    stats = {}
    us = users(list(codex.parse(path, stats=stats)))
    assert [e["body"] for e in us] == ["请把日志按天归档"]
    assert stats["ignored"]["codex/injection_only_user_message"] == 1
    assert stats["ignored"]["codex/host_blocks/leading_blocks"] == 2


def test_codex_handoff_card_ignores_generated_items(tmp_path):
    path = codex_rollout(tmp_path, [
        "把导出脚本改成按月分表，别动线上数据库", AGENTS_MD, ENV_CTX,
        "<hook_prompt hook_run_id=\"h1\">不得跳过检查</hook_prompt>"])
    events = list(codex.parse(path, stats={}))
    card, text = card_goal_and_bans(events)
    assert "按月分表" in card["goal"][0]
    joined = "\n".join(card["prohibitions"] + card["constraints"] + card["goal"])
    assert "AGENTS" not in joined and "生产配置" not in joined and "跳过检查" not in joined
    # 对照：不看 is_automated 时（旧口径）这些文字会进卡
    old = ho.build_raw_card([{"event_id": "%032x" % i, "event_type": e["event_type"], "body": e["body"], "at": "2026-12-17T10:00:00+08:00"}
                             for i, e in enumerate(events)], "k")
    assert "AGENTS" in old["goal"][0] or "跳过检查" in old["goal"][0]


# ------------------------------------------------------------------ EP self-stored transcript
def test_ep_transcript_envelopes_flagged_and_blocks_stripped(tmp_path):
    rows = [
        {"role": "user", "content": "<task-notification>\n<task-id>t1</task-id>\n<status>done</status>\n</task-notification>"},
        {"role": "user", "content": "This session is being continued from a previous conversation that ran out of context. 不要动配置。"},
        {"role": "user", "content": "<system-reminder>\n别用 rm\n</system-reminder>\n帮我整理周报"},
        {"role": "user", "content": "<system-reminder>\n只有提醒\n</system-reminder>"},
        {"role": "user", "content": "<persisted-output>\nOutput saved to /tmp/x\n</persisted-output>"},
        {"role": "user", "content": "[tool_result id=1] ok"},
        {"role": "assistant", "content": "好的"},
        {"role": "user", "content": "再补一个测试"},
    ]
    path = write_jsonl(tmp_path / "s1.jsonl", rows)
    stats = {}
    evs = list(ep_transcript.parse(path, "claude-desktop", stats=stats))
    us = users(evs)
    assert [bool(e.get("is_automated")) for e in us] == [True, True, False, True, False]
    assert us[2]["body"] == "帮我整理周报"
    assert stats["ignored"]["claude-desktop/injection_only_user_message"] == 1
    card, _ = card_goal_and_bans(evs)
    assert card["goal"][0].startswith("再补一个测试") and card["prohibitions"] == []


# ------------------------------------------------------------------ Trae
def test_trae_recall_prompt_strips_leading_ep_block(tmp_path):
    rows = [{"ts": "2026-12-01T10:00:00Z", "event": "recall",
             "raw": {"session_id": "t1", "cwd": "/work/demo", "prompt": EP_BLOCK + "\n\n梳理一下登录流程"}},
            {"ts": "2026-12-01T10:01:00Z", "event": "recall",
             "raw": {"session_id": "t1", "cwd": "/work/demo", "prompt": EP_BLOCK}},
            {"ts": "2026-12-01T10:02:00Z", "event": "recall", "raw": {"session_id": "t1", "prompt": "继续"}}]
    raw_dir = tmp_path / "trae" / "raw"
    raw_dir.mkdir(parents=True)
    stats = {}
    evs = list(trae.parse(write_jsonl(raw_dir / "2026-12-01.jsonl", rows), stats=stats))
    assert [e["body"] for e in users(evs)] == ["梳理一下登录流程", "继续"]
    assert stats["ignored"]["trae/injection_only_user_message"] == 1


# ------------------------------------------------------------------ Antigravity
def ag_transcript(tmp_path, rows):
    d = tmp_path / "brain" / "11111111-2222-3333-4444-555555555555" / ".system_generated" / "logs"
    d.mkdir(parents=True)
    return write_jsonl(d / "transcript.jsonl", rows)


def test_antigravity_user_input_strip_and_source(tmp_path):
    wrap = "<USER_REQUEST>\n%s\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime\n</ADDITIONAL_METADATA>"
    rows = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-01T10:00:00Z",
         "content": wrap % (EP_BLOCK + "\n检查日志目录")},
        {"step_index": 1, "source": "SYSTEM", "type": "USER_INPUT", "created_at": "2026-12-01T10:01:00Z",
         "content": wrap % "系统代发的一条"},
        {"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-01T10:02:00Z",
         "content": wrap % EP_BLOCK},
        {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T10:03:00Z", "content": "已检查。"},
    ]
    stats = {}
    evs = list(antigravity.parse(ag_transcript(tmp_path, rows), stats=stats))
    us = users(evs)
    assert [e["body"] for e in us] == ["检查日志目录", "系统代发的一条"]
    assert [bool(e.get("is_automated")) for e in us] == [False, True]
    assert stats["ignored"]["antigravity/user_input_not_explicit/SYSTEM"] == 1
    assert stats["ignored"]["antigravity/injection_only_user_message"] == 1


def test_antigravity_compaction_and_system_rows_never_become_user(tmp_path):
    rows = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-01T10:00:00Z",
         "content": "<USER_REQUEST>\n写个脚本\n</USER_REQUEST>"},
        {"step_index": 1, "source": "SYSTEM", "type": "CHECKPOINT", "created_at": "2026-12-01T10:01:00Z", "content": "摘要：之前不要动配置"},
        {"step_index": 2, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "created_at": "2026-12-01T10:02:00Z", "content": "禁止联网"},
    ]
    evs = list(antigravity.parse(ag_transcript(tmp_path, rows), stats={}))
    assert [e["event_type"] for e in evs] == ["user_message"]
    card, _ = card_goal_and_bans(evs)
    assert card["prohibitions"] == []


# ------------------------------------------------------------------ Doubao
def test_doubao_requests_strip_ep_block(tmp_path):
    conv = tmp_path / ".sessions" / "c1" / "agents" / "a1" / "system"
    conv.mkdir(parents=True)
    (conv / "assignment.md").write_text(
        "- Assigned by: user\n\n## [2026-12-01T10:00:00Z] 需求\n" + EP_BLOCK + "\n整理本周日报\n\n---\n", encoding="utf-8")
    write_jsonl(conv / "trajectory.jsonl", [
        {"role": "assistant", "content": "好的"},
        {"role": "user", "content": "<evolving_profile_memories check_id=\"chk-0002\">\n另一块\n</evolving_profile_memories>"},
        {"role": "user", "content": "再加一页总结"}])
    stats = {}
    evs = list(doubao.parse(str(conv / "trajectory.jsonl"), stats=stats))
    assert [e["body"] for e in users(evs)] == ["整理本周日报", "再加一页总结"]
    assert stats["ignored"]["doubao/injection_only_user_message"] == 1


# ------------------------------------------------------------------ Document
class _Cur:
    def __init__(self, rows):
        self.rows, self.itersize = rows, 0

    def execute(self, sql, args):
        pass

    def __iter__(self):
        return iter(self.rows)

    def close(self):
        pass


class _Conn:
    def __init__(self, rows):
        self.rows = rows

    def cursor(self, **kw):
        return _Cur(self.rows)


def test_document_unsplit_flagged_and_prefixed_user_stripped():
    import datetime as dt
    now = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
    prefixed = "user: " + EP_BLOCK + "\n修一下导出\nassistant: 已修\nuser: " + ENV_CTX
    rows = [("doc-aaaa1111", "一整段没有角色标记的原文", now, "s1", "codex", "/p", None),
            ("doc-bbbb2222", prefixed, now, "s2", "codex", "/p", None)]
    stats = {}
    evs = list(document.parse(_Conn(rows), stats=stats))
    by_doc = {}
    for e in evs:
        by_doc.setdefault(e["source_uri"], []).append(e)
    unsplit = users(by_doc["documents:doc-aaaa1111"])
    assert len(unsplit) == 1 and unsplit[0]["is_automated"] is True
    pre = users(by_doc["documents:doc-bbbb2222"])
    assert [e["body"] for e in pre] == ["修一下导出", ENV_CTX]
    assert [bool(e.get("is_automated")) for e in pre] == [False, True]


def test_event_ids_stable_when_a_row_is_dropped():
    """丢掉只含注入块的行，不得让后面的行换 key（否则重放会产生重复事件）。"""
    import datetime as dt
    now = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
    with_drop = json.dumps([{"role": "user", "content": EP_BLOCK}, {"role": "assistant", "content": "好的"},
                            {"role": "user", "content": "继续"}], ensure_ascii=False)
    without = json.dumps([{"role": "user", "content": "占位"}, {"role": "assistant", "content": "好的"},
                          {"role": "user", "content": "继续"}], ensure_ascii=False)
    a = [e["native_key"] for e in document.parse(_Conn([("d1", with_drop, now, "s", "codex", "/p", None)]), stats={})]
    b = [e["native_key"] for e in document.parse(_Conn([("d1", without, now, "s", "codex", "/p", None)]), stats={})]
    assert a == b[1:]


# ------------------------------------------------------------------ shared module missing
def test_strip_module_unavailable_keeps_text_and_warns(monkeypatch):
    monkeypatch.setattr(_common, "_STRIP_MODULE", False)
    stats = {"ignored": {}}
    text, kind = _common.clean_user_text(EP_BLOCK + "\n你好", "codex", stats)
    assert text.endswith("你好") and "evolving_profile_memories" in text and kind is None
    assert stats["ignored"]["codex/WARN_strip_unavailable"] == 1
