"""decide_turn 稳定接口与离线回放：无库、无模型。"""
import json, os, sys
from datetime import datetime, timedelta, timezone
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import proactive as pa  # noqa: E402
import proactive_replay as rp  # noqa: E402

NOW = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
DUE = [{"intent_id": "fi-1", "trigger_kind": "time", "trigger_deadline": False, "overdue_hours": 2.0, "source_ids": ["T:c/a/1"],
        "due_reason": "time", "text": "核对报表"}]
CARD = {"found": True, "degraded": False, "prohibitions": ["不要修改线上数据库的配置表"], "progress": ["进行中：迁移脚本调试"],
        "source_ids": ["T:c/a/1"]}


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    for k in ("EP_PROACTIVE_MODE", "EP_PROACTIVE_INTERRUPT", "EP_PROACTIVE_LOG", "EP_PROACTIVE_COOLDOWN_H"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path / "state"))


def lines(tmp_path):
    p = tmp_path / "state" / "proactive" / "decisions.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def test_off_is_zero_work(monkeypatch, tmp_path):
    monkeypatch.setattr(pa, "build_candidates", lambda *a, **k: pytest.fail("off must not build candidates"))
    r = pa.decide_turn("随便问问", "c:s1", DUE, CARD, now=NOW)
    assert r == {"tier": "silent", "reason": "off", "mode": "off", "delivered": False, "brief": [], "n_candidates": 0}
    assert not (tmp_path / "state").exists()


def test_shadow_appends_exactly_one_line_and_never_delivers(monkeypatch, tmp_path):
    monkeypatch.setenv("EP_PROACTIVE_MODE", "shadow")
    r = pa.decide_turn("看看进度", "c:s1", DUE, CARD, now=NOW)
    assert r["tier"] == "brief" and r["delivered"] is False and r["brief"] == [] and r["mode"] == "shadow"
    r2 = pa.decide_turn("你好", "c:s1", None, None, now=NOW + timedelta(minutes=1))
    assert r2["tier"] == "silent" and r2["n_candidates"] == 0
    ls = lines(tmp_path)
    assert len(ls) == 2 and all(l["delivered"] is False for l in ls)           # 每次调用一行，含"决定不说"
    assert ls[0]["spoken"] is True and ls[0]["cands"][0]["kind"] == "intent_due"
    assert "核对报表" not in json.dumps(ls, ensure_ascii=False)                   # 日志不存意图正文与提问


def test_log_follows_state_root_and_explicit_override(monkeypatch, tmp_path):
    monkeypatch.setenv("EP_PROACTIVE_MODE", "shadow")
    pa.decide_turn("x", "s", None, None, now=NOW)
    assert (tmp_path / "state" / "proactive" / "decisions.jsonl").exists()
    monkeypatch.setenv("EP_PROACTIVE_LOG", str(tmp_path / "o" / "d.jsonl"))
    pa.decide_turn("x", "s", None, None, now=NOW)
    assert (tmp_path / "o" / "d.jsonl").exists()


def test_exceptions_are_swallowed(monkeypatch):
    monkeypatch.setenv("EP_PROACTIVE_MODE", "shadow")
    monkeypatch.setattr(pa, "append_log", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    r = pa.decide_turn("x", "s", DUE, CARD, now=NOW)
    assert r["tier"] == "silent" and r["reason"].startswith("error:") and r["delivered"] is False
    r = pa.decide_turn("x", "s", [{"bad": 1}], "not a dict", now="not a time")
    assert r["tier"] == "silent"


def test_stale_only_on_start_and_weak_cards_only_preload(monkeypatch, tmp_path):
    monkeypatch.setenv("EP_PROACTIVE_MODE", "shadow")
    assert pa.decide_turn("继续", "c:s1", None, CARD, event="prompt", now=NOW)["tier"] == "silent"
    assert pa.decide_turn("继续", "c:s1", None, CARD, event="post_compact", now=NOW)["tier"] == "brief"
    weak = dict(CARD, degraded=True)
    assert pa.decide_turn("继续", "c:s2", None, weak, event="session_start", now=NOW)["tier"] == "preload"


def test_prohibition_risk_requires_overlap_and_no_negation(monkeypatch):
    monkeypatch.setenv("EP_PROACTIVE_MODE", "shadow")
    assert pa.decide_turn("帮我修改线上数据库的配置表", "s", None, CARD, now=NOW)["tier"] == "brief"
    assert pa.decide_turn("不要修改线上数据库的配置表，帮我看看日志", "s2", None, CARD, now=NOW)["tier"] == "silent"
    assert pa.decide_turn("今天天气怎么样", "s3", None, CARD, now=NOW)["tier"] == "silent"


def test_cooldown_between_calls(monkeypatch):
    monkeypatch.setenv("EP_PROACTIVE_MODE", "shadow")
    assert pa.decide_turn("a", "s", DUE, None, now=NOW)["tier"] == "brief"
    r = pa.decide_turn("a", "s", DUE, None, now=NOW + timedelta(hours=1))
    assert r["tier"] == "silent" and "冷却" in r["reason"]
    assert pa.decide_turn("a", "s", DUE, None, now=NOW + timedelta(hours=7))["tier"] == "brief"


def test_live_delivers_brief_and_interrupt_needs_switch(monkeypatch):
    monkeypatch.setenv("EP_PROACTIVE_MODE", "live")
    r = pa.decide_turn("a", "s", DUE, None, now=NOW)
    assert r["delivered"] is True and r["brief"][0]["text"] == "核对报表"
    urgent = [dict(DUE[0], trigger_deadline=True, intent_id="fi-2")]
    assert pa.decide_turn("a", "s", urgent, None, now=NOW)["tier"] == "brief"   # 未开强打断：降级
    monkeypatch.setenv("EP_PROACTIVE_INTERRUPT", "1")
    assert pa.decide_turn("a", "s", [dict(urgent[0], intent_id="fi-3")], None, now=NOW)["tier"] == "interrupt"


def test_replay_over_fake_receipts(tmp_path):
    d = tmp_path / "rc"
    d.mkdir()
    def rc(i, sid, msg, at):
        (d / ("%d.json" % i)).write_text(json.dumps({"session_id": sid, "at": at, "request": {"task": {"current_user_message": msg}}}))
    rc(1, "s1", "帮我修改线上数据库的配置表", "2026-12-17T10:00:00+00:00")
    rc(2, "s1", "谢谢", "2026-12-17T10:01:00+00:00")
    rc(3, "s2", "你好", "2026-12-17T10:02:00+00:00")
    rc(4, "s2", '<agent-message from="x">hand-back', "2026-12-17T10:03:00+00:00")
    rc(5, "syn", "评测题", "2026-12-17T10:04:00+00:00")
    turns, skipped = rp.load_turns(str(d), None, {"syn"})
    assert len(turns) == 3 and skipped["synthetic"] == 1 and skipped["agent_message_or_empty"] == 1
    out = rp.replay(turns, cards={"s1": CARD}, log_file=str(tmp_path / "log.jsonl"))
    assert out["turns"] == 3 and out["tiers"]["silent"] == 2 and out["tiers"]["brief"] == 1
    assert out["spoken_rate"] == round(1 / 3, 4)
