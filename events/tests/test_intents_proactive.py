"""M4 G3/G5 tests: fake model objects, in-memory store, tmp log files."""
import json, os, sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import intents as it  # noqa: E402
import proactive as pa  # noqa: E402

Z = ZoneInfo("Asia/Shanghai")
REF = datetime(2026, 12, 17, 10, 0, tzinfo=Z)
A1, A2 = "T:codex/019ff45f/1", "T:codex/019ff45f/2"
ITEMS = [(A1, "用户：下周三之前把测评报告交给我，别忘了"), (A2, "用户：等测试通过后再合并分支")]


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setenv("EP_FORWARD_INTENTS", "1")


def model_out():
    return {"intents": [
        {"text": "交测评报告", "quote": "下周三之前把测评报告交给我", "trigger": {"kind": "time", "raw": "下周三之前"}, "anchors": [A1]},
        {"text": "合并分支", "quote": "等测试通过后再合并分支", "trigger": {"kind": "event", "condition": "测试通过", "keywords": ["测试", "通过"]}, "anchors": [A2]},
        {"text": "编造的事", "quote": "用户从没说过这句", "trigger": None, "anchors": [A1]},
        {"text": "没锚点", "quote": "别忘了", "trigger": None, "anchors": []},
        {"text": "时间不在原话", "quote": "别忘了", "trigger": {"kind": "time", "raw": "明天"}, "anchors": [A1]},
    ]}


def test_build_rows_only_user_said_and_deterministic_time():
    b = it.build_rows(model_out(), ITEMS, REF)
    assert len(b["rows"]) == 2 and len(b["rejected"]) == 3
    t = next(r for r in b["rows"] if r["trigger_kind"] == "time")
    assert t["trigger_at"].isoformat().startswith("2026-12-23T23:59:59") and t["trigger_deadline"]
    assert t["trigger_raw"] == "下周三之前"
    e = next(r for r in b["rows"] if r["trigger_kind"] == "event")
    assert e["trigger_keywords"] == ["测试", "通过"]


def test_unparseable_time_becomes_none_not_guessed():
    out = {"intents": [{"text": "x", "quote": "改天再说", "trigger": {"kind": "time", "raw": "改天"}, "anchors": [A1]}]}
    r = it.build_rows(out, [(A1, "改天再说")], REF)["rows"][0]
    assert r["trigger_kind"] == "none" and r["trigger_at"] is None and r["trigger_raw"] == "改天"


def test_extract_and_store_disabled_does_not_call_model(monkeypatch):
    monkeypatch.setenv("EP_FORWARD_INTENTS", "0")
    called = []
    r = it.extract_and_store(ITEMS, lambda s, u: called.append(1), it.MemoryStore(), REF)
    assert r == {"skipped": "disabled"} and not called
    assert it.due_intents(REF, {}, it.MemoryStore()) == []


def test_extract_store_and_due():
    st = it.MemoryStore()
    r = it.extract_and_store(ITEMS, lambda s, u: json.dumps(model_out()), st, REF)
    assert r["inserted"] == 2
    assert it.extract_and_store(ITEMS, lambda s, u: json.dumps(model_out()), st, REF)["inserted"] == 0  # 幂等
    # 到点前取不出；事件条件不满足取不出
    assert it.due_intents(REF + timedelta(days=1), {"text": "无关"}, st) == []
    due = it.due_intents(datetime(2026, 12, 24, 0, 0, tzinfo=Z), {}, st)
    assert [d["text"] for d in due] == ["交测评报告"] and due[0]["due_reason"] == "time"
    ev = it.due_intents(REF, {"text": "今天测试全部通过了"}, st)
    assert [d["text"] for d in ev] == ["合并分支"]
    assert sum(1 for l in st.log if l["action"] == "surfaced") == 2  # 取出留痕


def test_lead_window():
    st = it.MemoryStore()
    it.extract_and_store(ITEMS, lambda s, u: json.dumps(model_out()), st, REF)
    assert it.due_intents(datetime(2026, 12, 22, 12, 0, tzinfo=Z), {}, st, lead=timedelta(days=2))


def test_retire_needs_evidence_and_leaves_trace():
    st = it.MemoryStore()
    it.extract_and_store(ITEMS, lambda s, u: json.dumps(model_out()), st, REF)
    iid = next(r["intent_id"] for r in st.open_rows() if r["trigger_kind"] == "time")
    with pytest.raises(ValueError):
        it.retire(st, iid, "done", [], REF)
    assert it.retire(st, iid, "done", [A2], REF)
    assert st.get(iid)["status"] == "done" and st.get(iid)["status_evidence"] == [A2]
    assert iid in st.rows  # 不删
    assert [l["action"] for l in st.log if l["intent_id"] == iid] == ["created", "done"]
    assert it.due_intents(datetime(2027, 1, 1, tzinfo=Z), {}, st) == [] or all(d["intent_id"] != iid for d in it.due_intents(datetime(2027, 1, 1, tzinfo=Z), {}, st))
    assert not it.retire(st, iid, "cancelled", [A2], REF)  # 已淘汰不重复


def test_closure_from_model_retires_matching_intent():
    st = it.MemoryStore()
    it.extract_and_store(ITEMS, lambda s, u: json.dumps(model_out()), st, REF)
    out = {"intents": [], "closures": [{"about": "测评报告", "reason": "cancelled", "quote": "报告不用交了", "anchors": [A2]}]}
    r = it.extract_and_store(ITEMS, lambda s, u: json.dumps(out), st, REF)
    assert r["retired"] == 1
    assert [x["text"] for x in st.open_rows()] == ["合并分支"]


def test_supersede_links_new_row():
    st = it.MemoryStore()
    it.extract_and_store(ITEMS, lambda s, u: json.dumps(model_out()), st, REF)
    old = next(r for r in st.open_rows() if r["trigger_kind"] == "time")
    new = it.build_rows({"intents": [{"text": "交测评报告", "quote": "改成下周五交", "trigger": {"kind": "time", "raw": "下周五"}, "anchors": [A2]}]},
                        [(A2, "用户：改成下周五交")], REF)["rows"][0]
    assert it.supersede(st, old["intent_id"], new, [A2], REF)
    assert st.get(old["intent_id"])["status"] == "superseded" and st.get(old["intent_id"])["superseded_by"] == new["intent_id"]
    assert new["intent_id"] in [r["intent_id"] for r in st.open_rows()]


# ---------------------------------------------------------------- G5
def cand(kind="intent_due", conf=0.9, key="k", **kw):
    return dict({"kind": kind, "confidence": conf, "dedupe_key": key, "source_ids": [A1]}, **kw)


def test_off_by_default_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("EP_PROACTIVE_MODE", raising=False)
    log = tmp_path / "d.jsonl"
    r = pa.decide([cand()], REF, log_file=str(log))
    assert r["mode"] == "off" and not r["decisions"] and not log.exists()


def test_shadow_logs_every_decision_and_delivers_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("EP_PROACTIVE_MODE", "shadow")
    log = tmp_path / "p" / "d.jsonl"
    r = pa.decide([cand(key="a"), cand(kind="note", key="b"), cand(kind="preload_hint", conf=0.3, key="c")], REF, log_file=str(log))
    rows = pa.read_log(str(log))
    assert len(rows) == 3 and not r["deliver"] and not r["brief"]
    assert [x["tier"] for x in rows] == ["brief", "silent", "preload"]
    assert rows[0]["spoken"] and not rows[0]["delivered"]  # 影子：想说但没发
    assert not rows[1]["spoken"] and rows[1]["reason"]     # 决定不说也落盘


def test_brief_cap_three_and_overflow_logged(tmp_path, monkeypatch):
    monkeypatch.setenv("EP_PROACTIVE_MODE", "shadow")
    cs = [cand(key="k%d" % i, conf=0.7 + i * 0.02) for i in range(5)]
    r = pa.decide(cs, REF, log_file=str(tmp_path / "d.jsonl"))
    spoken = [d for d in r["decisions"] if d["spoken"]]
    assert len(spoken) == 3 and sum(1 for d in r["decisions"] if "上限" in d["reason"]) == 2
    assert {d["dedupe_key"] for d in spoken} == {"k4", "k3", "k2"}


def test_interrupt_requires_separate_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("EP_PROACTIVE_MODE", "live")
    c = cand(urgent=True, conf=0.95)
    r = pa.decide([c], REF, log_file=str(tmp_path / "a.jsonl"))
    d = r["decisions"][0]
    assert d["tier"] == "brief" and d["downgraded_from"] == "interrupt" and d["delivered"]
    monkeypatch.setenv("EP_PROACTIVE_INTERRUPT", "1")
    d = pa.decide([c], REF, log_file=str(tmp_path / "b.jsonl"))["decisions"][0]
    assert d["tier"] == "interrupt" and d["delivered"]


def test_cooldown_silences_repeat(tmp_path, monkeypatch):
    monkeypatch.setenv("EP_PROACTIVE_MODE", "shadow")
    recent = [{"dedupe_key": "k", "spoken": True, "at": (REF - timedelta(hours=1)).isoformat()}]
    d = pa.decide([cand(key="k")], REF, recent, log_file=str(tmp_path / "d.jsonl"))["decisions"][0]
    assert d["tier"] == "silent" and "冷却" in d["reason"]
    old = [{"dedupe_key": "k", "spoken": True, "at": (REF - timedelta(hours=9)).isoformat()}]
    assert pa.decide([cand(key="k")], REF, old, log_file=str(tmp_path / "e.jsonl"))["decisions"][0]["tier"] == "brief"


def test_candidates_from_due_intents():
    st = it.MemoryStore()
    it.extract_and_store(ITEMS, lambda s, u: json.dumps(model_out()), st, REF)
    due = it.due_intents(datetime(2026, 12, 24, tzinfo=Z), {}, st)
    cs = pa.candidates_from_intents(due)
    assert cs[0]["kind"] == "intent_due" and cs[0]["dedupe_key"].startswith("intent:") and cs[0]["source_ids"] == [A1]
