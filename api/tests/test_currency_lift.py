"""A "how is it now" question must show the newest related memory, not only months-old ones."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from evolving_profile_api.engine.search.currency_lift import KEEP, LIFT, asks_current_state, lift_recent

NOW = datetime(2026, 12, 22, tzinfo=UTC)


def results(ages):
    return [
        SimpleNamespace(
            id=i,
            weight=1.0 - i / 100,
            retrieval=SimpleNamespace(
                occurred_start=None, occurred_end=None, mentioned_at=None if a is None else NOW - timedelta(days=a)
            ),
        )
        for i, a in enumerate(ages)
    ]


@pytest.mark.parametrize(
    "query,expected",
    [
        ("控制台现在的端口是多少", True),
        ("SearXNG 还能用吗", True),
        ("which model is currently used", True),
        ("控制台的端口是多少", False),
        ("九月那次评审说了什么", False),
        ("I know the snowstorm", False),
        (None, False),
    ],
)
def test_cue(query, expected):
    assert asks_current_state(query) is expected


def test_buried_new_value_moves_right_behind_the_head():
    rs = results([120] * 18 + [1] + [120] * 20)
    before = [r.id for r in rs]
    assert lift_recent(rs, NOW) == 1
    assert [r.id for r in rs[:KEEP]] == before[:KEEP]
    assert rs[KEEP].id == 18
    assert sorted(r.id for r in rs) == before  # nothing dropped
    assert [r.weight for r in rs] == sorted((r.weight for r in rs), reverse=True)


def test_displacement_is_bounded():
    rs = results([120] * 10 + [1] * 30)
    assert lift_recent(rs, NOW) == LIFT
    assert [r.id for r in rs].index(5) == 5 + LIFT


def test_no_recent_or_undated_or_short_list_is_left_alone():
    for ages in ([120] * 30, [None] * 30, [120, 120, 120, 1]):
        rs = results(ages)
        assert lift_recent(rs, NOW) == 0
        assert [r.id for r in rs] == list(range(len(ages)))
