"""G4：相对时间由确定性代码解析成绝对时间（默认 Asia/Shanghai）。

模型只负责抽取原话（"下周三""三天后""月底前"），不心算日期；本模块按"参照时刻"（通常是
该回合发生的时间，而不是现在）把原话换算成绝对时间。自带小实现，不依赖 host-adapter 是否可导入。
时区可由 EVOLVING_PROFILE_TZ 覆盖，思路同 host-adapter/lib/ep_time.py。
"""
from __future__ import annotations

import calendar
import os
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

DEFAULT_TZ_NAME = "Asia/Shanghai"
_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6, "末": None}


def tz() -> ZoneInfo:
    name = (os.environ.get("EVOLVING_PROFILE_TZ") or "").strip() or DEFAULT_TZ_NAME
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo(DEFAULT_TZ_NAME)


def cn_int(s: str) -> int | None:
    """阿拉伯数字或中文数字（到 99）转整数。"""
    s = (s or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        a, _, b = s.partition("十")
        tens = _CN_DIGIT.get(a, 1) if a else 1
        if a and a not in _CN_DIGIT:
            return None
        ones = _CN_DIGIT.get(b, 0) if b else 0
        if b and b not in _CN_DIGIT:
            return None
        return tens * 10 + ones
    if len(s) == 1 and s in _CN_DIGIT:
        return _CN_DIGIT[s]
    return None


_NUM = r"[0-9]{1,3}|[零〇一二两三四五六七八九十]{1,3}"
_WD = r"[一二三四五六日天]"

# 顺序即优先级：长的、更具体的在前；匹配后该区间不再被其他规则重复匹配。
_RULES = [
    ("rel_unit", re.compile(r"(?P<n>%s|半)个?(?P<u>小时|分钟|天|日|周|星期|礼拜|个月|月|年)(?:以?后|之后|内)" % _NUM)),
    ("rel_unit_before", re.compile(r"(?P<n>%s)个?(?P<u>小时|分钟|天|日|周|星期|礼拜|个月|月|年)(?:以?前|之前)" % _NUM)),
    ("week_rel", re.compile(r"(?P<w>下下|下|本|这|上上|上)(?:个)?(?:周|星期|礼拜)(?P<d>%s)?" % _WD)),
    ("weekday", re.compile(r"(?<![下本这上])(?:周|星期|礼拜)(?P<d>%s)" % _WD)),
    ("month_edge", re.compile(r"(?P<m>下下个?月|下个?月|本月|这个?月|当月|上个?月)(?P<e>底|末|初|中旬|中|尾)")),
    ("month_bare_edge", re.compile(r"月(?P<e>底|末|初)(?:前|之前|以前|内)?")),
    ("year_end", re.compile(r"年(?:底|末)")),
    ("md", re.compile(r"(?:(?P<y>\d{4})年)?(?P<mo>%s)月(?P<d>%s)[日号]?" % (_NUM, _NUM))),
    ("day_of_month", re.compile(r"(?P<d>%s)[号日]" % _NUM)),
    ("iso", re.compile(r"(?P<y>\d{4})[-/.](?P<mo>\d{1,2})[-/.](?P<d>\d{1,2})")),
    ("day_word", re.compile(r"(?P<w>大后天|后天|明天|明日|明早|明晚|今天|今日|今早|今晚|今夜|昨天|昨日|前天|大前天)")),
]
_TIME_OF_DAY = re.compile(
    r"(?P<p>凌晨|清晨|早上|早晨|上午|中午|下午|傍晚|晚上|夜里)?\s*(?P<h>%s)\s*(?:点|:|：|时)\s*(?P<half>半)?(?P<mi>\d{1,2})?\s*分?" % _NUM)
_END_OF_DAY = time(23, 59, 59)


def _last_day(y: int, m: int) -> int:
    return calendar.monthrange(y, m)[1]


def _add_months(d: date, n: int) -> date:
    idx = d.year * 12 + (d.month - 1) + n
    y, m = divmod(idx, 12)
    m += 1
    return date(y, m, min(d.day, _last_day(y, m)))


def _clock(text: str, after: int) -> time | None:
    """原话紧邻之后（40 字内）的钟点，如"下周三下午3点"。"""
    m = _TIME_OF_DAY.match(text[after:after + 40].lstrip(" ，,"))
    if not m:
        return None
    h = cn_int(m.group("h"))
    if h is None or h > 24:
        return None
    p = m.group("p") or ""
    if p in ("下午", "傍晚", "晚上", "夜里") and h < 12:
        h += 12
    if p == "中午" and h < 11:
        h += 12
    mi = 30 if m.group("half") else int(m.group("mi") or 0)
    if mi > 59:
        return None
    return time(h % 24, mi)


def resolve_text(text: str, ref: datetime) -> list[dict]:
    """找出 text 里的相对/绝对时间短语，按参照时刻 ref 换算。

    返回 [{raw, start, end, abs, precision, kind, deadline}]：
    abs 为 ISO8601（带时区）；precision 为 minute/day/month；deadline 表示原话带"前/之前/内"（截止语义，取当天末）。
    """
    zone = tz()
    ref = ref.astimezone(zone) if ref.tzinfo else ref.replace(tzinfo=zone)
    today = ref.date()
    taken: list[tuple[int, int]] = []
    out: list[dict] = []

    def free(a, b):
        return all(b <= s or a >= e for s, e in taken)

    for kind, rx in _RULES:
        for m in rx.finditer(text):
            a, b = m.span()
            if not free(a, b):
                continue
            res = _resolve_one(kind, m, today, ref, text)
            if res is None:
                continue
            tail = text[b:b + 3]
            deadline = bool(re.match(r"(?:前|之前|以前|内|止|截止)", tail)) or m.group(0).endswith(("前", "内"))
            if deadline and re.match(r"(?:前|之前|以前)", tail):
                b += len(re.match(r"(?:之前|以前|前)", tail).group(0))
            day, prec = res
            clock = _clock(text, b) if prec == "day" and not deadline else None
            if clock is not None:
                dt = datetime.combine(day, clock, tzinfo=zone)
                prec = "minute"
                # 吞掉钟点原话
                mm = _TIME_OF_DAY.match(text[b:b + 40].lstrip(" ，,"))
                b += (len(text[b:b + 40]) - len(text[b:b + 40].lstrip(" ，,"))) + mm.end()
            elif kind == "rel_unit" and res[1] == "minute":
                dt = day  # type: ignore[assignment]
            else:
                dt = datetime.combine(day, _END_OF_DAY if deadline or prec in ("month",) else time(0, 0), tzinfo=zone)
            taken.append((a, b))
            out.append({"raw": text[a:b], "start": a, "end": b, "abs": dt.isoformat(), "precision": prec,
                        "kind": kind, "deadline": deadline})
    out.sort(key=lambda r: r["start"])
    return out


def _resolve_one(kind, m, today: date, ref: datetime, text: str):
    zone = ref.tzinfo
    g = m.groupdict()
    if kind in ("rel_unit", "rel_unit_before"):
        n = 0.5 if g["n"] == "半" else cn_int(g["n"])
        if n is None:
            return None
        sign = 1 if kind == "rel_unit" else -1
        u = g["u"]
        if u in ("小时", "分钟"):
            delta = timedelta(hours=n) if u == "小时" else timedelta(minutes=n)
            return (ref + sign * delta).astimezone(zone), "minute"
        if u in ("天", "日"):
            return today + sign * timedelta(days=int(n)), "day"
        if u in ("周", "星期", "礼拜"):
            return today + sign * timedelta(days=int(n * 7)), "day"
        if u in ("个月", "月"):
            return _add_months(today, sign * int(n)), "day"
        return _add_months(today, sign * 12 * int(n)), "day"
    if kind == "week_rel":
        offs = {"下下": 2, "下": 1, "本": 0, "这": 0, "上": -1, "上上": -2}[g["w"]]
        mon = today - timedelta(days=today.weekday()) + timedelta(weeks=offs)
        d = g["d"]
        if not d:
            return mon, "day"  # 只说"下周"：取该周周一作起点，精度 day
        wd = _WEEKDAY[d]
        return mon + timedelta(days=wd), "day"
    if kind == "weekday":
        wd = _WEEKDAY[g["d"]]
        delta = (wd - today.weekday()) % 7
        return today + timedelta(days=delta or 7), "day"  # 单说"周三"：取之后最近的那个周三（含今天则顺延一周）
    if kind == "month_edge":
        mtxt, e = g["m"], g["e"]
        off = 2 if mtxt.startswith("下下") else 1 if mtxt.startswith("下") else -1 if mtxt.startswith("上") else 0
        first = _add_months(today.replace(day=1), off)
        if e in ("底", "末", "尾"):
            return first.replace(day=_last_day(first.year, first.month)), "day"
        if e == "初":
            return first, "day"
        return first.replace(day=15), "day"
    if kind == "month_bare_edge":
        e = g["e"]
        first = today.replace(day=1)
        if e in ("底", "末"):
            return first.replace(day=_last_day(first.year, first.month)), "day"
        return _add_months(first, 1), "day"
    if kind == "year_end":
        return date(today.year, 12, 31), "day"
    if kind in ("md", "iso"):
        mo = cn_int(g["mo"]) if kind == "md" else int(g["mo"])
        d = cn_int(g["d"]) if kind == "md" else int(g["d"])
        if not mo or not d or not 1 <= mo <= 12:
            return None
        y = int(g["y"]) if g.get("y") else today.year
        if d > _last_day(y, mo):
            return None
        cand = date(y, mo, d)
        if not g.get("y") and cand < today and kind == "md":
            cand = date(y + 1, mo, min(d, _last_day(y + 1, mo)))
        return cand, "day"
    if kind == "day_of_month":
        d = cn_int(g["d"])
        if not d or not 1 <= d <= 31:
            return None
        # "3号"：本月该号还没过就取本月，否则下月；数字过小的歧义（"第3号方案"）由调用方只对模型抽出的原话使用
        y, mo = today.year, today.month
        if d < today.day:
            nxt = _add_months(today.replace(day=1), 1)
            y, mo = nxt.year, nxt.month
        if d > _last_day(y, mo):
            return None
        return date(y, mo, d), "day"
    if kind == "day_word":
        w = g["w"]
        off = {"大后天": 3, "后天": 2, "明天": 1, "明日": 1, "明早": 1, "明晚": 1, "今天": 0, "今日": 0, "今早": 0, "今晚": 0,
               "今夜": 0, "昨天": -1, "昨日": -1, "前天": -2, "大前天": -3}[w]
        return today + timedelta(days=off), "day"
    return None


def resolve_phrase(raw: str, ref: datetime) -> dict | None:
    """解析模型抽出的单条原话；取第一个解析结果。解析不了返回 None（调用方保留原话、不写绝对时间）。"""
    res = resolve_text(raw or "", ref)
    return res[0] if res else None


def annotate_when(item: dict, ref: datetime) -> dict:
    """条目含 when_raw（模型抽的原话）时，由代码写入 when_abs / when_precision；原话保留。不改动已有的 when_abs。"""
    raw = item.get("when_raw")
    if raw and not item.get("when_abs"):
        r = resolve_phrase(raw, ref)
        if r:
            item["when_abs"] = r["abs"]
            item["when_precision"] = r["precision"]
            item["when_deadline"] = r["deadline"]
    return item
