"""A whole-bank refresh also reads the recent window, so the current state cannot be left out."""

from datetime import UTC, datetime, timedelta

import pytest

from evolving_profile_api.engine.reflect.tools import with_recent_evidence

NOW = datetime(2026, 12, 22, tzinfo=UTC)
SINCE = NOW - timedelta(days=45)


def _row(rid, days):
    return {"id": rid, "text": rid, "mentioned_at": (NOW - timedelta(days=days)).isoformat()}


def _search(main, recent, calls):
    async def search(query, tokens, since):
        calls.append((query, tokens, since))
        if since is None:
            return {"query": query, "count": len(main), "observations": list(main)}
        if isinstance(recent, Exception):
            raise recent
        return {"query": query, "count": len(recent), "observations": list(recent)}

    return search


@pytest.mark.asyncio
async def test_recent_statement_is_added_behind_the_all_time_matches():
    calls = []
    main = [_row("old-long", 95), _row("shared", 10)]
    out = await with_recent_evidence(
        _search(main, [_row("shared", 10), _row("new", 3)], calls), "q", 6000, SINCE
    )
    assert [r["id"] for r in out["observations"]] == ["old-long", "shared", "new"]
    assert out["count"] == 3
    assert calls == [("q", 6000, None), ("q", 2000, SINCE)]


@pytest.mark.asyncio
async def test_old_statement_touched_by_maintenance_is_not_recent():
    out = await with_recent_evidence(_search([_row("a", 95)], [_row("touched", 120)], []), "q", 900, SINCE)
    assert [r["id"] for r in out["observations"]] == ["a"]


@pytest.mark.asyncio
async def test_no_window_means_one_search_and_a_failed_window_keeps_the_main_result():
    calls = []
    out = await with_recent_evidence(_search([_row("a", 95)], [_row("b", 1)], calls), "q", 900, None)
    assert len(calls) == 1 and len(out["observations"]) == 1
    out = await with_recent_evidence(_search([_row("a", 95)], RuntimeError("x"), []), "q", 900, SINCE)
    assert [r["id"] for r in out["observations"]] == ["a"]
