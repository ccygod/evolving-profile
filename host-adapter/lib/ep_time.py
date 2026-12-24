"""EP 统一计日：存储用带时区时间戳（UTC 不动），"哪一天"一律按 Asia/Shanghai 判断。

不依赖进程的 TZ 环境变量或系统时区；时区名可由 EVOLVING_PROFILE_TZ 覆盖。
"""
from __future__ import annotations

import os
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

DEFAULT_TZ_NAME = "Asia/Shanghai"


def tz_name() -> str:
    return (os.environ.get("EVOLVING_PROFILE_TZ") or "").strip() or DEFAULT_TZ_NAME


def tz() -> ZoneInfo:
    try:
        return ZoneInfo(tz_name())
    except Exception:  # 环境变量写错时退回默认，不能让取时间失败
        return ZoneInfo(DEFAULT_TZ_NAME)


def now() -> datetime:
    """带时区的当前时刻（EP 计日时区）。"""
    return datetime.now(tz())


def today(at: datetime | None = None) -> date:
    """EP 计日时区下的"今天"；at 给定时按该时刻换算（naive 视为 EP 时区）。"""
    if at is None:
        return now().date()
    return (at.astimezone(tz()) if at.tzinfo else at).date()


def day_bounds(day: date | None = None) -> tuple[datetime, datetime]:
    """某一天在 EP 计日时区下的 [起, 止) 边界，返回带时区 datetime。"""
    zone = tz()
    day = day or today()
    start = datetime.combine(day, time.min, tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
    return start, end


def format_now(fmt: str = "%Y-%m-%d %H:%M") -> str:
    return now().strftime(fmt)


def day_of(value) -> str:
    """The day a stored time falls on for the owner; "" without a date. Times are stored in UTC, so the first ten
    characters date everything said before 08:00 in Shanghai a day early."""
    at, text = parse(value), str(value or "").strip()
    return at.date().isoformat() if at else text[:10] if re.match(r"\d{4}-\d{2}-\d{2}", text) else ""


def parse(value) -> datetime | None:
    """A stored timestamp in the EP zone; None for a bare date or anything without an offset (there is nothing to convert)."""
    try:
        at = datetime.fromisoformat(str(value or "").strip())
        return at.astimezone(tz()) if at.tzinfo else None
    except (ValueError, OverflowError):
        return None
