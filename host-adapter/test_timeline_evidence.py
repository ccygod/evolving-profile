"""The timeline filter judges a system's history; it must not empty the packet of an ordinary request."""
import recall

OUTLINE = [{"id": "a", "text": "此前设计了面向高校教师的AI培训课程大纲，包含多个专题。"},
           {"id": "b", "text": "教师AI培训课前通过问卷了解学员基础，并据此调整内容。"}]


def ids(items):
    return [item["id"] for item in items]


def test_an_earlier_work_and_a_new_one_is_not_a_timeline():
    kept, rejected = recall.filter_timeline_evidence(
        "之前不是做过一个给高校老师培训的大纲吗？用TTI Skill生图做的。现在还要发一个给中小学老师的培训。", OUTLINE)
    assert ids(kept) == ["a", "b"] and rejected == []


def test_a_system_history_still_drops_what_shows_no_stage():
    rows = [{"id": "stage", "text": "Hermes 记忆系统已完成迁移，正式切换到新架构。"},
            {"id": "chat", "text": "用户询问 Hermes 是什么。"}]
    kept, rejected = recall.filter_timeline_evidence("Hermes 记忆系统从最初到现在的演变时间线", rows)
    assert ids(kept) == ["stage"] and ids(rejected) == ["chat"]


def test_when_nothing_shows_a_stage_the_relevant_records_stay():
    rows = [{"id": "chat", "text": "用户询问 Hermes 是什么。"}]
    kept, rejected = recall.filter_timeline_evidence("Hermes 记忆系统从最初到现在的演变时间线", rows)
    assert ids(kept) == ["chat"] and rejected == []
