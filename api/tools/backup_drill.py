#!/usr/bin/env python3
"""备份、清空、恢复演练：造含取代链的数据，走管理命令的备份与恢复，再逐字段比对。

只在它自己新建的隔离 schema 里干活（建、造数、备份、清空、恢复、比对、删除），从不碰目标库的
业务 schema。默认拒绝生产库：要求 --expect-db 与 current_database() 一致，且库名不得是
``evolving_profile``。读不到测试库时什么也不做。

    python tools/backup_drill.py --dsn postgresql://.../ep_drill_test --expect-db ep_drill_test
    python tools/backup_drill.py ... --tables current   # 只用现行 BACKUP_TABLES，演示缺口

两组表清单各演练一遍：
  current  现行 ``admin.cli.BACKUP_TABLES``（7.0 之前的清单）。
  covered  现行清单加上缺口表（``superseded_claim_tombstones``、``memory_unit_warm``）。
输出每张表在恢复后与演练前逐字段是否一致，以及丢失的行数。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PRODUCTION_DB_NAMES = {"evolving_profile"}
# 迁移账本和可再生缓存，演练与 test_admin_backup_restore 的豁免口径一致
NON_DATA_TABLES = {"alembic_version", "bank_stats_cache"}
# 新表必须排在它依赖的父表之后（恢复按顺序复制，清空按逆序）
AFTER = {"memory_unit_warm": "memory_units", "superseded_claim_tombstones": "memory_units"}


def backup_gaps(schema_tables, backup_tables) -> list[str]:
    """库里有、备份清单里没有的持久表（恢复会丢）。"""
    return sorted(set(schema_tables) - set(backup_tables) - NON_DATA_TABLES)


def with_gaps(backup_tables, gaps) -> list[str]:
    """把缺口表插到各自父表之后，保持外键顺序。"""
    tables = list(backup_tables)
    for gap in gaps:
        if gap in tables:
            continue
        parent = AFTER.get(gap)
        index = tables.index(parent) + 1 if parent in tables else len(tables)
        tables.insert(index, gap)
    return tables


def _fq(schema: str, table: str) -> str:
    return f'"{schema}"."{table}"'


async def _vector_literal(conn, schema: str, seed: float) -> tuple[str, int]:
    type_name = await conn.fetchval(
        "SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = $1::regclass AND attname = 'embedding'",
        _fq(schema, "memory_units"),
    )
    dim = int(type_name.split("(")[1].rstrip(")")) if type_name and "(" in type_name else 384
    return "[" + ",".join(str(round(seed + i * 0.001, 4)) for i in range(dim)) + "]", dim


async def seed_supersession_data(conn, schema: str) -> dict:
    """造一条取代链、一条被取代后归档的记录、一条墓碑、一条温层记录。全部虚构。"""
    bank = f"drill-{uuid.uuid4().hex[:8]}"
    units = _fq(schema, "memory_units")
    old_id, new_id, archived_id, warm_id = (str(uuid.uuid4()) for _ in range(4))
    await conn.execute(f"INSERT INTO {_fq(schema, 'banks')} (bank_id) VALUES ($1)", bank)
    vec, _ = await _vector_literal(conn, schema, 0.1)
    vec_warm, _ = await _vector_literal(conn, schema, 0.5)
    for uid, text in ((old_id, "旧值：演练用事实 A"), (new_id, "新值：演练用事实 A"), (archived_id, "演练用已归档事实"), (warm_id, "演练用温层事实")):
        await conn.execute(
            f"INSERT INTO {units} (id, bank_id, text, fact_type, embedding, event_date, metadata) "
            f"VALUES ($1::uuid, $2, $3, 'world', $4::vector, now(), $5::jsonb)",
            uid, bank, text, vec, json.dumps({"drill": True}),
        )
    scope = "drill:scope:value-a"
    await conn.execute(f"UPDATE {units} SET superseded_by_id = $2::uuid, supersession_scope = $3 WHERE id = $1::uuid", old_id, new_id, scope)
    # 温层：向量转入 memory_unit_warm，单元行向量清空
    await conn.execute(
        f"INSERT INTO {_fq(schema, 'memory_unit_warm')} (unit_id, bank_id, embedding, reason, links_removed) VALUES ($1::uuid, $2, $3::vector, 'drill-cold', 2)",
        warm_id, bank, vec_warm,
    )
    await conn.execute(f"UPDATE {units} SET embedding = NULL, metadata = metadata || '{{\"memory_tier\": \"warm\"}}'::jsonb WHERE id = $1::uuid", warm_id)
    # 归档：被取代的记录进 invalidated_memory_units，取代指针与范围随行
    columns = [r["column_name"] for r in await conn.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_schema=$1 AND table_name='memory_units' ORDER BY ordinal_position", schema)]
    inv_columns = {r["column_name"] for r in await conn.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_schema=$1 AND table_name='invalidated_memory_units'", schema)}
    shared = [c for c in columns if c in inv_columns and c != "embedding"]
    cols = ", ".join(f'"{c}"' for c in shared)
    await conn.execute(f"UPDATE {units} SET superseded_by_id = $2::uuid, supersession_scope = $3 WHERE id = $1::uuid", archived_id, new_id, scope)
    await conn.execute(
        f"INSERT INTO {_fq(schema, 'invalidated_memory_units')} ({cols}, invalidated_at, invalidation_reason) "
        f"SELECT {cols}, now(), 'superseded' FROM {units} WHERE id = $1::uuid", archived_id)
    await conn.execute(f"DELETE FROM {units} WHERE id = $1::uuid", archived_id)
    await conn.execute(
        f"INSERT INTO {_fq(schema, 'superseded_claim_tombstones')} (bank_id, old_memory_id, superseded_by_id, scope_key, old_claim_text, reason) "
        f"VALUES ($1, $2::uuid, $3::uuid, $4, '旧值：演练用事实 A', 'drill')", bank, old_id, new_id, scope)
    return {"bank": bank, "old": old_id, "new": new_id, "archived": archived_id, "warm": warm_id, "scope": scope}


async def snapshot(conn, schema: str, tables) -> dict[str, dict[str, dict]]:
    """每张表按主键（id 或 unit_id，否则整行文本）读成字典，用于逐字段比对。"""
    out: dict[str, dict[str, dict]] = {}
    for table in tables:
        rows = await conn.fetch(f"SELECT to_jsonb(t) AS j FROM {_fq(schema, table)} t")
        keyed: dict[str, dict] = {}
        for row in rows:
            data = row["j"] if isinstance(row["j"], dict) else json.loads(row["j"])
            data.pop("search_vector", None)  # 生成列，恢复后由库重算，不参与逐字段比对
            key = str(data.get("id") or data.get("unit_id") or data.get("bank_id") or json.dumps(data, sort_keys=True))
            keyed[key] = data
        out[table] = keyed
    return out


def compare(before, after) -> dict[str, dict]:
    report: dict[str, dict] = {}
    for table, rows in before.items():
        now = after.get(table, {})
        lost = [k for k in rows if k not in now]
        changed: dict[str, list[str]] = {}
        for key, data in rows.items():
            if key in now:
                diff = [c for c in data if data[c] != now[key].get(c)]
                if diff:
                    changed[key] = diff
        report[table] = {"rows_before": len(rows), "rows_after": len(now), "lost": len(lost), "changed_rows": len(changed),
                         "changed_columns": sorted({c for v in changed.values() for c in v}), "identical": not lost and not changed}
    return report


async def run_drill(db_url: str, tables_mode: str = "covered") -> dict:
    import asyncpg

    from evolving_profile_api.admin import cli
    from evolving_profile_api.migrations import run_migrations

    conn = await asyncpg.connect(db_url)
    schema = f"drill_{uuid.uuid4().hex[:8]}"
    try:
        await conn.execute(f'CREATE SCHEMA "{schema}"')
    finally:
        await conn.close()
    try:
        await asyncio.to_thread(run_migrations, db_url, schema=schema)
        conn = await asyncpg.connect(db_url)
        try:
            live = [r["table_name"] for r in await conn.fetch(
                "SELECT table_name FROM information_schema.tables WHERE table_schema=$1 AND table_type='BASE TABLE'", schema)]
            gaps = backup_gaps(live, cli.BACKUP_TABLES)
            tables = list(cli.BACKUP_TABLES) if tables_mode == "current" else with_gaps(cli.BACKUP_TABLES, gaps)
            seeded = await seed_supersession_data(conn, schema)
            before = await snapshot(conn, schema, [t for t in live if t not in NON_DATA_TABLES])
        finally:
            await conn.close()
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "drill.zip"
            manifest = await cli._backup(db_url, archive, schema, backup_tables=tables)
            # 清空：沿用恢复自带的 TRUNCATE，再额外清掉不在清单里的缺口表，模拟"整库重建后只剩备份"
            conn = await asyncpg.connect(db_url)
            try:
                for table in reversed(with_gaps(cli.BACKUP_TABLES, gaps)):
                    await conn.execute(f'TRUNCATE TABLE {_fq(schema, table)} CASCADE')
            finally:
                await conn.close()
            await cli._restore(db_url, archive, schema, backup_tables=tables)
        conn = await asyncpg.connect(db_url)
        try:
            after = await snapshot(conn, schema, list(before))
        finally:
            await conn.close()
        report = compare(before, after)
        return {"tables_mode": tables_mode, "backup_tables": len(tables), "gap_tables": gaps,
                "tables_in_manifest": sorted(manifest["tables"]), "seeded_ids": seeded,
                "per_table": {t: r for t, r in report.items() if r["rows_before"] or r["rows_after"]},
                "all_identical": all(r["identical"] for r in report.values())}
    finally:
        conn = await asyncpg.connect(db_url)
        try:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await conn.close()


async def _main(args) -> int:
    import asyncpg

    conn = await asyncpg.connect(args.dsn)
    try:
        current = await conn.fetchval("SELECT current_database()")
    finally:
        await conn.close()
    if current != args.expect_db:
        print(f"拒绝：current_database()={current}，与 --expect-db={args.expect_db} 不一致", file=sys.stderr)
        return 2
    if current in PRODUCTION_DB_NAMES:
        print("拒绝：这是生产库名，演练只许在测试库跑", file=sys.stderr)
        return 2
    result = await run_drill(args.dsn, args.tables)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result["all_identical"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--expect-db", required=True)
    parser.add_argument("--tables", choices=["current", "covered"], default="covered")
    return asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
