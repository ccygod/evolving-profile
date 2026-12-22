from lib import relevance as r


def test_spoken_filler_is_not_a_topic():
    for value in ("，对吧？", "你现在就开", "然后这个", "的意思，", "看看有没有", '<pasted_contentid="'):
        assert not r.topic_bearing(value), value


def test_topics_and_identifiers_stay():
    for value in ("备份保留策略", "把数据库重启", "评测对话纪要", "recall-policy.json", "报销单怎么"):
        assert r.topic_bearing(value), value


def test_filler_alone_admits_nothing(monkeypatch):
    query, memory = "这个颜色太深了，对吧？", "合同周五前寄出，对吧？"
    assert r._independent_hits(query, memory)[0] == []
    assert r._independent_hits("数据库重启之后变慢，对吧？", "上次数据库重启之后内存下降，对吧？")[0]
    monkeypatch.setenv("EP_ADMISSION_FILLER_ANCHORS", "1")
    assert r._independent_hits(query, memory)[0]
