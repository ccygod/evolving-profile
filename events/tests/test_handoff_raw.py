"""没有纪要时的最小交接卡：纯规则，无库、无模型。"""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import handoff as ho  # noqa: E402


def ev(i, typ, body=None, at="2026-12-17T10:%02d:00+08:00"):
    return {"event_id": "%032x" % i, "event_type": typ, "body": body, "at": at % (i % 60)}


EVENTS = [ev(1, "user_message", "帮我把报表导出脚本改成按月分表。不要动线上数据库，别人的分支也别合并"),
          ev(2, "assistant_final", "好的，已改"),
          ev(3, "user_message", "然后再写个测试，记得把结果贴给我。别忘了跑覆盖率"),
          ev(4, "assistant_final", "测试写好了"),
          ev(5, "user_message", "接下来把导出目录换成新的挂载点 /data/export")]


def test_raw_card_contents_and_flags():
    c = ho.build_raw_card(EVENTS, "codex:s1")
    assert c["found"] and c["source"] == "raw_events" and c["degraded"] and c["session_key"] == "codex:s1"
    assert "导出目录" in c["goal"][0]
    assert any("不要动线上数据库" in p for p in c["prohibitions"])
    only = ho.build_raw_card([ev(1, "user_message", "别人的代码先不看，特别是区别很大的那部分")], "k")
    assert only["prohibitions"] == []                                  # 别人/特别/区别 不是禁令
    assert any("最近一条请求还没有得到回答" in n for n in c["next_steps"])
    assert any("接下来把导出目录" in n for n in c["next_steps"])
    assert c["source_ids"] and all(i.startswith("E:") for i in c["source_ids"])
    text = ho.render_card(c)
    assert text.startswith("【交接卡】（无纪要") and "不许做：" in text


def test_answered_and_aborted_states():
    done = EVENTS + [ev(6, "assistant_final", "done")]
    assert not any("还没有得到回答" in n for n in ho.build_raw_card(done, "k")["next_steps"])
    ab = EVENTS + [ev(6, "turn_abort")]
    assert any("被中断" in n for n in ho.build_raw_card(ab, "k")["next_steps"])


def test_prohibitions_survive_length_cap_and_cap_is_bounded():
    many = [ev(i, "user_message", "不要做第%d件危险的事情，真的不要" % i) for i in range(1, 30)]
    c = ho.build_raw_card(many, "k", max_chars=200)
    assert 1 <= len(c["prohibitions"]) <= 8
    assert c["prohibitions"][0].find("29") >= 0           # 最近的优先


def test_empty_and_noisy_events():
    assert ho.build_raw_card([], "k")["goal"] == []
    c = ho.build_raw_card([ev(1, "user_message", "  "), ev(2, "assistant_final", "x")], "k")
    assert c["goal"] == [] and c["found"]


def test_handoff_card_fallback_via_injected_fetch(tmp_path):
    (tmp_path / "session").mkdir()
    got = {"key": "codex:s1", "events": EVENTS}
    c = ho.handoff_card("codex:s1", str(tmp_path), events_fetch=lambda sid: (got, None))
    assert c["found"] and c["source"] == "raw_events"
    c = ho.handoff_card("codex:zz", str(tmp_path), events_fetch=lambda sid: (None, "no_such_session"))
    assert c == {"found": False, "session_key": "codex:zz", "reason": "no_such_session"}
    c = ho.handoff_card("codex:zz", str(tmp_path), events_fetch=lambda sid: 1 / 0)
    assert c["found"] is False and c["reason"].startswith("fetch_failed")
    assert ho.handoff_card("nope", str(tmp_path)) == {"found": False, "session_key": "nope"}   # 给了 root 且无注入：不连库


def test_env_switch_off_and_speed(tmp_path, monkeypatch):
    monkeypatch.setenv("EP_HANDOFF_RAW_FALLBACK", "0")
    monkeypatch.setattr(ho, "SUMMARY_ROOT", str(tmp_path))
    monkeypatch.setattr(ho, "fetch_raw_events", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no db when off")))
    assert ho.handoff_card("nope") == {"found": False, "session_key": "nope"}
    t = time.monotonic()
    ho.build_raw_card(EVENTS * 20, "k")
    assert time.monotonic() - t < 0.2


# ---- A7：禁令与上限的分类（表驱动，全部为虚构句子）----
import pytest  # noqa: E402

CLASSIFY = [
    # (句子, 句末是否问号, 期望)
    ("要不要先跑一下测试", False, None),
    ("你能不能顺便看看日志", False, None),
    ("可不可以先不合并", False, None),
    ("是不是不要动配置文件", False, None),
    ("你不能一次派更多子智能体吗", False, None),
    ("不要动线上数据库", True, None),                      # 句末问号：疑问
    ("别动线上数据库好不好", False, None),
    ("为什么不要提交这个文件", False, None),
    ("不得不重写这一段", False, None),                     # 双重否定
    ("不能不看日志", False, None),
    ("别不当回事", False, None),
    ("这点钱不要紧", False, None),                         # 惯用语
    ("现在不能确定是不是这里出的问题", False, None),         # 认知类
    ("别人的分支先不看", False, None),
    ("不必处理旧数据，没必要", False, None),
    ("I never use the old config", False, None),          # 英文叙述里的 never
    ("We have never seen this error before", False, None),
    ("Can you not touch the config?", True, None),
    ("Should we avoid the cache", False, None),
    ("不要动线上数据库", False, "prohibition"),             # 真正的禁令
    ("别合并别人的分支", False, "prohibition"),
    ("严禁删除备份目录", False, "prohibition"),
    ("千万别重启服务", False, "prohibition"),
    ("不许改测试文件", False, "prohibition"),
    ("别这么做", False, "prohibition"),
    ("Never delete the backup directory", False, "prohibition"),
    ("Please don't push to main", False, "prohibition"),
    ("Do not restart the service", False, "prohibition"),
    ("别超过 6 个", False, "constraint"),                   # 上限/约束
    ("子智能体最多 6 个并行", False, "constraint"),
    ("不要超过三次重试", False, "constraint"),
    ("至少保留 2 份备份", False, "constraint"),
    ("控制在 500 字以内", False, "constraint"),
    ("Use at most 3 workers", False, "constraint"),
    ("今天天气不错", False, None),
]


@pytest.mark.parametrize("text,question,expected", CLASSIFY)
def test_classify_clause_table(text, question, expected):
    assert ho.classify_clause(text, question) == expected


def test_raw_card_questions_are_not_prohibitions_and_caps_go_to_constraints():
    events = [ev(1, "user_message", "要不要先跑一下测试？你能不能顺便看看日志"),
              ev(2, "user_message", "你不能一次派更多子智能体吗。别超过 6 个。不要动线上数据库")]
    c = ho.build_raw_card(events, "k")
    assert c["prohibitions"] == ["不要动线上数据库"]
    assert c["constraints"] == ["别超过 6 个"]
    text = ho.render_card(c)
    assert "不许做：不要动线上数据库" in text and "约束：别超过 6 个" in text
    banned = [l for l in text.splitlines() if l.startswith("不许做：")]
    assert banned == ["不许做：不要动线上数据库"]
    assert "请以用户原话为准" in text


def test_raw_card_skips_host_text_for_goal_and_prohibitions():
    summary = "This session is being continued from a previous conversation. 摘要里写着：不要动线上数据库"
    notice = "<task-notification><task-id>t1</task-id><status>done</status>报告：不能直接合并</task-notification>"
    injected = "<evolving_profile_memory_route check_id=\"0123456789abcdef0123456789abcdef\">不得…Do not…"
    reminder = "<system-reminder>\n不要修改任何文件\n</system-reminder>\n帮我整理本周的待办清单"
    events = [ev(1, "user_message", reminder), ev(2, "assistant_final", "好"),
              ev(3, "user_message", summary), ev(4, "user_message", notice), ev(5, "user_message", injected)]
    c = ho.build_raw_card(events, "k")
    assert c["goal"] == ["帮我整理本周的待办清单"]          # 当前目标取最近一条真正由用户写的消息
    assert c["prohibitions"] == [] and c["constraints"] == []
    assert not any("摘要" in x or "报告" in x for x in c["goal"] + c["next_steps"])


def test_only_host_text_gives_an_empty_card_not_a_fabricated_goal():
    c = ho.build_raw_card([ev(1, "user_message", "This session is being continued from a previous conversation. 回顾")], "k")
    assert c["goal"] == [] and c["prohibitions"] == []


def test_episode_card_unchanged_by_constraints_field():
    c = ho.build_card({"intent_invariants": [{"kind": "prohibition", "text": "不要动线上数据库"}]})
    assert c["prohibitions"] == ["不要动线上数据库"] and c["constraints"] == []
    assert "仍然" not in ho.render_card(c)
