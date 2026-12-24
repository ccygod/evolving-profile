"""What a time phrase means (lib/time_phrases): one implementation, three readers. Sentences are invented."""
import datetime as dt
import importlib.util
import sys
from pathlib import Path

import pytest

from lib import time_phrases
from lib.coverage_intent import TZ, resolve_window

ROOT = Path(__file__).resolve().parents[1]
NOW = dt.datetime(2026, 12, 24, 10, 0, tzinfo=TZ)  # Thursday


def said(text, direction="past"):
    w = time_phrases.window(text, NOW, direction)
    return w and (w.first.isoformat(), w.last.isoformat())


def test_the_api_copy_is_the_same_file():
    """The API is started on its own path, so it carries a copy; edit lib/time_phrases.py and copy it over."""
    copy = ROOT / "api/evolving_profile_api/engine/time_phrases.py"
    assert copy.read_bytes() == (ROOT / "host-adapter/lib/time_phrases.py").read_bytes()


@pytest.mark.parametrize("text, first, last", [
    ("8月到10月的客户", "2026-08-01", "2026-10-31"), ("8–10月的客户", "2026-08-01", "2026-10-31"),
    ("8 、9、10 月份的客户", "2026-08-01", "2026-10-31"), ("2026 年 8 月、9 月和 10 月", "2026-08-01", "2026-10-31"),
    ("2026年10月中旬至11月中旬", "2026-10-11", "2026-11-20"), ("10月中下旬的投标", "2026-10-11", "2026-10-31"),
    ("11 月 19 至 20 日", "2026-11-19", "2026-11-20"), ("12-01 至 12-10 的记录", "2026-12-01", "2026-12-10"),
    ("2024–2026 年", "2024-01-01", "2026-12-31"), ("去年11月到今年1月", "2025-11-01", "2026-01-31"),
    ("周一到周三的会", "2026-12-21", "2026-12-23"), ("昨天、今天的改动", "2026-12-23", "2026-12-24"),
    ("第四季度的项目", "2026-10-01", "2026-12-31"), ("上半年的客户", "2026-01-01", "2026-06-30"),
    ("月初定的方案", "2026-12-01", "2026-12-10"), ("11月第一周", "2026-11-02", "2026-11-08"),
    ("最近一周", "2026-12-17", "2026-12-24"), ("这一个月做了什么", "2026-11-24", "2026-12-24"),
    ("今年1月份到现在", "2026-01-01", "2026-12-24"), ("12月10日后下载的", "2026-12-10", "2026-12-24"),
    ("上周一共做了几件事", "2026-12-14", "2026-12-20"), ("上周日志", "2026-12-14", "2026-12-20"),
    ("最近改了什么，2026-11-01 到 2026-11-05 的", "2026-11-01", "2026-11-05"),
])
def test_windows_of_the_past(text, first, last):
    assert said(text) == (first, last)


def test_direction_is_an_argument_not_a_second_set_of_rules():
    assert said("周五") == ("2026-12-18",) * 2 and said("周五", "future") == ("2026-12-25",) * 2
    assert said("3月") == ("2026-03-01", "2026-03-31") and said("3月", "future") == ("2027-03-01", "2027-03-31")
    assert said("12月5日", "future") == ("2027-12-05",) * 2 and said("12月5日", "near") == ("2026-12-05",) * 2
    # a recall query looks back, unless it is about a plan
    assert said("周五聊了什么", "auto") == ("2026-12-18",) * 2 and said("周五的安排", "auto") == ("2026-12-25",) * 2


@pytest.mark.parametrize("text", [
    "升级到 2.10.12 版", "耗时 1.4–1.9 秒", "预算 3.5-4.2 万", "5月3号楼的图纸", "去2号楼", "第三章和第12条", "共 12 条",
    "报告_2026-12-10.pdf 发我", "/srv/2026-12-10/a.md 看看", "把 https://example.com/2026/12/10/x 总结一下",
    "比分 3-1 到 5-2", "第 7-12 页", "每周三的例会", "每周一到周三", "用了 3 个月的时间", "7 天的待办", "上周期的数据",
    "今日头条", "最近邻搜索", "最近一次备份", "3月工资表", "之前天津的项目", "目前天气", "点击“今天”按钮", "得写上周几",
    "国庆前的方案", "2024年6月之前的记录", "大大大前天", "三万个月前", "",
])
def test_not_a_window(text):
    assert said(text) is None


def test_offsets_point_into_the_original_text():
    text = "Ｑ３ 之後，上個月 ３ 號的紀錄"
    w = time_phrases.window(text, NOW)
    assert text[w.start:w.end] == "上個月 ３ 號" and w.first.isoformat() == "2026-11-03"


def test_the_three_readers_agree(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "events"))
    spec = importlib.util.spec_from_file_location("ep_timeparse_under_test", ROOT / "events/timeparse.py")
    timeparse = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(timeparse)
    monkeypatch.setitem(sys.modules, "ep_timeparse_under_test", timeparse)
    for text in ("昨天", "上周三", "11月5日", "三天前", "上个月3号", "2026-11-05"):
        day = resolve_window(text, NOW)["start"]
        assert said(text, "auto")[0] == day
        assert timeparse.resolve_phrase(text, NOW, "near")["abs"][:10] == day, text
