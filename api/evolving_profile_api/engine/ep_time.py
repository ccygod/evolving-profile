"""EP 计日时区（与 host-adapter/lib/ep_time.py 同一约定的精简版）：Asia/Shanghai，可由 EVOLVING_PROFILE_TZ 覆盖。"""
from __future__ import annotations

import os
from datetime import date, datetime
from zoneinfo import ZoneInfo


def tz() -> ZoneInfo:
    name = (os.environ.get("EVOLVING_PROFILE_TZ") or "").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("Asia/Shanghai")


def now() -> datetime:
    return datetime.now(tz())


def local(at: datetime) -> datetime:
    """The same moment on the clock of the person. A sender may write it in any zone: read as written, 09:00 in Shanghai
    sent as 17:00-08:00 is dated the day before. A time without a zone stays as it is."""
    return at.astimezone(tz()) if at.tzinfo else at


def today() -> date:
    return now().date()
