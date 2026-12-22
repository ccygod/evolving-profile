"""Facts dropped or only kept as unverified are counted on the operation, not just logged."""

import asyncio
from contextlib import asynccontextmanager
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from evolving_profile_api.engine import memory_engine
from evolving_profile_api.engine.operation_metadata import (
    RetainOutcomeAggregate,
    RetainOutcomeMetadata,
    start_source_attribution_counts,
)
from tests.test_source_attribution_guard import extract

ROWS = [{"role": "user", "content": "以后提交前必须让我检查最终文件。"}, {"role": "assistant", "content": "好的，我会先给你看。"}]
GOOD = {"what": "提交前检查", "fact_type": "world", "source_quote": "以后提交前必须让我检查最终文件。",
        "source_role": "user", "source_message_index": 0}  # fmt: skip
BAD = {**GOOD, "what": "编造", "source_quote": "用户说必须立刻删除全部备份。"}


@pytest.mark.asyncio
async def test_unverified_and_rejected_facts_are_counted_across_child_tasks(monkeypatch):
    counts = start_source_attribution_counts()
    await asyncio.gather(asyncio.create_task(extract(ROWS, [GOOD, BAD])), asyncio.create_task(extract(ROWS, [GOOD])))
    assert counts.to_dict() == {"facts_rejected_count": 0, "facts_unverified_count": 1}

    monkeypatch.setenv("EVOLVING_PROFILE_API_RETAIN_KEEP_UNVERIFIED", "false")
    counts = start_source_attribution_counts()
    await extract(ROWS, [GOOD, BAD])
    assert counts.to_dict() == {"facts_rejected_count": 1, "facts_unverified_count": 0}


def test_counts_are_absent_when_nothing_was_checked_and_add_up_in_the_parent():
    assert set(RetainOutcomeMetadata(unit_ids_count=2).to_dict()) == {"unit_ids_count", "extraction_errors_count"}
    parent = RetainOutcomeAggregate()
    parent.add_metadata({"unit_ids_count": 1})
    assert "facts_rejected_count" not in parent.to_outcome_metadata().to_dict()
    parent.add_metadata({"unit_ids_count": 3, "facts_rejected_count": 1, "facts_unverified_count": 0})
    parent.add_metadata({"unit_ids_count": 2, "facts_rejected_count": 0, "facts_unverified_count": 4})
    out = parent.to_outcome_metadata().to_dict()
    assert (out["unit_ids_count"], out["facts_rejected_count"], out["facts_unverified_count"]) == (6, 1, 4)


@pytest.mark.asyncio
async def test_counts_reach_the_operation_row():
    written = []

    class Conn:
        fetchrow = AsyncMock(return_value={"result_metadata": {"document_id": "d"}})
        parse_json = staticmethod(lambda value: value)

        async def execute(self, _sql, _op, payload):
            written.append(json.loads(payload))

    @asynccontextmanager
    async def acquire(_backend):
        yield Conn()

    counts = start_source_attribution_counts()
    counts.add(rejected=2, unverified=3)
    engine = SimpleNamespace(_get_backend=AsyncMock())
    with patch.object(memory_engine, "acquire_with_retry", acquire):
        await memory_engine.MemoryEngine._write_retain_outcome_metadata(engine, str(uuid.uuid4()), [["u1"]], counts)
    assert written == [{"unit_ids_count": 1, "extraction_errors_count": 0, "facts_rejected_count": 2, "facts_unverified_count": 3}]
