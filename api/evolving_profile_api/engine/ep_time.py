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


def today() -> date:
    return now().date()
