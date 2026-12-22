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


def test_go_ahead_wording_does_not_recall_old_go_aheads():
    query = "全都按你建议的赶紧开工"
    for memory in ("按你建议的来，给最高权限", "那就赶紧开工吧", "你建议的都做"):
        assert r._independent_hits(query, memory)[0] == [], memory
    # 接上文里的真主题照常命中
    assert r._independent_hits(query + "（接上文：旧会话批量改写限量）", "旧会话批量改写要限量，免得占满额度")[0]


def test_year_and_paste_label_are_not_topics():
    assert not r.topic_bearing("2026")
    assert not r.topic_bearing("pasted_contentid")
    assert r.topic_bearing("2026年度申报")
    assert r.topic_bearing("qwen3.7")
