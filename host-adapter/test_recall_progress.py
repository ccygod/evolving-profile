import recall
from lib.recall_progress import partial_text

CUT = {"errors": ["escalation:1:TimeoutError('timed out')"], "official_execution_complete": False,
       "coverage_receipt": {"missing": ["counter_evidence", "scope", "unknown_side"]}}


def test_unfinished_search_names_what_is_missing():
    text = partial_text(CUT)
    assert "未完成" in text and "反例与冲突、适用范围" in text and "不代表没有记录" in text
    assert "user_recall" in text and "user_research" in text and "unknown_side" not in text


def test_finished_search_says_nothing():
    assert partial_text(None) == "" == partial_text({"errors": [], "official_execution_complete": True})
    assert partial_text({"errors": [], "official_execution_complete": True, "coverage_receipt": {"missing": ["scope"]}}) == ""


def test_zero_rows_still_carry_the_notice(monkeypatch):
    sent = []
    monkeypatch.setattr(recall, "publish_injection", lambda context, payload, config: sent.append(context) or True)
    recall.publish_empty_injection({}, {}, CUT, [], [])
    recall.publish_empty_injection({}, {}, {}, [], [])
    assert '<ep_recall_status state="partial">' in sent[0] and sent[1] == ""


def test_switch(monkeypatch):
    monkeypatch.setenv("EP_RECALL_PARTIAL_NOTICE", "0")
    assert partial_text(CUT) == ""
