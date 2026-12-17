"""A chain A->B, B->C decided in the same batch ends at one current value (C)."""

import uuid
from datetime import timedelta

import pytest

from evolving_profile_api.engine.db_utils import acquire_with_retry
from evolving_profile_api.engine.memories.supersession_pass import PassStats, record_decision
from evolving_profile_api.engine.memories.supersession_rules import CandidatePair, MemoryRow
from evolving_profile_api.engine.task_backend import fq_table

from .test_supersession_db import T0, _clean, _insert

BANK = "test_supersession_chain"


def _row(i, text, when):
    return MemoryRow(id=i, text=text, fact_type="world", known_at=when, authority="legacy_unknown", metadata={})


def _pair(old, new, ov, nv):
    return CandidatePair(old=old, new=new, attribute="price", old_value=ov, new_value=nv, shared_subjects=["示例项目"])


async def _sup(conn, uid):
    v = await conn.fetchval(f"SELECT superseded_by_id FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(uid))
    return str(v) if v else None


@pytest.mark.parametrize("order", ["ab_first", "bc_first"])
@pytest.mark.asyncio
async def test_chain_in_one_batch(memory, order):
    async with acquire_with_retry(await memory._get_backend()) as conn:
        await _clean(conn, BANK)
        a = await _insert(conn, BANK, "示例项目总价为45万元", when=T0)
        b = await _insert(conn, BANK, "示例项目总价调整为50万元", when=T0 + timedelta(days=3))
        c = await _insert(conn, BANK, "示例项目总价调整为55万元", when=T0 + timedelta(days=6))
        ra, rb, rc = (_row(a, "a", T0), _row(b, "b", T0 + timedelta(days=3)), _row(c, "c", T0 + timedelta(days=6)))
        pairs = [_pair(ra, rb, "45", "50"), _pair(rb, rc, "50", "55")]
        if order == "bc_first":
            pairs.reverse()
        stats = PassStats(batch_id="chain-test")
        actions = []
        async with conn.transaction():
            for p in pairs:
                actions.append(
                    await record_decision(conn, fq_table, bank_id=BANK, pair=p, verdict="supersede",
                                          model_reason="r", decided_by="test", batch_id="chain-test", stats=stats)
                )
        decisions = [d["action"] for d in stats.decisions]
        print(order, actions, stats.superseded, await _sup(conn, a), await _sup(conn, b))
        # records agree with what was written
        assert stats.superseded == sum(1 for x in actions if x == "supersede")
        # A4: with B already superseded by C, "B replaces A" attaches A to the current tail C
        # (a successor is always a current row); in written order it is the plain chain A->B->C.
        expected_a = b if order == "ab_first" else c
        assert await _sup(conn, a) == expected_a and await _sup(conn, b) == c and await _sup(conn, c) is None
        await _clean(conn, BANK)


async def _three(conn):
    await _clean(conn, BANK)
    a = await _insert(conn, BANK, "示例项目总价为45万元", when=T0)
    b = await _insert(conn, BANK, "示例项目总价调整为50万元", when=T0 + timedelta(days=3))
    c = await _insert(conn, BANK, "示例项目总价调整为55万元", when=T0 + timedelta(days=6))
    rows = (_row(a, "a", T0), _row(b, "b", T0 + timedelta(days=3)), _row(c, "c", T0 + timedelta(days=6)))
    return (a, b, c), rows


async def _decide(conn, pair, stats):
    return await record_decision(conn, fq_table, bank_id=BANK, pair=pair, verdict="supersede",
                                 model_reason="r", decided_by="test", batch_id="chain-test", stats=stats)


@pytest.mark.asyncio
async def test_second_verdict_on_an_already_superseded_row_extends_the_chain(memory, monkeypatch):
    monkeypatch.delenv("EVOLVING_PROFILE_API_SUPERSESSION_CHAIN", raising=False)
    async with acquire_with_retry(await memory._get_backend()) as conn:
        (a, b, c), (ra, rb, rc) = await _three(conn)
        stats = PassStats(batch_id="chain-test")
        assert await _decide(conn, _pair(ra, rb, "45", "50"), stats) == "supersede"
        # the model also says C replaces A: A already points at B, so the missing link is B -> C
        assert await _decide(conn, _pair(ra, rc, "45", "55"), stats) == "supersede"
        assert stats.superseded == 2
        assert await _sup(conn, a) == b and await _sup(conn, b) == c and await _sup(conn, c) is None
        # a repeat of a verdict whose value the chain already reaches writes nothing and says so
        assert await _decide(conn, _pair(ra, rc, "45", "55"), stats) == "skipped:already_chained"
        assert stats.decisions[-1]["written"] is False and stats.decisions[-1]["intended"] == "supersede"
        assert stats.superseded == 2
        await _clean(conn, BANK)


@pytest.mark.asyncio
async def test_switches_restore_the_old_record(memory, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_API_SUPERSESSION_CHAIN", "0")
    async with acquire_with_retry(await memory._get_backend()) as conn:
        (a, b, c), (ra, rb, rc) = await _three(conn)
        stats = PassStats(batch_id="chain-test")
        await _decide(conn, _pair(ra, rb, "45", "50"), stats)
        assert await _decide(conn, _pair(ra, rc, "45", "55"), stats) == "skipped:already_superseded"
        assert await _sup(conn, b) is None  # no chain extension with the switch off
        monkeypatch.setenv("EVOLVING_PROFILE_API_SUPERSESSION_HONEST_ACTION", "0")
        assert await _decide(conn, _pair(ra, rc, "45", "55"), stats) == "supersede"  # the old (misleading) label
        await _clean(conn, BANK)
