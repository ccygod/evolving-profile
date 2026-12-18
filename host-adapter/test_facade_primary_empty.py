"""ep_find：主通道正常返回却为空、或旧工具标了上游部分失败时，outcome 不报 hit，coverage 写明。"""
from lib import tool_facade


def _run(tool, kind, value, fallback=False):
    return {"tool": tool, "kind": kind, "args": {}, "value": value, "error": None, "fallback": fallback}


FACT_ROW = {"memories": [{"id": "m1", "text": "虚构事实", "confidence": "high"}]}


def test_primary_empty_with_aux_items_is_partial():
    runs = [_run("user_recall", "fact", {"memories": []}),
            _run("search_scenario_summary", "scenario", {"results": [{"id": "s1", "title": "虚构纪要"}]})]
    out = tool_facade._assemble("ep_find", runs, preview_chars=200, check_id=None, planned_kinds=["fact", "scenario"])
    if out["items"]:
        assert out["outcome"] == "partial"
    assert out["coverage"]["primary_empty"]["via"] == ["user_recall"]
    assert out["coverage"]["complete"] is False


def test_primary_hit_unchanged():
    runs = [_run("user_recall", "fact", FACT_ROW)]
    out = tool_facade._assemble("ep_find", runs, preview_chars=200, check_id=None, planned_kinds=["fact"])
    assert out["outcome"] == "hit" and "primary_empty" not in out["coverage"]


def test_primary_timeout_is_not_reported_as_empty():
    runs = [{**_run("user_recall", "fact", None), "timed_out": True}]
    out = tool_facade._assemble("ep_find", runs, preview_chars=200, check_id=None, planned_kinds=["fact"])
    assert "primary_empty" not in out["coverage"] and out["coverage"]["timed_out"] == ["user_recall"]


def test_partial_provider_failure_downgrades_hit():
    runs = [_run("user_research", "fact", {**FACT_ROW, "query_completion": "partial"})]
    out = tool_facade._assemble("ep_find", runs, preview_chars=200, check_id=None, planned_kinds=["fact"])
    assert out["outcome"] == "partial"
    assert out["coverage"]["degraded"] == ["user_research"]
    assert out["coverage"]["by_source"][0]["reason"] == "provider_failure_partial"


def test_resumed_cursor_without_plan_is_unchanged():
    runs = [_run("read_research", "fact", {"memories": []})]
    out = tool_facade._assemble("ep_find", runs, preview_chars=200, check_id=None)
    assert "primary_empty" not in out["coverage"]
