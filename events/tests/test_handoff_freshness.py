"""交接卡说的必须是现在：新的在前、超长时各栏都留最新一条、纪要落后时用工作账本补上之后的回合。"""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import episode_schema as es  # noqa: E402
import handoff as ho  # noqa: E402
import summarize as sm  # noqa: E402

NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)


def a(n):
    return ["T:claude-code/71945006/%d" % n]


def long_doc():
    # 整篇生成：所有条目同一个 updated_at，书写顺序最旧在前
    return es.normalize({
        "project": "p",
        "intent_invariants": [{"kind": "goal", "text": "目标%d" % n, "anchors": a(n)} for n in (3, 14, 78, 109)]
        + [{"kind": "constraint", "text": "子智能体最多 6 个", "anchors": a(32)}],
        "decisions": [{"text": "决定%d" % n + "细节" * 30, "anchors": a(n)} for n in (16, 40, 99)],
        "evidence_anchors": [{"anchor": a(n)[0], "text": "证据"} for n in range(1, 40)],
        "rejected_paths": [],
        "blockers_next": [{"kind": "next", "text": "下一步%d" % n + "细节" * 30, "anchors": a(n)} for n in (32, 78, 101)],
        "timeline": [{"state": "in_progress", "text": "7.0.1 引导正在细化", "anchors": a(79)},
                     {"state": "done", "text": "7.1.0 已发布", "anchors": a(87)}],
        "covered": ["T:claude-code/71945006/%d" % n for n in range(1, 112)],
    }, NOW)


def test_newest_turn_first_even_when_all_stamps_equal():
    c = ho.build_card(long_doc(), 10 ** 6)
    assert [g.rsplit("）", 1)[-1] for g in c["goal"]] == ["目标109", "目标78", "目标14", "目标3"]
    assert "第78轮提出" in c["goal"][1] and "提出" not in c["goal"][0]
    assert c["decisions"][0].startswith("决定99") and c["next_steps"][0].startswith("下一步101")
    assert c["constraints"] == ["子智能体最多 6 个"]


def test_overtaken_in_progress_item_is_kept_but_dated():
    c = ho.build_card(long_doc(), 10 ** 6)
    assert c["progress"] == ["已完成：7.1.0 已发布", "第79轮时进行中，之后未见更新：7.0.1 引导正在细化"]


def test_truncation_keeps_newest_of_every_column_and_sources_only_for_shown_items():
    c = ho.build_card(long_doc(), 420)
    assert c["truncated"]
    assert c["goal"][0] == "目标109" and c["decisions"][0].startswith("决定99")
    assert c["next_steps"][0].startswith("下一步101") and c["progress"] and c["constraints"]
    assert a(5)[0] not in c["source_ids"]   # 只被证据栏引用的回合不占字数


def test_tail_is_shown_first_and_says_how_far_behind():
    tail = {"turns": [{"turn_seq": 136, "request": "全都按你建议的赶紧开工", "answer": "前两项已经上线", "status": "completed"},
                      {"turn_seq": 135, "request": "还有吗", "answer": None, "status": "open"}], "total": 24, "covered_to": 111}
    text = ho.render_card(ho.build_card(long_doc(), 420, tail))
    assert "第 111 轮" in text and "24 轮" in text
    assert "第136轮" in text and "前两项已经上线" in text and "还没有答复" in text
    assert text.index("最近回合") < text.index("当前目标")


def test_card_reads_turns_after_summary(tmp_path):
    (tmp_path / "session/2026-12").mkdir(parents=True)
    doc = long_doc()
    fm = sm.render_front_matter({"level": "session", "key": "claude-code:71945006-66ac", "generated_at": NOW.isoformat()})
    (tmp_path / "session/2026-12/a.md").write_text(fm + "\n" + es.render_text(doc) + es.embed_json(doc), encoding="utf-8")
    seen = []

    def fetch(key, after_turn, after_time):
        seen.append((key, after_turn, after_time))
        return {"turns": [{"turn_seq": 112, "request": "放开注入", "answer": "好", "status": "completed"}], "total": 1, "covered_to": after_turn}
    c = ho.handoff_card("71945006-66ac", str(tmp_path), tail_fetch=fetch)
    assert seen == [("claude-code:71945006-66ac", 111, NOW.isoformat())]
    assert c["recent"][0].startswith("第112轮 用户：放开注入")
    assert ho.handoff_card("71945006-66ac", str(tmp_path))["recent"] == []   # 给了 root 且无注入：不连库


def test_source_rendering_is_compact():
    assert ho._render_sources(["T:c/s/3", "T:c/s/14", "E:abc", "T:c/z/1"]) == "[T:c/s/{3,14}] [E:abc] [T:c/z/1]"
