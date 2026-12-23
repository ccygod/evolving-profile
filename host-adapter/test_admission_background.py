"""Boundaries that only judge the topic may demote a memory to background, not hide one about the same thing."""
from lib.relevance import _shared_latin_phrases, admission_decision


def decide(query, text, **item):
    return admission_decision(query, {"text": text, "type": "world", **item})


def test_a_quoted_error_message_finds_the_same_error():
    query = "新对话显示“Service is over its limit. Please try another one.”你修一下"
    assert decide(query, "2026-01-02 再次遇到“Service is over its limit”报错。")["decision"] == "qualified"
    assert decide(query, "2026-01-02 更换了办公室的打印机。")["decision"] != "qualified"


def test_attribution_marks_and_short_overlaps_are_not_phrases():
    mark = "Source repetition (not new user testimony): "
    assert _shared_latin_phrases(mark + "甲", mark + "乙") == []
    assert _shared_latin_phrases("please try another", "please try another") == []
    assert _shared_latin_phrases("is over its limit today", "it is over its limits today") == []


def test_document_scope_mismatch_is_background_when_the_subject_matches():
    query = "把“星河学院实训平台”方案第三页的表格标题改一下，正文里提到它的地方同步修改"
    same = decide(query, "星河学院实训平台的预算定为四十万元。")
    assert same["decision"] == "qualified" and same["relevance_strength"] == "weak" and not same["hard_block"]
    other = decide(query, "周末去湖边散步。")
    assert other["decision"] == "rejected_document_change_scope_mismatch"
