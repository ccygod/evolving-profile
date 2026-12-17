"""前瞻意图 / 主动记忆的钩子调用点（接口预留）。events 侧用假模块；函数签名待与 events 侧最终实现对齐。"""
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import forward_entry as fe  # noqa: E402
from lib.host_fit import fit_injection  # noqa: E402

NOW = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
ROW = {"intent_id": "fi-1", "quote": "下周三要把合同发出去", "trigger_kind": "time", "trigger_at": datetime(2026, 12, 16, 9, 0),
       "due_reason": "time", "overdue_hours": 25.0, "source_ids": ["sess-a#3"]}


class FakeIntents:
    def __init__(self, rows, store="store"):
        self.rows, self.store, self.calls = rows, store, []

    def open_store(self):
        return self.store

    def due_intents(self, now, context, store, lead):
        self.calls.append((context, store))
        return list(self.rows)


class FakeProactive:
    def __init__(self, deliver=True):
        self.deliver, self.decided = deliver, []

    def candidates_from_intents(self, due):
        return [{"dedupe_key": "intent:" + d["intent_id"]} for d in due]

    def read_log(self, path=None, limit=500):
        return []

    def decide(self, candidates, now, recent=None, *, log_file=None):
        self.decided.append(candidates)
        brief = [{"cand": c} for c in candidates] if self.deliver else []
        return {"mode": "x", "decisions": [{}] * len(candidates), "brief": brief, "deliver": self.deliver and bool(candidates)}


def loader(intents=None, proactive=None):
    return lambda name: {"intents": intents, "proactive": proactive}.get(name)


def test_both_off_is_free():
    env = {}
    assert not fe.enabled(env)

    def boom(_name):
        raise AssertionError("must not load anything when both switches are off")
    assert fe.due_block("s", "p", env=env, loader=boom) == ("", {"forward": False, "proactive": "off", "due": 0, "injected": False})


def test_due_block_has_source_basis_and_cap():
    intents = FakeIntents([ROW] * 5)
    text, receipt = fe.due_block("s", "合同", env={"EP_FORWARD_INTENTS": "1"}, now=NOW, loader=loader(intents))
    assert text.startswith("<evolving_profile_due_intents>") and text.endswith("</evolving_profile_due_intents>")
    assert text.count("\n- ") == fe.MAX_ITEMS
    assert "依据：到点" in text and "已逾期 25.0 小时" in text and "sess-a#3" in text and "下周三要把合同发出去" in text
    assert receipt["due"] == 5 and receipt["injected"] and intents.calls[0][0]["text"] == "合同"
    assert len(text) <= fe.MAX_BLOCK_CHARS


def test_missing_module_store_or_exception_is_silent():
    env = {"EP_FORWARD_INTENTS": "1"}
    assert fe.due_block("s", "p", env=env, loader=loader())[0] == ""
    text, receipt = fe.due_block("s", "p", env=env, loader=loader(FakeIntents([ROW], store=None)))
    assert text == "" and receipt["skipped"] == "no_store_factory"

    def raising(_name):
        raise RuntimeError("x")
    text, receipt = fe.due_block("s", "p", env=env, loader=raising)
    assert text == "" and receipt["error"] == "RuntimeError"


def test_shadow_only_calls_decide_and_never_changes_injection():
    proactive = FakeProactive()
    env = {"EP_FORWARD_INTENTS": "1", "EP_PROACTIVE_MODE": "shadow"}
    text, receipt = fe.due_block("s", "p", env=env, now=NOW, loader=loader(FakeIntents([ROW]), proactive))
    assert text == "" and len(proactive.decided) == 1 and receipt["proactive_decisions"] == 1


def test_live_uses_decide_brief_and_respects_no_deliver():
    env = {"EP_FORWARD_INTENTS": "1", "EP_PROACTIVE_MODE": "live"}
    text, _ = fe.due_block("s", "p", env=env, now=NOW, loader=loader(FakeIntents([ROW]), FakeProactive(True)))
    assert "fi-1" not in text and "下周三要把合同发出去" in text
    text, _ = fe.due_block("s", "p", env=env, now=NOW, loader=loader(FakeIntents([ROW]), FakeProactive(False)))
    assert text == ""


def test_loads_events_module_by_path(tmp_path):
    (tmp_path / "intents.py").write_text("MARK = 'ok'\n", encoding="utf-8")
    fe._MODULES.clear()
    module = fe.load_events_module("intents", {"EP_EVENTS_DIR": str(tmp_path)})
    assert module.MARK == "ok"
    fe._MODULES.clear()
    assert fe.load_events_module("nope", {"EP_EVENTS_DIR": str(tmp_path)}) is None
    fe._MODULES.clear()


def injection(due_items=3, memories=40):
    due = "<evolving_profile_due_intents>\n提示\n" + "\n".join(f"- 事项{i}｜依据：到点｜来源：s#{i}（核对）" + "字" * 100 for i in range(due_items)) + "\n</evolving_profile_due_intents>"
    card = '<evolving_profile_handoff_card source="episode_v1" reason="post_compact">\n不许做的事\n</evolving_profile_handoff_card>'
    mem = "<evolving_profile_memories>\n" + "\n".join(f"<evolving_profile_memory_packet>\n- 候选{i}" + "文" * 150 + "\n</evolving_profile_memory_packet>" for i in range(memories)) + "\n</evolving_profile_memories>"
    route = '<evolving_profile_memory_route check_id="c">\n路由\n</evolving_profile_memory_route>'
    return "\n".join([card, due, mem, route])


def test_host_fit_governs_due_block_below_handoff_card():
    text = injection()
    fitted, report = fit_injection(text, len(text) - 200)
    assert report["fits"]
    assert "handoff_card" in fitted and "memory_route" in fitted  # 交接卡与路由永不丢
    for limit in (len(text) - 400, 1500, 900):
        fitted, report = fit_injection(text, limit)
        assert report["fits"] and len(fitted) <= limit
        assert "evolving_profile_handoff_card" in fitted
    # 缩短发生在整块去掉之前，且去掉发生在候选之后
    steps = fit_injection(text, 1500)[1]["steps"]
    assert "due_intents_short" in steps
    if "due_intents_dropped" in steps:
        assert steps.index("due_intents_dropped") > steps.index("due_intents_short")
