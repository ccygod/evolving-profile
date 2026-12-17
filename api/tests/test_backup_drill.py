"""备份恢复演练：取代链、归档、墓碑、温层经备份、清空、恢复后逐字段一致。

演练工具 tools/backup_drill.py 在自建隔离 schema 里跑，不碰共享的业务 schema。
"""

import importlib.util
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "tools" / "backup_drill.py"
_SPEC = importlib.util.spec_from_file_location("backup_drill", _PATH)
drill = importlib.util.module_from_spec(_SPEC)
sys.modules["backup_drill"] = drill
_SPEC.loader.exec_module(drill)

pytestmark = pytest.mark.xdist_group(name="backup_restore")


def test_backup_gaps_ignores_non_data_tables():
    live = ["banks", "memory_units", "memory_unit_warm", "superseded_claim_tombstones", "alembic_version", "bank_stats_cache"]
    assert drill.backup_gaps(live, ["banks", "memory_units"]) == ["memory_unit_warm", "superseded_claim_tombstones"]


def test_with_gaps_puts_children_after_their_parent():
    tables = drill.with_gaps(["banks", "memory_units", "unit_entities"], ["memory_unit_warm", "superseded_claim_tombstones"])
    assert tables.index("memory_unit_warm") > tables.index("memory_units")
    assert tables.index("superseded_claim_tombstones") > tables.index("memory_units")
    assert len(tables) == len(set(tables))


def test_compare_reports_lost_rows_and_changed_columns():
    before = {"t": {"a": {"id": "a", "superseded_by_id": "x"}, "b": {"id": "b", "superseded_by_id": None}}}
    after = {"t": {"a": {"id": "a", "superseded_by_id": None}}}
    report = drill.compare(before, after)["t"]
    assert report["lost"] == 1 and report["changed_columns"] == ["superseded_by_id"] and not report["identical"]


@pytest.mark.asyncio
async def test_drill_with_gap_tables_restores_every_field(pg0_db_url):
    result = await drill.run_drill(pg0_db_url, "covered")
    assert result["all_identical"], result["per_table"]
    for table in ("memory_units", "invalidated_memory_units", "superseded_claim_tombstones", "memory_unit_warm"):
        assert result["per_table"][table]["rows_before"] >= 1, table
        assert result["per_table"][table]["identical"], table


@pytest.mark.asyncio
async def test_drill_with_current_list_loses_exactly_the_uncovered_tables(pg0_db_url):
    """现行 BACKUP_TABLES 若还缺新表，演练必须报出丢了且只丢了这些；补齐后本用例自动变成"全部一致"。"""
    result = await drill.run_drill(pg0_db_url, "current")
    lost = {t for t, r in result["per_table"].items() if r["lost"]}
    assert lost == set(result["gap_tables"])
    # 取代指针本身在两种清单下都不丢
    assert result["per_table"]["memory_units"]["identical"]
    assert result["per_table"]["invalidated_memory_units"]["identical"]
