"""Rows dated a day early are moved, everything doubtful is left alone. All data is invented."""
import datetime as dt
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("fix_dates", Path(__file__).with_name("fix-day-early-dates.py"))
fix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fix)
SAID = dt.date(2030, 5, 2)
EARLY = dt.datetime(2030, 5, 1, tzinfo=dt.timezone.utc)


def row(text="会议改期", gist=None, quoted=False, start=EARLY, end=None, event=EARLY, source=""):
    return ("u1", text, gist, quoted, start, end, event, SAID, source)


def test_date_fields_and_written_dates_move_one_day():
    new = fix.correct(row("会议改期 | When: 2030年5月1日（周三） | Involving: 甲", "2030-05-01 决定改期"))
    assert new["occurred_start"] == new["event_date"] == EARLY + dt.timedelta(days=1) and "occurred_end" not in new
    assert new["text"] == "会议改期 | When: 2030年5月2日（周四） | Involving: 甲" and new["model_gist"] == "2030-05-02 决定改期"


def test_quoted_words_and_other_dates_stay():
    new = fix.correct(row("2030年5月1日 的报告 | When: 2030年5月1日", quoted=True))
    assert "text" not in new
    assert fix.correct(row("合同 2030年5月1日 生效 | When: 2030年4月9日", start=None, event=None)) is None
    assert fix.correct(row("到期 | When: 2030年5月10日", start=None, event=None)) is None


def test_what_may_really_be_the_day_before_is_left_alone():
    assert fix.correct(row("昨天开了会")) is None
    assert fix.correct(row(source="5月1日的会")) is None
    assert fix.correct(row(start=EARLY + dt.timedelta(hours=9), event=None)) is None


def test_a_stamp_written_by_a_program_does_not_count_as_naming_the_day():
    assert fix.correct(row(source="[recorded_at 2030-05-01T18:00:00-07:00] 会议改期"))
