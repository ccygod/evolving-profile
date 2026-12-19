"""只读回放：若 WP-806 的升级规则当时生效，哪些已发生的升级不会发生、原因分布。

只读打开偏好库（``mode=ro&immutable=1``，不建表、不改 WAL），先断言库文件名；只输出计数与原因类别，
不输出任何偏好正文、证据原话或条目 id。是否对真实数据运行由调度者决定。

    python replay_promotion_rules.py --config <guidance-v1.json> [--expect-db-name guidance.sqlite3]
    python replay_promotion_rules.py --db <guidance.sqlite3>
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys

from preference_backfill import read_units, wal_pending
from preference_governance import load_config
import preference_promotion_rules as rules

PROMOTED_BASIS = "second_independent_signal"
DEFAULT_DB_NAME = "guidance.sqlite3"


def assert_target(db_path: Path, expect_name: str) -> None:
    """守卫：库文件名必须是预期的偏好库，且文件存在；否则不读。"""
    if db_path.name != expect_name:
        raise SystemExit(f"refused: db file name {db_path.name!r} != expected {expect_name!r}")
    if not db_path.is_file():
        raise SystemExit("refused: db file does not exist")


def replay(units: list[dict], config: dict | None = None) -> dict:
    """对已升级（tier_basis=second_independent_signal）的条目，按新规则重算。只返回计数。"""
    config = config or load_config()
    promoted = [u for u in units if isinstance(u.get("governance"), dict) and u["governance"].get("tier_basis") == PROMOTED_BASIS]
    reasons: Counter = Counter()
    blocked = 0
    only_independent = only_slot = both = 0
    field_gaps: Counter = Counter()
    for unit in promoted:
        items = rules.evidence_items(unit, config)
        field_gaps["units_with_evidence_without_project"] += any(not i["project"] for i in items) if items else 1
        field_gaps["units_with_evidence_without_session"] += any(not i["session"] for i in items) if items else 1
        field_gaps["units_with_evidence_without_time"] += any(i["at"] is None for i in items) if items else 1
        indep = rules.evaluate_promotion(unit, independent=True, same_slot=False, config=config)
        slot = rules.evaluate_promotion(unit, independent=False, same_slot=True, config=config)
        union = rules.evaluate_promotion(unit, independent=True, same_slot=True, config=config)
        if union["missing"]:
            blocked += 1
        only_independent += bool(indep["missing"]) and not slot["missing"]
        only_slot += bool(slot["missing"]) and not indep["missing"]
        both += bool(indep["missing"]) and bool(slot["missing"])
        for category in sorted({rules.reason_category(m) for m in union["missing"]}):
            reasons[category] += 1
    return {"promoted_units": len(promoted), "would_not_have_been_promoted": blocked,
            "would_still_promote": len(promoted) - blocked,
            "blocked_by": {"independent_evidence_only": only_independent, "same_slot_only": only_slot, "both": both},
            "reasons": dict(sorted(reasons.items())), "field_gaps": dict(field_gaps)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--config", help="guidance-v1.json（取库路径）")
    parser.add_argument("--db", help="直接给偏好库路径")
    parser.add_argument("--expect-db-name", default=DEFAULT_DB_NAME)
    args = parser.parse_args(argv)
    if bool(args.config) == bool(args.db):
        parser.error("give exactly one of --config / --db")
    if args.config:
        cfg_path = Path(args.config)
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        db_path = Path(cfg.get("registry") or cfg_path.with_name(DEFAULT_DB_NAME))
    else:
        db_path = Path(args.db)
    assert_target(db_path, args.expect_db_name)
    out = replay(read_units(db_path, immutable=True))
    out["wal_pending"] = wal_pending(db_path)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
