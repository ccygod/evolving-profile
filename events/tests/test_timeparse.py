import os, sys
from datetime import datetime
from zoneinfo import ZoneInfo
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import timeparse as tp  # noqa: E402

Z = ZoneInfo("Asia/Shanghai")
REF = datetime(2026, 12, 17, 10, 0, tzinfo=Z)  # 周四


def one(text, ref=REF):
    r = tp.resolve_text(text, ref)
    assert r, text
    return r[0]


def day(text):
    return one(text)["abs"][:10]


def test_next_week_weekday():
    assert day("下周三交付") == "2026-12-23"
    assert day("下下周一") == "2026-12-28"
    assert day("本周五") == "2026-12-18"
    assert day("上周一") == "2026-12-07"


def test_bare_weekday_is_next_occurrence():
    assert day("周三再说") == "2026-12-23"
    assert day("周四") == "2026-12-24"  # 今天就是周四：顺延一周


def test_relative_units():
    assert day("三天后") == "2026-12-20"
    assert day("两周后") == "2026-12-31"
    assert day("一个月后") == "2027-01-17"
    assert one("两小时后")["abs"].startswith("2026-12-17T12:00")
    assert day("3天前") == "2026-12-14"


def test_month_end_and_deadline():
    r = one("月底前提交")
    assert r["abs"].startswith("2026-12-31T23:59:59") and r["deadline"]
    assert day("下月初") == "2027-01-01"
    assert day("下个月底") == "2027-01-31"
    assert day("年底") == "2026-12-31"


def test_day_words_and_clock():
    assert day("明天") == "2026-12-18"
    r = one("后天下午3点开会")
    assert r["abs"].startswith("2026-12-19T15:00") and r["precision"] == "minute"
    assert one("明天上午九点半")["abs"].startswith("2026-12-18T09:30")


def test_month_day_rolls_to_next_year_when_past():
    assert day("3月5日") == "2027-03-05"
    assert day("12月20号") == "2026-12-20"
    assert day("2027-01-02") == "2027-01-02"


def test_year_rollover_and_month_clamp():
    ref = datetime(2026, 1, 31, 9, 0, tzinfo=Z)
    assert tp.resolve_text("一个月后", ref)[0]["abs"][:10] == "2026-02-28"


def test_non_time_text_has_no_result():
    assert tp.resolve_text("没有时间的句子", REF) == []


def test_naive_ref_and_utc_ref_use_shanghai():
    utc = datetime(2026, 12, 16, 17, 0, tzinfo=ZoneInfo("UTC"))  # 上海已是 12-17 01:00
    assert tp.resolve_text("明天", utc)[0]["abs"][:10] == "2026-12-18"
    assert tp.resolve_text("明天", datetime(2026, 12, 17, 10, 0))[0]["abs"][:10] == "2026-12-18"


def test_what_is_already_done_takes_the_nearest_date():
    """已完成条目里的"12月5日"说的是刚过去的那天；以前一律往将来取，写成了明年。"""
    def when(raw, state):
        it = {"when_raw": raw, "state": state}
        tp.annotate_when(it, REF)
        return it.get("when_abs", "")[:10]
    assert when("12月5日", "done") == "2026-12-05"
    assert when("从11月1号到现在", "done") == "2026-11-01"
    assert when("12月5日", "in_progress") == "2027-12-05"


def test_deadlines_end_with_the_period_named():
    assert one("本周内")["abs"].startswith("2026-12-20T23:59:59") and one("本周内")["deadline"]
    assert one("下周前")["abs"].startswith("2026-12-20T23:59:59")
    assert one("两周内")["abs"].startswith("2026-12-31T23:59:59")
    assert not one("3天前")["deadline"]
    assert one("1月5日上午8:30")["abs"].startswith("2027-01-05T08:30")
    assert day("15号") == "2027-01-15"
    assert tp.resolve_text("去2号楼", REF) == [] and tp.resolve_text("第三章", REF) == []


def test_annotate_when_keeps_raw_and_skips_unparseable():
    it = {"text": "x", "when_raw": "下周三"}
    tp.annotate_when(it, REF)
    assert it["when_raw"] == "下周三" and it["when_abs"].startswith("2026-12-23")
    it2 = {"text": "y", "when_raw": "改天"}
    tp.annotate_when(it2, REF)
    assert "when_abs" not in it2
