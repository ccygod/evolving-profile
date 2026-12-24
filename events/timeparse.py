"""G4：相对时间由确定性代码解析成绝对时间（默认 Asia/Shanghai）。

模型只负责抽取原话（"下周三""三天后""月底前"），不心算日期；本模块按"参照时刻"（通常是
该回合发生的时间，而不是现在）把原话换算成绝对时间。说法的含义只在 host-adapter/lib/time_phrases.py
里定（与盘点、检索共用一份，按路径加载），这里只把它换成"到期的那一刻"。
时区可由 EVOLVING_PROFILE_TZ 覆盖，思路同 host-adapter/lib/ep_time.py。
"""
from __future__ import annotations

import os
import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from adapters._common import load_message_origin as _load_shared

phrases = _load_shared(name="time_phrases")
DEFAULT_TZ_NAME = "Asia/Shanghai"
_END_OF_DAY = time(23, 59, 59)
_DUE = re.compile(r"(?:为止|截止|止)")


def tz() -> ZoneInfo:
    name = (os.environ.get("EVOLVING_PROFILE_TZ") or "").strip() or DEFAULT_TZ_NAME
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo(DEFAULT_TZ_NAME)


def _day_meant(p, deadline: bool):
    """The one day a phrase stands for: 月底 is the last day, 下周 its Monday, 两周内 the last day allowed."""
    if p.point:
        return p.point
    if p.edge == "within":
        return p.last
    if deadline and p.edge == "before" and p.grain != "day":
        return p.first - timedelta(days=1)      # 下周前 ends when next week begins
    return p.first


def resolve_text(text: str, ref: datetime, direction: str = "future") -> list[dict]:
    """找出 text 里的时间短语，按参照时刻 ref 换算；没说年份或哪一周的按 direction 取（默认将来最近的）。

    返回 [{raw, start, end, abs, precision, kind, deadline}]：
    abs 为 ISO8601（带时区）；precision 为 minute/day/month；deadline 表示原话带"前/之前/内"（截止语义，取当天末）。
    """
    zone = tz()
    ref = ref.astimezone(zone) if ref.tzinfo else ref.replace(tzinfo=zone)
    text = text or ""
    out: list[dict] = []
    for p in phrases.find(text, ref, direction=direction, bare_day=True):
        end = p.end
        due = _DUE.match(text, end)
        # 三天之前 looks back; it limits nothing
        deadline = bool(due) or p.edge == "within" or (p.edge == "before" and p.last >= ref.date())
        precision = "minute" if p.at else "day" if p.point or p.grain in ("day", "week", "range") else "month"
        if p.at and p.edge != "within":
            moment = p.at
        else:
            day, clock = _day_meant(p, deadline), None
            if p.grain == "day" and not deadline:
                clock = phrases.clock_after(text, end)
            if clock:
                end, precision = clock[1], "minute"
            moment = p.at or datetime.combine(day, clock[0] if clock else _END_OF_DAY if deadline else time(0, 0), tzinfo=zone)
        out.append({"raw": text[p.start:end], "start": p.start, "end": end, "abs": moment.isoformat(), "precision": precision,
                    "kind": p.grain, "deadline": deadline})
    return out


def resolve_phrase(raw: str, ref: datetime, direction: str = "future") -> dict | None:
    """解析模型抽出的单条原话；取第一个解析结果。解析不了返回 None（调用方保留原话、不写绝对时间）。"""
    res = resolve_text(raw or "", ref, direction)
    return res[0] if res else None


def annotate_when(item: dict, ref: datetime) -> dict:
    """条目含 when_raw（模型抽的原话）时，由代码写入 when_abs / when_precision；原话保留。不改动已有的 when_abs。"""
    raw = item.get("when_raw")
    if raw and not item.get("when_abs"):
        # "12月5日" on something already done is the nearest one, not next year's
        r = resolve_phrase(raw, ref, "near" if item.get("state") in ("done", "abandoned") else "future")
        if r:
            item["when_abs"] = r["abs"]
            item["when_precision"] = r["precision"]
            item["when_deadline"] = r["deadline"]
    return item
