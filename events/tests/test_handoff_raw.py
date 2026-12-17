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
