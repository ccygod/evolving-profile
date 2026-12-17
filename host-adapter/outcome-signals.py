#!/usr/bin/env python3
"""结果信号表（EP 7.0.0 M1 B7）：从各宿主会话转录增量提取"这一轮事后有没有出问题"的客观信号。

  outcome-signals.py extract [--since-days N] [--db 路径] [--force] [--hosts codex,claude-code]
  outcome-signals.py query [--check-id X] [--session S] [--since ISO] [--until ISO] [--type a,b] [--category coding|dialog]
  outcome-signals.py stats [--db 路径]
  outcome-signals.py root-cause 信号ID {not_followed|rule_wrong|rule_missing|not_rule} [--note 说明]

默认表：<状态根>/eval/outcome-signals/signals.sqlite（本地 SQLite，不碰 Postgres）。
增量：每个源文件按 (大小, mtime, 提取器版本) 记进度，没变就跳过；重跑幂等，已写的根因标签保留。
规则全部确定性，不调模型；转录经 events/adapters 读取（Codex .zst 在内存解压，不写解压缓存）。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import outcome_signals as osig  # noqa: E402


def _split(value):
    return [v.strip() for v in value.split(",") if v.strip()] if value else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", help="SQLite 路径，默认 <状态根>/eval/outcome-signals/signals.sqlite")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ex = sub.add_parser("extract")
    ex.add_argument("--since-days", type=float, help="只处理最近 N 天改动过的转录文件")
    ex.add_argument("--hosts", help="只处理这些宿主（逗号分隔）")
    ex.add_argument("--force", action="store_true", help="忽略进度，全部重提")
    ex.add_argument("--no-git", action="store_true", help="不做 revert 的提交时间查询")
    q = sub.add_parser("query")
    q.add_argument("--check-id")
    q.add_argument("--session")
    q.add_argument("--since")
    q.add_argument("--until")
    q.add_argument("--type")
    q.add_argument("--category", choices=["coding", "dialog"])
    q.add_argument("--min-confidence", type=float)
    q.add_argument("--limit", type=int, default=200)
    sub.add_parser("stats")
    rc = sub.add_parser("root-cause")
    rc.add_argument("signal_id")
    rc.add_argument("cause", choices=osig.ROOT_CAUSES)
    rc.add_argument("--note", default="")
    rc.add_argument("--by", default="manual")
    args = ap.parse_args(argv)

    conn = osig.connect(args.db)
    if args.cmd == "extract":
        since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=args.since_days) if args.since_days else None
        sources = osig.default_sources()
        hosts = _split(args.hosts)
        if hosts:
            sources = [s for s in sources if s[1] in hosts]
        ingress = osig.ingress_index(since=since - _dt.timedelta(days=1) if since else None)
        stats = osig.extract(conn, sources, since=since, ingress=ingress, force=args.force,
                             git_lookup=(lambda *a: None) if args.no_git else osig._git_commit_age_days,
                             log=lambda m: print(m, file=sys.stderr))
        print(json.dumps({"extract": stats, "table": osig.summary(conn)}, ensure_ascii=False, indent=2))
    elif args.cmd == "query":
        rows = osig.query(conn, check_id=args.check_id, session_id=args.session, since=args.since, until=args.until,
                          types=_split(args.type), category=args.category, min_confidence=args.min_confidence, limit=args.limit)
        for row in rows:
            print(json.dumps(row, ensure_ascii=False))
    elif args.cmd == "stats":
        print(json.dumps(osig.summary(conn), ensure_ascii=False, indent=2))
    elif args.cmd == "root-cause":
        if not osig.set_root_cause(conn, args.signal_id, args.cause, note=args.note, by=args.by):
            print("没有这条信号", file=sys.stderr)
            return 1
        print("已写入根因")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
