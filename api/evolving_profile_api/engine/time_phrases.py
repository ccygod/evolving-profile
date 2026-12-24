"""What a Chinese time phrase means. The one place that decides it.

Three readers used to have their own rules and disagreed on 14 of 36 common phrases: the inventory window
(coverage_intent), the recall window (api engine) and the reminder date (events/timeparse). They now differ
only in the arguments they pass:

    direction="past"     history: "周三" / "12月" is the latest one that has begun
    direction="future"   deadlines and reminders: the next one
    direction="near"     the nearest one (this week's for 周三): a dated note about something done
    direction="auto"     a recall query: past, unless the sentence is about a plan; then the nearest one
    bare_day=True        also read "15号" alone; only for text already known to be a time phrase

Conventions, the same for every reader:
  * both ends of a window are whole days and both are included; "today" is the day of ``ref``, which the
    caller gives in EP's time zone (Asia/Shanghai);
  * "最近 N 天" goes back N full days and includes today, so "最近一周" asked on the 6th starts on the 30th;
    months and years are calendar ones;
  * "本周" / "今年" is the whole period; a reader that lists the past cuts it at today itself;
  * "X 以前" has no beginning and "明天起" no end: they are found, but give no window.

Numbers that are not dates (versions, amounts, "2号楼", ratios, file names, links) are refused here, so the
guards protect every reader. Languages other than Chinese are the recall engine's business (dateparser).

Pure functions, standard library only. api/evolving_profile_api/engine/time_phrases.py is a verbatim copy
(the API is installed and started on its own); host-adapter/test_time_phrases.py fails when they differ.
"""
from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import date, datetime, time, timedelta
from typing import NamedTuple

# ---- vocabulary -------------------------------------------------------------------------------------------
_TRADITIONAL = str.maketrans("週禮個兩幾後這過來現倆內間號當數開時鐘鍾頭點", "周礼个两几后这过来现俩内间号当数开时钟钟头点")
_S = r"[ \t]{0,2}"
_NUM = r"(?:\d+|[零〇○一二两俩三四五六七八九十百千万廿卅]+)"
_PAIR = r"(?:一两|[两二]三|三两|三四|四五|五六|六七|七八|八九|九十)"
_AMOUNT = rf"(?:{_PAIR}(?![十百千万])|{_NUM}|[几数半])"
_UNIT = r"(?:小时|钟头|分钟|天|日|周|星期|礼拜|月|年)"
_MONTH = r"(?:十[一二]?|[一二三四五六七八九]|1[0-2]|0?[1-9])"
_DAY = r"(?:3[01]|[0-2]?\d|三十一?|二十[一二三四五六七八九]?|廿[一二三四五六七八九]?|卅一?|十[一二三四五六七八九]?|[一二两三四五六七八九])"
_WEEK = r"(?:周|星期|礼拜)"
_WHICH = r"(?P<which>上上|大上|上|下下|大下|下|这|本|当)(?:一个|个|一)?"
_YEAR = (r"(?:(?P<year>\d{4}|[零〇○o一二三四五六七八九]{4})" + _S + r"年(?!级)|(?P<ryear>大后年|明年|后年|今年|本年度?|当年|去年|大前年|前年"
         r"|[上下]一?个?年度|[上下]一?年(?!级)|前一年))")
_PHASE = r"(?P<phase>[上中下]旬|上中旬|中下旬|月?(?:初(?![中级步始])|[底末尾])|月?中(?![了过学小国心间]))"
_WEEKDAY = (r"(?P<wd>一(?![共直些般样定起])|[二三四五六]|日(?![程志报常])|天(?![气天])|[1-7])(?![个\d期周年月])")
_SEP = r"(?:" + _S + r"(?:到|至|[-~～—–]+)" + _S + r"|(?:开始|起)?[，, ]?(?:一直)?(?:截止|截至)(?:时间)?(?:到|至)?" + _S + ")"

_DAY_WORDS = {"大大前天": -4, "大前天": -3, "前天": -2, "昨天": -1, "昨日": -1, "今天": 0, "今日": 0, "本日": 0, "当天": 0, "当日": 0,
              "明天": 1, "明日": 1, "后天": 2, "大后天": 3, "大大后天": 4,
              "前晚": -2, "前夜": -2, "昨晚": -1, "昨夜": -1, "昨早": -1, "今晚": 0, "今早": 0, "今晨": 0, "今夜": 0,
              "明早": 1, "明晚": 1, "明晨": 1, "明夜": 1}
# 当天 points back at a day named before it, so it is today only when nothing precedes it.
_DAY_WORD = (r"(?P<dw>(?<!大)大大前天|(?<!大)大前天|(?<![大之以目空])前天(?![气津空])|昨[天日晚夜早]|今天(?![气津])|今日(?!头条|报|新闻)|本日(?!志)|^当[天日]"
             r"|今[晚早晨夜](?!报)|明天(?!津)|明日(?!方舟|之后|香)|明[早晚晨夜]|(?<!大)大大后天|(?<!大)大后天"
             r"|(?<![大小明以之今最然先])后天(?!免疫|性|[天气津])|(?<![之以目提])前[晚夜])")
# A period word that is the beginning of another word: 上周|杰伦, 今年|糕, 本月|饼.
_NOT_WEEK = r"(?!期|边|转(?![账发告交])|刊|岁|杰伦|星驰|末|几)"
_NOT_MONTH = r"(?!亮|饼|球|经(?![费营历过手理济])|嫂|薪|牙|光|色|票|台|食|子|租|供)"
_NOT_YEAR = r"(?!糕|轮|龄|货|夜|级|兽|画|薪|费|限)"

# ---- what is not a time ------------------------------------------------------------------------------------
_EXT = r"(?:md|pdf|xlsx?|docx?|pptx?|png|jpe?g|gif|svg|py|jsonl?|zip|html?|txt|mp[34]|log|csv|ya?ml|sh)"
_NOT_PROSE = re.compile(
    r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s)）\]」”\"'<>\u4e00-\u9fff]+"                     # links
    r"|(?<![\w.])(?:~|\.{1,2})?/(?:[\w.\-]+/)+[\w.\-]*"                                # absolute paths
    r"|[A-Za-z_][\w.\-]*(?:/[\w.\-]+){2,}"                                             # relative paths
    rf"|(?:(?![的了把发看在从给])[\w\-.()（）])+\.{_EXT}(?![A-Za-z0-9])", re.I)        # file names
_COUNTED = re.compile(     # what follows a bare pair of numbers when they are amounts
    r"\s*(?:秒|毫秒|微秒|ms\b|sec\b|s\b|分钟|分(?!钟)|min\b|小时|时(?![间候])|h\b|倍|万|千|亿|元|块|刀|美元|%|％|‰|°|"
    r"GB|MB|KB|TB|G\b|M\b|K\b|题|条|个|次|版|级|行|页|轮|名|人|台|张|度|像素|px|x\b|×|折|段|项|份|套|只|位|岁|"
    r"公里|米|cm|mm|kg|斤|吨|天|周|年|月(?![份初末底内])|星期|tokens?|字|分段|帧|fps|qps|节|章|课时)", re.I)
_DATE_PREP = re.compile(r"(?:从|自|自从|于|在|截至|截止|到|至|期间|since|from|between|until|during|on)\s*$", re.I)
_DATE_NOUN = re.compile(r"\s*(?:之间|期间|这段|前后|当天|那天|的(?:会话|对话|记录|工作|进展|情况|内容|聊天|日志|提交))")
_SENTENCE = re.compile(r"[。！？!?；;\n]")
_YEAR_NEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_NUMBERED = re.compile(r"(?:楼|线|机|店|仓|院|门|库|柜|口|位|桌|箱|窗|包|馆|厅|室|井)")     # 5月3号楼
_NUMBERED_DAY = re.compile(rf"{_S}{_DAY}号{_NUMBERED.pattern}")
_SPENT = re.compile(r"(?:用了|花了|历时|约|共|持续|大概|差不多|每|第|隔|整整|满|超过|不到|将近|需要|耗时|等了|跑了|才|仅|只|为期)\s*$")
_LISTING = re.compile(r"(?:梳理|盘点|汇总|总结|回顾|复盘|统计|整理|查查?|看看?|列出)[^，。,；;]{0,6}$")
_REPEATED = re.compile(r"(?:每|各|隔|逐)(?:一个|个|一)?\s*")
_MONTH_MONEY = r"(?!\s*(?:工资|[活薪均供付租费息收销]))"
_NEAREST_IS_NOT_RECENT = r"(?!邻|似|点|公里|距离|路径|的(?:一[个家条]|那[个家]|地铁|车站|医院|餐|店|加油站))"
_HOW_MANY_TIMES = r"(?!\s*[这那]?\s*(?:(?:\d+|[一两二三四五六七八九十几])\s*(?:次|条|个|回|批|版|场|轮|篇|份|封|位)|[次回]))"
_QUOTES = {"“": "”", '"': '"', "「": "」", "『": "』", "‘": "’", "'": "'"}
_LABEL = re.compile(r"今[天日]|明[天日]|昨[天日]|后天|接下来|未来|最近|本周|本月")
_PLANNING = re.compile(r"安排|计划|打算|提醒|日程|要做|要去|要交|去哪(?!了)|截止|方便|预约|见面|约(?=周|明天|下)|暂定|定在|改成|改到|即将|预计")

# ---- suffixes ----------------------------------------------------------------------------------------------
_SINCE = re.compile(r"份?" + _S + r"(?:以来|至今|迄今|(?:一直)?(?:到|至|截至|截止到?)" + _S
                    + r"(?:现在|目前|今天|今日|此刻|当前|如今|今(?![年晚日天]))(?:为止)?|开始|起(?![床来草飞]))")
_AFTER = re.compile(r"份?" + _S + r"(?:以后|之后|后(?![端台期面续天年来]))")
_BEFORE = re.compile(r"份?" + _S + r"(?:以前|之前|前(?![后端台期面往景几两一二三四五六七八九十\d]|提(?![到过交出醒的及])))")
_WITHIN = re.compile(r"份?" + _S + r"(?:以内|之内|内(?![容部存网置]))")
_CLOCK = re.compile(r"[ ，,]*(?P<p>凌晨|清晨|早上|早晨|上午|中午|下午|傍晚|晚上|夜里)?\s*(?P<h>\d{1,2}|[零一二两三四五六七八九十]{1,3})\s*"
                    r"(?:点|:|：|时)\s*(?P<half>半)?(?P<mi>\d{1,2})?\s*分?")


class Phrase(NamedTuple):
    """One time phrase: ``text[start:end]`` names the days ``first``..``last``."""
    start: int
    end: int
    first: date
    last: date
    grain: str = "day"            # minute, day, week, month, quarter, half, year, range
    at: datetime | None = None    # the exact moment, for hours and minutes
    edge: str = ""                # since, after, before, within
    dated: bool = False           # carries its own year
    spans: bool = False           # "A 到 B": both ends were said
    vague: bool = False           # "最近": the length is our choice
    relative: bool = False        # measured from today
    point: date | None = None     # the day it stands for when one day is needed

    @property
    def has_window(self) -> bool:
        return self.edge not in ("before", "open")


class _Refused(ValueError):
    """The words are a time phrase outside the calendar (三万个月前)."""


# ---- numbers and calendar ----------------------------------------------------------------------------------
_DIGIT = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"〇": 0, "○": 0, "o": 0, "两": 2, "俩": 2}


def number(text: str) -> int | None:
    """'12', '十二', '廿一', '一百' -> int; None when the characters are not one number (三两)."""
    if text.isdigit():
        return int(text)
    text = text.replace("廿", "二十").replace("卅", "三十")
    if not any(c in "十百千万" for c in text):
        return _DIGIT.get(text) if len(text) == 1 else None
    total = section = digit = 0
    seen = False
    for c in text:
        if c in _DIGIT:
            if seen:
                return None
            digit, seen = _DIGIT[c], c not in "零〇○"
        elif c == "万":
            total, section, digit, seen = (total + section + digit) * 10000, 0, 0, False
        else:
            section += (digit or 1) * {"十": 10, "百": 100, "千": 1000}[c]
            digit, seen = 0, False
    return total + section + digit


def _month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def _shift(d: date, n: int, unit: str, half: bool = False) -> date:
    sign = -1 if n < 0 else 1
    if unit in ("天", "日"):
        return d + timedelta(days=n)
    if unit in ("周", "星期", "礼拜"):
        return d + timedelta(days=7 * n)
    if unit == "月":
        return _add_months(d, n) + timedelta(days=15 * sign * half)
    return _add_months(d, 12 * n + 6 * sign * half)


def _which(word: str) -> int:
    return {"上上": -2, "大上": -2, "上": -1, "下": 1, "下下": 2, "大下": 2}.get(word, 0)


def _weekday(c: str) -> int:
    return "一二三四五六日".find(c.replace("天", "日")) if not c.isdigit() else int(c) - 1


def _phase(first: date, phase: str) -> tuple[date, date, date]:
    """(first, last, the day it stands for) of 上旬/初, 中旬/中, 下旬/底 of the month of ``first``."""
    phase = phase.removeprefix("月")
    if phase in ("初", "上旬"):
        return first, first.replace(day=10), first
    if phase == "上中旬":
        return first, first.replace(day=20), first
    if phase == "中下旬":
        return first.replace(day=11), _month_end(first), first.replace(day=11)
    if phase in ("中", "中旬"):
        return first.replace(day=11), first.replace(day=20), first.replace(day=15)
    end = _month_end(first)
    return first.replace(day=21), end, first.replace(day=21) if phase == "下旬" else end


class _Reader:
    """The rules, for one reference moment and direction."""

    def __init__(self, text: str, ref: datetime, direction: str, bare_day: bool):
        self.t, self.ref, self.today = text, ref, ref.date()
        if direction == "auto":
            direction = "near" if _PLANNING.search(text) else "past"
        self.direction, self.bare_day = direction, bare_day

    # -- choosing the year or the week that was left out --
    def pick(self, options: list[tuple[date, date]]) -> tuple[date, date]:
        """``options`` are the same phrase in successive periods, oldest first."""
        if self.direction == "future":
            return next((o for o in options if o[1] >= self.today), options[-1])
        if self.direction == "near":
            return min(options, key=lambda o: (0 if o[0] <= self.today <= o[1] else
                                               min(abs((o[0] - self.today).days), abs((o[1] - self.today).days))))
        return next((o for o in reversed(options) if o[0] <= self.today), options[0])

    def years(self, build) -> tuple[date, date]:
        out = []
        for y in range(self.today.year - 4, self.today.year + 5):      # 2月29日 may be four years away
            try:
                out.append(build(y))
            except ValueError:      # no such day, or a year outside the calendar
                continue
        if not out:
            raise _Refused
        return self.pick(out)

    def year_of(self, m: re.Match) -> int | None:
        if m["year"]:
            y = m["year"]
            return int(y) if y.isdigit() else int("".join(str(_DIGIT[c]) for c in y))
        w = m["ryear"]
        if not w:
            return None
        named = {"今年": 0, "本年": 0, "本年度": 0, "当年": 0, "明年": 1, "后年": 2, "大后年": 3, "去年": -1, "前一年": -1,
                 "前年": -2, "大前年": -3}
        return self.today.year + (named[w] if w in named else -1 if w[0] == "上" else 1)

    # -- one phrase --
    def in_year(self, m: re.Match) -> Phrase | None:
        """2024年…, 去年…: a day, a month or part of it, a quarter, a half, the turn of the year, or all of it."""
        year = self.year_of(m)
        for rx, read in _IN_YEAR:
            k = rx.match(self.t, m.end())
            if k:
                found = read(self, k, year)
                if found:
                    return found._replace(start=m.start(), dated=True)
        if re.compile(_NOT_YEAR).match(self.t, m.end()):
            return Phrase(m.start(), m.end(), date(year, 1, 1), date(year, 12, 31), "year", dated=True)
        return None

    def month_day(self, m: re.Match, year: int | None = None) -> Phrase | None:
        mo, d = number(m["mo"]), number(m["d"])
        if _NUMBERED.match(self.t, m.end()) and m[0].endswith("号") or not mo or not d:
            return None
        if year is None:
            first, _ = self.years(lambda y: (date(y, mo, d),) * 2)
        elif d > calendar.monthrange(year, mo)[1]:
            return None
        else:
            first = date(year, mo, d)
        return Phrase(m.start(), m.end(), first, first)

    def month(self, m: re.Match, year: int | None = None) -> Phrase | None:
        """10月, 10月份, 10月上旬, 11月第一周, 10月最后一周"""
        mo = number(m["mo"])
        if year is None and m.start() and re.search(r"(?:最近|近|过去|前|后|这|未来|持续)\s*$", self.t[max(0, m.start() - 6):m.start()]):
            return None                 # 近3月 is a length
        if _NUMBERED_DAY.match(self.t, m.end()):
            return None                 # 5月3号楼
        k = re.compile(_S + "的?" + _PHASE).match(self.t, m.end())
        if not k and year is None and not re.compile(_NOT_MONTH + _MONTH_MONEY).match(self.t, m.end()):
            return None

        def build(y: int) -> tuple[date, date]:
            first = date(y, mo, 1)
            return _phase(first, k["phase"])[:2] if k else (first, _month_end(first))
        first, last = build(year) if year else self.years(build)
        if k:
            return Phrase(m.start(), k.end(), first, last, point=_phase(first.replace(day=1), k["phase"])[2])
        w = re.compile(_S + "的?" + _S + r"(?:第([一二三四五1-5])个?周|(最后)一?个?周)").match(self.t, m.end())
        if w and w[2]:
            return Phrase(m.start(), w.end(), last - timedelta(days=6), last, "week")
        if w:       # the N-th week that starts in the month
            monday = first + timedelta(days=-first.weekday() % 7 + 7 * (number(w[1]) - 1))
            return Phrase(m.start(), w.end(), monday, monday + timedelta(days=6), "week")
        return Phrase(m.start(), m.end(), first, last, "month")

    def month_list(self, m: re.Match, year: int | None = None) -> Phrase | None:
        """8、9、10月份"""
        months = [int(x) for x in re.findall(r"\d+", m[0])]
        if not all(1 <= x <= 12 for x in months) or months != sorted(set(months)):
            return None

        def build(y: int) -> tuple[date, date]:
            return date(y, months[0], 1), _month_end(date(y, months[-1], 1))
        first, last = build(year) if year else self.years(build)
        return Phrase(m.start(), m.end(), first, last, "month", spans=True)

    def quarter(self, m: re.Match, year: int | None = None) -> Phrase:
        q = number(m["q"]) - 1
        first, last = self.part_of_year(year, 3 * q + 1, 3)
        return Phrase(m.start(), m.end(), first, last, "quarter")

    def half_year(self, m: re.Match, year: int | None = None) -> Phrase:
        first, last = self.part_of_year(year, 1 if m["h"] == "上" else 7, 6)
        return Phrase(m.start(), m.end(), first, last, "half")

    def part_of_year(self, year: int | None, month: int, length: int) -> tuple[date, date]:
        def build(y: int) -> tuple[date, date]:
            return date(y, month, 1), _month_end(date(y, month + length - 1, 1))
        if year is None and self.direction == "near":
            year = self.today.year      # 下半年计划, said in January, is this year's
        return build(year) if year else self.years(build)

    def year_edge(self, m: re.Match, year: int | None = None) -> Phrase:
        start = m["e"] == "初"
        if year is None:
            year = self.today.year + (start and self.direction == "future" and self.today > date(self.today.year, 1, 31))
        mo = 1 if start else 12
        return Phrase(m.start(), m.end(), date(year, mo, 1), date(year, mo, 31), "month",
                      point=date(year, 1, 1) if start else date(year, 12, 31))

    def day_word(self, m: re.Match, year: int | None = None) -> Phrase:
        base = self.today if year is None else _add_months(self.today, 12 * (year - self.today.year))
        d = base + timedelta(days=_DAY_WORDS[m["dw"]])
        return Phrase(m.start(), m.end(), d, d, relative=year is None)

    def two_days(self, m: re.Match) -> Phrase:
        a, b = {"昨今": (-1, 0), "今明": (0, 1), "明后": (1, 2)}[m[1]]
        return Phrase(m.start(), m.end(), self.today + timedelta(days=a), self.today + timedelta(days=b), relative=True)

    def which_month(self, m: re.Match) -> Phrase | None:
        """上个月, 上个月3号, 本月中旬"""
        first = _add_months(self.today.replace(day=1), _which(m["which"]))
        k = re.compile(_S + "的?" + _S + rf"(?P<d>{_DAY})" + _S + "[日号]").match(self.t, m.end())
        if k:
            d = number(k["d"])
            if not d or d > calendar.monthrange(first.year, first.month)[1]:
                return None
            return Phrase(m.start(), k.end(), first.replace(day=d), first.replace(day=d), relative=True)
        k = re.compile(_S + "份?的?" + _PHASE).match(self.t, m.end())
        if k:
            a, b, point = _phase(first, k["phase"])
            return Phrase(m.start(), k.end(), a, b, point=point, relative=True)
        if not re.compile(_NOT_MONTH).match(self.t, m.end()):
            return None
        if m[0].startswith("这一个"):      # 这一个月 is said of the month that ends today; 这个月 of the calendar one
            return Phrase(m.start(), m.end(), _add_months(self.today, -1), self.today, "range", relative=True)
        return Phrase(m.start(), m.end(), first, _month_end(first), "month", relative=True)

    def this_month_phase(self, m: re.Match) -> Phrase:
        a, b, point = _phase(self.today.replace(day=1), m["phase"])
        return Phrase(m.start(), m.end(), a, b, point=point)

    def which_quarter(self, m: re.Match) -> Phrase:
        now = self.today.replace(month=(self.today.month - 1) // 3 * 3 + 1, day=1)
        first = _add_months(now, 3 * (_which(m["which"]) if m["which"] else -1))
        return Phrase(m.start(), m.end(), first, _month_end(_add_months(first, 2)), "quarter", relative=True)

    def which_week(self, m: re.Match) -> Phrase | None:
        """上周, 上周三, 本周末, 上周六日"""
        monday = self.today + timedelta(days=7 * _which(m["which"]) - self.today.weekday())
        k = _WEEKEND.match(self.t, m.end())
        if k:
            return Phrase(m.start(), k.end(), monday + timedelta(days=5), monday + timedelta(days=6), relative=True)
        k = _OF_WEEK.match(self.t, m.end())
        if k:
            d = monday + timedelta(days=_weekday(k["wd"]))
            return Phrase(m.start(), k.end(), d, d, relative=True)
        if not re.compile(_NOT_WEEK).match(self.t, m.end()):
            return None
        return Phrase(m.start(), m.end(), monday, monday + timedelta(days=6), "week", relative=True)

    def bare_weekday(self, m: re.Match) -> Phrase | None:
        """周三, 周末, 周六日"""
        k = _WEEKEND.match(self.t, m.end())
        a, b = (5, 6) if k else (None, None)
        if not k:
            k = _OF_WEEK.match(self.t, m.end())
            if not k:
                return None
            a = b = _weekday(k["wd"])
        monday = self.today - timedelta(days=self.today.weekday())
        options = [(monday + timedelta(days=7 * w + a), monday + timedelta(days=7 * w + b)) for w in (-1, 0, 1)]
        if self.direction == "future":      # said on a Thursday, "周四" is the next one
            options = [o for o in options if o[0] > self.today]
        first, last = options[1] if self.direction == "near" else self.pick(options)
        return Phrase(m.start(), k.end(), first, last)

    def previous(self, m: re.Match) -> Phrase:
        """前一周, 前一个月: the calendar one before this"""
        if m["u"] == "月":
            first = _add_months(self.today.replace(day=1), -1)
            return Phrase(m.start(), m.end(), first, _month_end(first), "month", relative=True)
        monday = self.today - timedelta(days=self.today.weekday() + 7)
        return Phrase(m.start(), m.end(), monday, monday + timedelta(days=6), "week", relative=True)

    # -- lengths of time --
    def amount(self, m: re.Match) -> tuple[int, int, bool] | None:
        """(least, most, and a half) of the number in a length."""
        a, half = m["n"], bool(m["half"] or m.groupdict().get("half2"))
        if a == "半":
            return 0, 0, True
        if a in ("几", "数"):
            return 2, 5, False
        if re.fullmatch(_PAIR, a):
            return (1, 3, half) if a in ("一两", "三两") else (number(a[0]), number(a[1]), half)
        n = number(a)
        return None if n is None else (n, n, half)

    def moment(self, m: re.Match, n: int, half: bool, sign: int) -> datetime:
        n = n + 0.5 * half
        return self.ref + sign * (timedelta(minutes=n) if m["u"] == "分钟" else timedelta(hours=n))

    def length(self, m: re.Match) -> Phrase | None:
        """三天前, 两周后, 半年内, 梳理3个月的…"""
        got = self.amount(m)
        unit, tail = m["u"], m["tail"]
        if got is None or (unit == "月" and not m["ge"] and m["n"] not in ("两", "俩", "几", "半", "数") and not re.fullmatch(_PAIR, m["n"])):
            return None                 # 3月前 is about March
        if unit == "年" and re.fullmatch(r"\d{4}", m["n"]) and int(m["n"]) < 2500:
            return None
        lo, hi, half = got
        before = self.t[max(0, m.start() - 6):m.start()]
        clock = unit in ("小时", "钟头", "分钟")
        ago, later = tail.endswith("前"), tail.endswith("后")
        if ago or later:
            sign = -1 if ago else 1
            if clock:
                at = self.moment(m, lo, half, sign)
                return Phrase(m.start(), m.end(), at.date(), at.date(), "minute", at, relative=True)
            if ago and m["n"] in ("两三", "二三"):       # said loosely: one to three
                lo = 1
            if unit == "月" and ago and m["n"] in ("几", "数", "两三", "二三", "一两", "三两"):
                days = sorted(self.today - timedelta(days=30 * n) for n in (lo, hi))
            else:
                days = sorted(_shift(self.today, sign * n, unit, half) if n else self.half_unit(unit, sign) for n in (lo, hi))
            edge = "before" if ago and len(tail) > 1 and re.fullmatch(_NUM, m["n"]) else ""
            if later and re.compile("(?:起|开始)").match(self.t, m.end()):
                edge = "open"
            return Phrase(m.start(), m.end(), days[0], days[-1], edge=edge, relative=True)
        if _SPENT.search(before):
            return None
        if tail == "的" and not _LISTING.search(self.t[max(0, m.start() - 12):m.start()]):
            return None                 # 7 天的待办 is a length, 梳理 7 天的工作 a window
        return self.rolling(m, hi, half, 1 if self.direction == "future" else -1, "within")

    def rolling(self, m: re.Match, n: int, half: bool, sign: int, edge: str = "") -> Phrase:
        """The ``n`` units up to today, or from today on."""
        if m["u"] in ("小时", "钟头", "分钟"):
            at = self.moment(m, n, half, sign)
            other = at.date()
        else:
            at, other = None, _shift(self.today, sign * n, m["u"], half) if n else self.half_unit(m["u"], sign)
        first, last = sorted((self.today, other))
        return Phrase(m.start(), m.end(), first, last, "minute" if at else "range", at, edge, relative=True, point=last if sign > 0 else first)

    def half_unit(self, unit: str, sign: int) -> date:
        if unit == "月":
            return self.today + timedelta(days=15 * sign)
        if unit == "年":
            return _add_months(self.today, 6 * sign)
        return self.today

    def counted(self, m: re.Match) -> Phrase | None:
        """最近三天, 过去半年, 这两天, 前几天, 未来一周"""
        got = self.amount(m)
        if got is None:
            return None
        lo, hi, half = got
        lead, unit = m["lead"], m["u"]
        if m["more"]:
            half = True
        if hi == 1 and not half and (lead == "这" and unit != "年" or lead == "前" and unit not in ("天", "日")):
            return None                 # 这一周, 前一个月: calendar periods
        if lead == "前" and hi == 1 and not half:
            yesterday = self.today - timedelta(days=1)
            return Phrase(m.start(), m.end(), yesterday, yesterday, relative=True)
        if lead == "前" and unit in ("天", "日") and m["n"] in ("两", "二", "俩", "几", "数"):
            lo, hi = (2, 5) if m["n"] in ("几", "数") else (1, 3)
            return Phrase(m.start(), m.end(), _shift(self.today, -hi, unit), _shift(self.today, -lo, unit), relative=True)
        if lead == "前" and m["n"] in ("几", "数") and unit != "年":
            days = 7 if unit != "月" else 30
            return Phrase(m.start(), m.end(), self.today - timedelta(days=5 * days), self.today - timedelta(days=2 * days), relative=True)
        ahead = lead in ("未来", "接下来", "往后", "今后")
        return self.rolling(m, hi, half, 1 if ahead else -1)

    def lately(self, m: re.Match) -> Phrase:
        return Phrase(m.start(), m.end(), self.today - timedelta(days=13), self.today, "range", vague=True, relative=True)

    def iso(self, m: re.Match) -> Phrase | None:
        try:
            d = date(int(m["y"]), int(m["mo"]), int(m["d"]))
        except ValueError:
            return None
        return Phrase(m.start(), m.end(), d, d, dated=True)

    def iso_month(self, m: re.Match) -> Phrase | None:
        first = date(int(m["y"]), int(m["mo"]), 1)
        return Phrase(m.start(), m.end(), first, _month_end(first), "month", dated=True)

    def year_range(self, m: re.Match) -> Phrase | None:
        a, b = int(m[1]), int(m[2])
        return Phrase(m.start(), m.end(), date(a, 1, 1), date(b, 12, 31), "year", dated=True, spans=True) if a < b else None

    def month_range(self, m: re.Match, year: int | None = None) -> Phrase | None:
        """8–10月, 2026年10-11月"""
        a, b = int(m[1]), int(m[2])
        if not 1 <= a <= 12 or not 1 <= b <= 12 or not re.compile(_MONTH_MONEY).match(self.t, m.end()):
            return None
        if a > b and year is None:
            return None
        first = date(year, a, 1) if year else self.years(lambda y: (date(y, a, 1), _month_end(date(y, b, 1))))[0]
        return Phrase(m.start(), m.end(), first, _month_end(date(first.year + (b < a), b, 1)), "month", spans=True)

    def numeric_range(self, m: re.Match) -> Phrase | None:
        """11-15到11-21, 11.15–11.21: only where the words around say these are dates."""
        a, sep1, b, link, c, sep2, d = m.groups()
        full = (link.strip() in ("到", "至", "~", "～") and sep2 and "." not in (sep1, sep2)
                and (max(int(b), int(d)) > 12 or all(len(x) == 2 for x in (a, b, c, d))))
        if _COUNTED.match(self.t, m.end()) or not (full or self.date_context(m)):
            return None
        mo, mo2 = int(a), int(c or a)
        first, _ = self.years(lambda y: (date(y, mo, int(b)),) * 2)
        try:
            last = date(first.year + (mo2 < mo), mo2, int(d))
        except ValueError:
            return None
        return Phrase(m.start(), m.end(), first, last, "range", spans=True) if first <= last else None

    def date_context(self, m: re.Match) -> bool:
        if _DATE_PREP.search(self.t[max(0, m.start() - 8):m.start()]) or _DATE_NOUN.match(self.t, m.end()):
            return True
        left = max((k.end() for k in _SENTENCE.finditer(self.t, 0, m.start())), default=0)
        right = _SENTENCE.search(self.t, m.end())
        return bool(_YEAR_NEAR.search(self.t[left:m.start()] + " " + self.t[m.end():right.start() if right else len(self.t)]))

    def day_alone(self, m: re.Match) -> Phrase | None:
        d = number(m["d"])
        if not self.bare_day or not d or _NUMBERED.match(self.t, m.end()):
            return None
        options = []
        for n in (-1, 0, 1, 2):
            first = _add_months(self.today.replace(day=1), n)
            if d <= calendar.monthrange(first.year, first.month)[1]:
                options.append((first.replace(day=d),) * 2)
        first, _ = self.pick(options)
        return Phrase(m.start(), m.end(), first, first)

    # -- a phrase with what follows it --
    def one(self, pos: int) -> Phrase | None:
        for rx, read in _RULES:
            m = rx.match(self.t, pos)
            if m:
                found = read(self, m)
                if found:
                    return found
        return None

    def second(self, a: Phrase, pos: int) -> Phrase | None:
        """The end of "A 到 …": it may leave out what A already said (6月5日到8日, 周一到周三)."""
        k = _DAY_ONLY.match(self.t, pos)
        if k and a.grain == "day":
            d = number(k["d"])
            first = a.last.replace(day=1)
            if not d or d > calendar.monthrange(first.year, first.month)[1]:
                return None
            return Phrase(pos, k.end(), first.replace(day=d), first.replace(day=d))
        k = _WEEKDAY_ONLY.match(self.t, pos)
        if k and a.grain == "day" and re.search(_WEEK, self.t[a.start:a.end]):
            d = a.first + timedelta(days=(_weekday(k["wd"]) - a.first.weekday()) % 7)
            return Phrase(pos, k.end(), d, d)
        b = _Reader(self.t[pos:], self.ref, self.direction, False).one(0)      # what precedes it is the "到"
        b = b and b._replace(start=b.start + pos, end=b.end + pos)
        if b and not b.dated and not b.relative and b.grain in ("day", "month", "week") and not re.match(_WEEK, self.t[pos:]):
            # the first such date on or after A
            for _ in range(3):
                if b.first >= a.first:
                    break
                b = b._replace(first=_add_months(b.first, 12), last=self.same_end(b, 12))
            while _add_months(b.first, -12) >= a.first:
                b = b._replace(first=_add_months(b.first, -12), last=self.same_end(b, -12))
        return b

    @staticmethod
    def same_end(b: Phrase, months: int) -> date:
        moved = _add_months(b.last, months)
        return _month_end(moved) if b.last == _month_end(b.last) else moved

    def read(self, pos: int) -> Phrase | None:
        """The phrase at ``pos`` with its range, list and suffix."""
        a = self.one(pos)
        if a is None:
            return None
        if not a.vague and not a.edge:
            k = _RANGE.match(self.t, a.end)
            b = self.second(a, k.end()) if k else None
            if b and b.edge != "before":
                return a._replace(end=b.end, first=min(a.first, b.first), last=max(a.last, b.last), grain="range",
                               spans=True, dated=a.dated or b.dated, point=None, edge="")
            while True:     # 8月、9月、10月;  前天和昨天
                k = _AND.match(self.t, a.end)
                b = self.second(a, k.end()) if k else None
                if not b or b.grain != a.grain or b.vague or b.edge:
                    break
                a = a._replace(end=b.end, first=min(a.first, b.first), last=max(a.last, b.last), point=None)
        return self.suffix(a)

    def suffix(self, a: Phrase) -> Phrase:
        if a.edge == "within" or a.edge == "open" or a.vague:
            return a
        k = _SINCE.match(self.t, a.end)
        if k:
            if a.first > self.today:
                return a._replace(end=k.end(), edge="open")
            return a._replace(end=k.end(), last=self.today, edge="since", grain="range")
        if a.edge:
            return a
        k = _AFTER.match(self.t, a.end)
        if k:
            if a.last >= self.today:
                return a._replace(end=k.end(), edge="open")
            return a._replace(end=k.end(), last=self.today, edge="after", grain="range")
        k = _BEFORE.match(self.t, a.end)
        if k:
            return a._replace(end=k.end(), edge="before")
        k = _WITHIN.match(self.t, a.end)
        return a._replace(end=k.end(), edge="within") if k else a


def _rx(pattern: str) -> re.Pattern:
    return re.compile(pattern)


_NO_NUMBER_BEFORE = r"(?<![\d.\-/A-Za-z_])(?<!\d[~～—–])"
_WEEKEND = _rx(rf"(?:末(?!端|尾)|{_WEEK}?[六6](?:\s*(?:和|及|与|、)\s*{_WEEK}?)?[日天7](?![程志报常]))")
_OF_WEEK = _rx(rf"{_WEEK}?{_WEEKDAY}")
_DAY_ONLY = _rx(rf"(?P<d>{_DAY})" + _S + "[日号]")
_WEEKDAY_ONLY = _rx(rf"{_WEEK}?{_WEEKDAY}(?![天次日点])")
_RANGE = _rx(_SEP)
_AND = _rx(_S + r"(?:和|、|跟|以及|及|与|，|,)?" + _S)

_MONTH_DAY = _rx(rf"{_NO_NUMBER_BEFORE}(?P<mo>{_MONTH})" + _S + "月" + _S + rf"(?P<d>{_DAY})(?:" + _S + rf"[日号]|(?={_SEP}(?:{_MONTH}" + _S + rf"月" + _S + rf")?{_DAY}" + _S + "[日号]))")
_MONTH_ONLY = _rx(rf"{_NO_NUMBER_BEFORE}(?P<mo>{_MONTH})" + _S + "月份?")
_MONTH_LIST = _rx(rf"{_NO_NUMBER_BEFORE}\d{{1,2}}(?:" + _S + "[、,，和]" + _S + r"\d{1,2})+" + _S + "月份?")
_MONTH_RANGE = _rx(rf"{_NO_NUMBER_BEFORE}(\d{{1,2}})" + _S + "(?:到|至|[-~～—–])" + _S + r"(\d{1,2})" + _S + "月(?!" + _S + r"\d)份?")
_QUARTER = _rx(r"第?" + _S + r"(?P<q>[一二三四1-4])" + _S + r"季度")
_QUARTER_IN_YEAR = _rx(r"第?" + _S + r"(?P<q>[一二三四1-4])" + _S + r"季度?")
_HALF = _rx(r"(?P<h>[上下])半年")
_YEAR_EDGE = _rx(r"(?<![本今去前后上下明年\d])年(?P<e>初(?![中级步始])|[底末尾])")
_YEAR_EDGE_IN_YEAR = _rx(r"年?(?P<e>初(?![中级步始])|[底末尾])")
_DAY_WORD_RX = _rx(_DAY_WORD)

_IN_YEAR = (
    (_rx(_S + "的?" + _S + _MONTH_DAY.pattern.replace(_NO_NUMBER_BEFORE, "")), _Reader.month_day),
    (_rx(_S + r"的?" + _S + _MONTH_LIST.pattern.replace(_NO_NUMBER_BEFORE, "")), _Reader.month_list),
    (_rx(_S + _MONTH_RANGE.pattern.replace(_NO_NUMBER_BEFORE, "")), _Reader.month_range),
    (_rx(_S + "的?" + _S + _MONTH_ONLY.pattern.replace(_NO_NUMBER_BEFORE, "")), _Reader.month),
    (_rx(_S + "的?" + _QUARTER_IN_YEAR.pattern), _Reader.quarter),
    (_rx(_S + "的?" + _HALF.pattern), _Reader.half_year),
    (_rx(_S + _YEAR_EDGE_IN_YEAR.pattern), _Reader.year_edge),
    (_rx(_S + _DAY_WORD), _Reader.day_word),
)
_RULES = (
    (_rx(rf"{_NO_NUMBER_BEFORE}(?P<y>(?:19|20)\d\d)(?P<s>[-/.])(?P<mo>\d{{1,2}})(?P=s)(?P<d>\d{{1,2}})(?!\d|[-./]\w|[A-SU-Za-z_]|T\d\d-)"), _Reader.iso),
    (_rx(rf"{_NO_NUMBER_BEFORE}(?P<y>(?:19|20)\d\d)-(?P<mo>0[1-9]|1[0-2])(?![\d\-./A-Za-z_])"), _Reader.iso_month),
    (_rx(rf"{_NO_NUMBER_BEFORE}(\d{{1,2}})([-/.])(\d{{1,2}})(\s*(?:到|至|~|～|—|-|–)\s*)(?:(\d{{1,2}})([-/.]))?(\d{{1,2}})(?!\d|[.\-/]\d)"), _Reader.numeric_range),
    (_rx(rf"{_NO_NUMBER_BEFORE}((?:19|20)\d\d)" + _S + "(?:到|至|[-~～—–])" + _S + r"((?:19|20)\d\d)" + _S + "年(?!级)"), _Reader.year_range),
    (_rx(rf"{_NO_NUMBER_BEFORE}{_YEAR}"), _Reader.in_year),
    (_MONTH_DAY, _Reader.month_day),
    (_MONTH_LIST, _Reader.month_list),
    (_MONTH_RANGE, _Reader.month_range),
    (_rx(r"(?P<lead>最近|(?<![附将接靠临贴走])近|过去|这|(?<![以之目提])前|未来|接下来|往后|今后)的?" + _S + rf"(?P<n>{_AMOUNT})" + _S + r"(?P<ge>个?)(?P<half>半?)" + _S
         + rf"(?P<u>{_UNIT})(?P<more>多?)(?:以内|之内|内(?![容部存网]))?"), _Reader.counted),
    (_rx(rf"(?<![\d.\-零〇一二两俩三四五六七八九十百千万第前后])(?P<n>{_AMOUNT})" + _S + r"(?P<ge>个?)(?P<half>半?)" + _S + rf"(?P<u>{_UNIT})(?P<half2>半?)"
         r"(?P<tail>(?:以|之)?前(?![后端台期面往景]|提(?![到过交出醒的及]))|(?:以|之)?后(?![端台期面续天])|以内|之内|内(?![容部存网置])|以来|来(?=的|，|,|$)|里(?!面)|的)"),
     _Reader.length),
    (_rx(r"前一个?(?P<u>周|星期|礼拜|月)"), _Reader.previous),
    (_rx(rf"(?<![上下大小马]){_WHICH}{_S}月份?"), _Reader.which_month),
    (_rx(rf"(?<![上下大]){_WHICH}季度?(?!节)|前一季度?"), _Reader.which_quarter),
    (_rx(rf"(?<![上下大小晚早一]){_WHICH}{_S}{_WEEK}"), _Reader.which_week),
    (_rx(rf"(?:(?<=[早晚]上)|(?<![上下大小每各隔个\d零一二两三四五六七八九十几半第学周]))(?<!\d ){_WEEK}"), _Reader.bare_weekday),
    (_rx(r"(昨今|今明|明后)两?天"), _Reader.two_days),
    (_DAY_WORD_RX, _Reader.day_word),
    (_rx(_QUARTER.pattern), _Reader.quarter),
    (_rx(r"(?<![年月])" + _HALF.pattern), _Reader.half_year),
    (_YEAR_EDGE, _Reader.year_edge),
    (_MONTH_ONLY, _Reader.month),
    (_rx(r"(?<![年月\d个上下这本])(?P<phase>[上中下]旬|月[初底末尾]|月中(?![了过学小国心间]))"), _Reader.this_month_phase),
    (_rx(rf"最近{_NEAREST_IS_NOT_RECENT}{_HOW_MANY_TIMES}|近期|近来(?!源)|这段时间|这阵子|这些天"), _Reader.lately),
    (_rx(rf"(?<![\d.\-第零一二三四五六七八九十])(?P<d>{_DAY})" + _S + "[日号]"), _Reader.day_alone),
)
_START = _rx(r"\d+|[中零〇○一二两俩三四五六七八九十百千万廿卅去今明前后大上下这本当昨最近过未接往半几数周星礼年月第每各隔逐]")
_BLANK = "\u25a0"


def _normal(text: str) -> str:
    """Full-width and traditional forms folded one to one (offsets hold), links, paths and file names blanked."""
    folded = "".join(n if len(n := unicodedata.normalize("NFKC", c)) == 1 else c for c in text) if not text.isascii() else text
    return _NOT_PROSE.sub(lambda m: _BLANK * len(m[0]), folded.translate(_TRADITIONAL))


def find(text: str, ref: datetime, direction: str = "past", bare_day: bool = False) -> list[Phrase]:
    """Every time phrase of ``text`` in reading order, resolved against ``ref`` (already in EP's time zone)."""
    t = _normal(text or "")
    out: list[Phrase] = []
    reader = _Reader(t, ref, direction, bare_day)
    pos = 0
    try:
        while m := _START.search(t, pos):
            pos = m.start()
            again = _REPEATED.match(t, pos)
            if again:       # 每周一到周三: a habit, not a date
                habit = _Reader(t[again.end():], ref, direction, False).read(0)
                pos = again.end() + (habit.end if habit else 0)
                continue
            found = reader.read(pos)
            if found is None:
                pos = m.end() if m[0].isdigit() else pos + 1
                continue
            pos = found.end
            # alone in quotes these words name a page or a button (the "今天" page), not a time
            quoted = found.start and found.end < len(t) and _QUOTES.get(t[found.start - 1]) == t[found.end]
            if not (quoted and _LABEL.match(t, found.start)):
                out.append(found)
    except (ValueError, OverflowError):     # 三万个月前: outside the calendar, so no date can be meant
        return []
    return out


def window(text: str, ref: datetime, direction: str = "past") -> Phrase | None:
    """The one window a question asks about: an explicit range first, then the first phrase, then a vague "最近"."""
    named = [p for p in find(text, ref, direction) if p.has_window]
    return next((p for p in named if p.spans), None) or next((p for p in named if not p.vague), None) or (named[0] if named else None)


def clock_after(text: str, pos: int) -> tuple[time, int] | None:
    """The time of day right after a date (下周三|下午3点), and where it ends."""
    m = _CLOCK.match(_normal(text[pos:pos + 40]))
    if not m:
        return None
    h = number(m["h"])
    if h is None or h > 24:
        return None
    if m["p"] in ("下午", "傍晚", "晚上", "夜里") and h < 12 or m["p"] == "中午" and h < 11:
        h += 12
    minute = 30 if m["half"] else int(m["mi"] or 0)
    return (time(h % 24, minute), pos + m.end()) if minute < 60 else None
