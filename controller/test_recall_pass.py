import recall_pass
from lib import semantic_rescue

PLAN = {"coverage_required": True, "memory_action": "focused_recall"}


def starts(plan=PLAN, config=None, foreground=True, transport_limited=False):
    return recall_pass.starts_full(plan, config or {}, foreground=foreground, transport_limited=transport_limited)


def test_only_where_a_second_pass_could_follow():
    assert starts()
    assert not starts({**PLAN, "coverage_required": False})
    assert not starts({**PLAN, "memory_action": "source_first"})
    assert not starts({**PLAN, "explicit_deep_recall": True})
    assert not starts(foreground=False) and not starts(transport_limited=True)
    assert not starts(config={"foregroundCompletionEnabled": False})


def test_full_pass_has_more_rescue_places():
    assert recall_pass.rescue_items({"one_pass": True}) > semantic_rescue.MAX_ITEMS
    assert recall_pass.rescue_items({}) == semantic_rescue.MAX_ITEMS


def test_switch(monkeypatch):
    monkeypatch.setenv("EP_RECALL_ONE_PASS", "0")
    assert not starts()
