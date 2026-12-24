"""覆盖意图（lib/coverage_intent）：时间窗解析、盘点与定位问法识别、穷举指令。

夹具是虚构问法或对真实问法句式的虚构改写（保留触发分支的句式特征），不含任何真实提问原文。"""
import datetime as dt
import unittest

from lib.coverage_intent import TZ, detect, instruction, resolve_window, weak_hint

NOW = dt.datetime(2026, 11, 21, 10, 0, tzinfo=TZ)  # Saturday


class CoverageIntentTest(unittest.TestCase):
    def window(self, text):
        return (resolve_window(text, NOW) or {}).get("start"), (resolve_window(text, NOW) or {}).get("end")

    def test_explicit_range(self):
        self.assertEqual(self.window("2026-11-15 到 2026-11-21"), ("2026-11-15", "2026-11-21"))
        self.assertEqual(self.window("11月15日到21日"), ("2026-11-15", "2026-11-21"))

    def test_month_range_rolls_to_previous_year_when_future(self):
        self.assertEqual(self.window("8–10月"), ("2026-08-01", "2026-10-31"))
        self.assertEqual(self.window("12月份"), ("2025-12-01", "2025-12-31"))

    def test_relative_in_beijing_time(self):
        self.assertEqual(self.window("本周"), ("2026-11-16", "2026-11-21"))
        self.assertEqual(self.window("上周"), ("2026-11-09", "2026-11-15"))
        self.assertEqual(self.window("上个月"), ("2026-10-01", "2026-10-31"))
        self.assertEqual(self.window("梳理 1 个月的工作"), ("2026-10-21", "2026-11-21"))
        self.assertEqual(self.window("昨天"), ("2026-11-20", "2026-11-20"))

    def test_open_ended_range_runs_to_today(self):
        # Regression: "从11月1号到现在" used to resolve to 11-01..11-01 (single day).
        for text in ("从11月1号到现在所有做的事情", "11月1日至今做了哪些", "11月1号以来的工作",
                     "从11月1号开始梳理", "2026-11-01到现在的工作", "11月1号截至目前做了什么"):
            self.assertEqual(self.window(text), ("2026-11-01", "2026-11-21"), text)
        self.assertEqual(resolve_window("从11月1号到现在所有做的事情", NOW)["expression"], "11月1号到现在")

    def test_hao_suffix_range(self):
        # Regression: 号 was not accepted as a day suffix in explicit ranges.
        self.assertEqual(self.window("11月1号到11月5号做了什么"), ("2026-11-01", "2026-11-05"))
        self.assertEqual(self.window("11月15号到21号"), ("2026-11-15", "2026-11-21"))

    def test_single_day_and_future_date_stay_single(self):
        self.assertEqual(self.window("11月1号做了什么"), ("2026-11-01", "2026-11-01"))
        # Asked in November, "12月1号到现在" can only mean last December; never a reversed (start > end) window.
        self.assertEqual(self.window("12月1号到现在"), ("2025-12-01", "2026-11-21"))
        # A list of what was done has nothing to list for days that have not come.
        self.assertEqual(self.window("明天要做的工作"), (None, None))

    def test_instruction_requests_large_pages(self):
        # Regression: page size defaulted to 10, so a month inventory took 400+ calls.
        for text in ("从11月1号到现在所有做的事情，梳理一下", "之前涉及园艺课程提纲是哪个对话来着"):
            out = instruction(detect(text, NOW))
            self.assertIn('"limit": 200', out, text)
            self.assertIn('"max_output_chars": 60000', out, text)
        out = instruction(detect("从11月1号到现在所有做的事情，梳理一下", NOW))
        self.assertIn('"start_date": "2026-11-01"', out)
        self.assertIn('"end_date": "2026-11-21"', out)

    def test_detect_routes_inventory_and_windows(self):
        self.assertIsNotNone(detect("麻烦梳理 1 个月来的工作情况", NOW))
        self.assertIsNotNone(detect("虚构课题甲做过哪些工作，全部列出", NOW))
        self.assertIsNotNone(detect("上周和客户聊了哪些", NOW))

    def test_locator_questions_route_to_session_inventory(self):
        for text in ("之前涉及园艺课程提纲是哪个对话来着", "用EP快速找一下之前写的园艺和插花课程的提纲放哪了",
                     "上次那个报价表放在哪了", "我们什么时候聊过 GB10 的采购"):
            c = detect(text, NOW)
            self.assertIsNotNone(c, text)
            self.assertTrue(c["locator"], text)
        text = instruction(detect("之前涉及园艺课程提纲是哪个对话来着", NOW))
        self.assertIn('"group_by": "session"', text)
        self.assertIn("不要只给语义最相近的一个", text)

    def test_detect_ignores_self_contained_prompts(self):
        for text in ("帮我翻译这句话", "今天天气怎么样", "把这个函数改一下", "这个月", "这个变量放哪个文件比较好"):
            self.assertIsNone(detect(text, NOW), text)

    def test_instruction_names_exhaustive_and_dates(self):
        text = instruction(detect("本周做了什么", NOW))
        self.assertIn("ep_exhaustive_search", text)
        self.assertIn("2026-11-16", text)


if __name__ == "__main__":
    unittest.main()


class DateVersusNumberTest(unittest.TestCase):
    """小数区间、版本号、比例、计量不是日期（线上误判："重写 1.4–1.9 秒" 被读成 1 月 4 日到 1 月 9 日）。"""

    def window(self, text):
        return resolve_window(text, NOW)

    def test_decimal_ranges_with_units_are_not_dates(self):
        for text in ("实测一次重写 1.4–1.9 秒", "耗时 1.4-1.9 倍", "延迟 2.1~2.8 ms", "占比 3.5-4.2%", "体积 1.2-1.8GB",
                     "做了 1.5-3 万元的预算", "评分 4.1–4.8 分", "约 2.5-3.5 个月后", "共 1.1-1.9 版"):
            self.assertIsNone(self.window(text), text)
            self.assertIsNone(detect(text + "，帮我整理一下方案", NOW), text)

    def test_versions_scores_and_ratios_are_not_dates(self):
        for text in ("升级到 v1.4-1.9 之间的版本", "模型 GPT 5.2-5.3 对比", "比分 3-1 到 5-2", "命中率 3/5 到 4/5",
                     "IP 192.168.1.1-5", "12-17", "3/5", "版本 11.3.2-11.3.5"):
            self.assertIsNone(self.window(text), text)

    def test_dotted_range_needs_date_context(self):
        self.assertEqual((self.window("从 11.15 到 11.21 做了什么") or {}).get("start"), "2026-11-15")
        self.assertEqual((self.window("2026年的 1.4–1.9 之间做了什么") or {}).get("start"), "2026-01-04")
        self.assertEqual((self.window("11.15-11.21 之间的会话") or {}).get("start"), "2026-11-15")
        self.assertIsNone(self.window("重写 1.4–1.9"))

    def test_slash_and_hyphen_dates(self):
        self.assertEqual((self.window("11-15到11-21 做了什么") or {}).get("end"), "2026-11-21")
        self.assertEqual((self.window("11/15~11/21 的工作") or {}).get("end"), "2026-11-21")
        self.assertIsNone(self.window("比例 3/5 到 7"))

    def test_single_date_guards(self):
        self.assertIsNone(self.window("去 5月3号楼 看看"))
        self.assertIsNone(self.window("版本号 1.5月份"))
        self.assertEqual(self.window("2026-12-10 那天做了什么")["start"], "2026-12-10")
        self.assertIsNone(self.window("编号 12026-12-10"))

    def test_duration_phrases_are_not_windows(self):
        for text in ("这个功能花了 3 个月的时间", "用了 2 周的时间", "每 3 天的备份", "第 3 天的数据", "最近邻搜索", "今日头条的方案", "上周期的数据"):
            self.assertIsNone(self.window(text), text)
        self.assertIsNotNone(self.window("最近 3 个月做了什么"))
        self.assertIsNotNone(self.window("梳理 3 个月的工作"))
        self.assertIsNotNone(self.window("近 3 月内做的事"))

    def test_month_duration_prefix(self):
        self.assertEqual(self.window("近3月内的项目")["end"], "2026-11-21")  # 时长，不是 3 月份
        self.assertEqual(self.window("3月份的项目")["start"], "2026-03-01")

    def test_the_online_false_positive_no_longer_routes_exhaustive(self):
        self.assertIsNone(detect("实测一次重写 1.4–1.9 秒，这个结果说明什么工作量", NOW))


class QuotedContentTest(unittest.TestCase):
    REPORT = ('<agent-message from="abc123"> [Subagent hand-back] The text below is the final report. '
              '2026-12-10 盘点了所有会话，梳理出本周的工作 </agent-message>')

    def test_pure_subagent_report_is_weak_not_strong(self):
        c = detect(self.REPORT, NOW)
        self.assertEqual(c["strength"], "weak")
        self.assertIn("agent-message", c["quoted_kinds"])
        self.assertIn("不是用户本轮的要求", weak_hint(c))

    def test_user_words_after_quoted_block_stay_strong(self):
        c = detect(self.REPORT + " 帮我梳理上周做了哪些工作", NOW)
        self.assertEqual(c["strength"], "strong")

    def test_user_words_without_trigger_plus_quoted_trigger_is_weak(self):
        c = detect('<pasted_content id="1">梳理一下 2026-12-10 做了什么</pasted_content id="1"> 你觉得它对吗', NOW)
        self.assertEqual(c["strength"], "weak")

    def test_other_session_message_counts_as_user_text(self):
        c = detect('<cross-session-message from="x"> 梳理上周做了哪些工作 </cross-session-message>', NOW)
        self.assertEqual(c["strength"], "strong")

    def test_unclosed_wrapper_is_quoted_and_plain_text_unchanged(self):
        self.assertEqual(detect("<task-notification> 梳理上周做了哪些工作", NOW)["strength"], "weak")
        self.assertEqual(detect("梳理上周做了哪些工作", NOW)["strength"], "strong")

    def test_long_fence_is_quoted_short_fence_is_not(self):
        long_fence = "```\n" + "梳理上周做了哪些工作 " * 40 + "\n```"
        self.assertEqual(detect("看看这段输出 " + long_fence, NOW)["strength"], "weak")
        self.assertEqual(detect("梳理上周做了哪些工作 ```x = 1```", NOW)["strength"], "strong")


def test_more_ways_of_saying_when():
    import datetime as dt
    from lib.coverage_intent import resolve_window
    now = dt.datetime(2026, 12, 24, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    cases = {"上上周做了什么": ("2026-12-07", "2026-12-13"), "大前天聊了啥": ("2026-12-21", "2026-12-21"),
             "去年12月的工作": ("2025-12-01", "2025-12-31"), "12月上旬都干了哪些事": ("2026-12-01", "2026-12-10"),
             "12月中旬干了哪些": ("2026-12-11", "2026-12-20"), "前天和昨天做了什么": ("2026-12-22", "2026-12-23"),
             "上周三聊了什么": ("2026-12-16", "2026-12-16"), "昨晚做了什么": ("2026-12-23", "2026-12-23"),
             "半年内的项目": ("2026-06-24", "2026-12-24"), "11月做过哪些方案": ("2026-11-01", "2026-11-30"),
             "上上个月的客户": ("2026-10-01", "2026-10-31"), "上个月底的会": ("2026-11-21", "2026-11-30"),
             "等两天再说": None, "3月工资": None, "再过几天就好": None, "上周期表": None, "礼拜天气": None}
    for text, want in cases.items():
        got = resolve_window(text, now)
        assert ((got["start"], got["end"]) if got else None) == want, text
