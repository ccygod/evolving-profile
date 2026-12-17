"""B6: backlog protections also guard --apply decisions; same day in Asia/Shanghai.

Review / acceptance fixes, 2026-12-17. Fictional data; test pg0 instance.
"""

from datetime import UTC, datetime, timedelta

import pytest

from evolving_profile_api.engine.memories import supersession_backfill as bf
from evolving_profile_api.engine.memories.source_authority import UNKNOWN_LEGACY
from evolving_profile_api.engine.memories.supersession_adjudicate import backlog_guard
from evolving_profile_api.engine.memories.supersession_rules import CandidatePair, MemoryRow
from evolving_profile_api.engine.task_backend import fq_table

from .test_supersession_db import T0, _clean, _entity, _insert
from .review_fix_helpers import sup


# --------------------------------------------------------------------------- B6


def _timed_pair(t_old, t_new):
    old = MemoryRow("o", "示例产品当前版本 v1.2.0", "world", t_old, UNKNOWN_LEGACY)
    new = MemoryRow("n", "示例产品当前版本 v1.3.0", "world", t_new, UNKNOWN_LEGACY)
    return CandidatePair(old=old, new=new, attribute="version", old_value="v1.2.0", new_value="v1.3.0", shared_subjects=["x"])


def test_b6_same_day_uses_local_calendar():
    # 07:30 and 09:00 Beijing time on one day: different UTC dates, same local day -> conflict
    same_local = _timed_pair(datetime(2026, 7, 1, 23, 30, tzinfo=UTC), datetime(2026, 7, 2, 1, 0, tzinfo=UTC))
    assert backlog_guard(same_local, "version", "v1.2.0", "v1.3.0", "supersede", "r")[0] == "conflict"
    # 23:00 and 01:00 Beijing time: same UTC date, different local days -> version step stands
    two_days = _timed_pair(datetime(2026, 7, 1, 15, 0, tzinfo=UTC), datetime(2026, 7, 1, 17, 0, tzinfo=UTC))
    assert backlog_guard(two_days, "version", "v1.2.0", "v1.3.0", "supersede", "r")[0] == "supersede"
    assert backlog_guard(two_days, "price", "45", "50", "supersede", "r")[0] == "conflict"
    assert backlog_guard(two_days, "price", "45", "50", "coexist", "r") == ("coexist", "r")


@pytest.mark.asyncio
async def test_b6_apply_decisions_runs_the_backlog_guards(memory):
    bank = "test_review_b6"
    pool = await memory._get_pool()
    async with pool.acquire() as conn:
        await _clean(conn, bank)
        a = await _insert(conn, bank, "示例项目总价为45万元", when=T0)
        b = await _insert(conn, bank, "示例项目总价调整为50万元", when=T0 + timedelta(days=3))
        await _entity(conn, bank, "示例项目", [a, b])
        pairs = await bf.load_value_candidates(conn, fq_table, bank)
    result = await bf.apply_decisions(
        pool, fq_table, bank_id=bank,
        decisions=[{"old": a, "new": b, "verdict": "supersede", "reason": "external"}],
        pairs_by_key={(p.old_id, p.new_id): p for p in pairs}, journal=lambda _e: None,
    )
    assert result["superseded"] == 0 and result["conflicts"] == 1  # non-version backlog value: annotated
    async with pool.acquire() as conn:
        assert await sup(conn, a) is None
        await _clean(conn, bank)
