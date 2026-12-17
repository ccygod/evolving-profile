#!/usr/bin/env python3
"""K9 效用看板数据（JSON）。主动版读信用库（重放的反事实结果）；被动版只读回执 + 结果信号，是相关不是因果。

  utility-report.py [--db PATH] [--days N] [--out FILE]
全部只读：不创建信用库，不写任何状态目录文件（--out 只写你指定的路径）。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import utility_config as C  # noqa: E402
from lib import utility_data as D  # noqa: E402
from lib import utility_report as U  # noqa: E402
from lib.utility_credits import SCHEMA, CreditStore  # noqa: E402


def _readonly_store(db: Path):
    """信用库不存在时用内存空库代替，保证"只读"。存在时用只读连接包一层。"""
    if not Path(db).exists():
        store = CreditStore(":memory:")
        return store, False
    store = CreditStore.__new__(CreditStore)
    store.path = Path(db)
    store.conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    store.conn.row_factory = sqlite3.Row
    return store, True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config")
    ap.add_argument("--db", type=Path)
    ap.add_argument("--days", type=int)
    ap.add_argument("--trace-root", type=Path)
    ap.add_argument("--receipts-root", type=Path)
    ap.add_argument("--ingress", type=Path)
    ap.add_argument("--signals-db", type=Path)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    cfg = C.load_config(args.config)
    days = args.days or cfg["data"]["window_days"]
    since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)
    turns = D.load_turns(trace_root=args.trace_root, receipts_root=args.receipts_root,
                         ingress=D.load_ingress(args.ingress), since=since)
    signals = D.load_signals(args.signals_db)
    store, exists = _readonly_store(args.db or C.resolve_path(cfg, "credits_db"))
    report = {"schema": "ep.utility.report.v1", "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
              "window_days": days, "credits_db_present": exists,
              "inventory": {"turns_with_receipt": len(turns),
                            "turns_with_injection": sum(1 for t in turns.values() if t.get("injected_ids")),
                            "signals_total": len(signals), "signals_with_check_id": sum(1 for s in signals if s.get("check_id")),
                            "sessions_covered": len(D.covered_sessions(args.signals_db))},
              "active": U.active_report(store, cfg),
              "passive": U.passive_report(turns, D.signals_by_check(signals), D.covered_sessions(args.signals_db), cfg)}
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
