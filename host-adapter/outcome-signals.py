#!/usr/bin/env python3
"""结果信号表（EP 7.0.0 M1 B7）：从各宿主会话转录增量提取"这一轮事后有没有出问题"的客观信号。

  outcome-signals.py extract [--since-days N] [--db 路径] [--force] [--hosts codex,claude-code]
  outcome-signals.py query [--check-id X] [--session S] [--since ISO] [--until ISO] [--type a,b] [--category coding|dialog]
  outcome-signals.py stats [--db 路径]
  outcome-signals.py root-cause 信号ID {not_followed|rule_wrong|rule_missing|tool_defect|not_rule|undetermined} [--note 说明]
  outcome-signals.py chain 编号 [--archives N]     给 check_id 或 query_id，列出提问→检索→送达→工具→回答→用没用→纠正（只读）

默认表：<状态根>/eval/outcome-signals/signals.sqlite（本地 SQLite，不碰 Postgres）。
增量：每个源文件按 (大小, mtime, 提取器版本) 记进度，没变就跳过；重跑幂等，已写的根因标签保留。
提取时顺带归因：送达的记忆有没有用到（memory_use 表）、纠正算谁的错（root_cause）；确属某条记忆的错才给它记一笔负分
（信用库 memory_events，scope=correction），人工改判会撤回。--no-attribution 只提信号；用 --db 指定别的库时默认不记分。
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


def _credits(path=None):
    from lib.utility_config import load_config, resolve_path
    from lib.utility_credits import CreditStore
    return CreditStore(path or resolve_path(load_config(), "credits_db"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", help="SQLite 路径，默认 <状态根>/eval/outcome-signals/signals.sqlite")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ex = sub.add_parser("extract")
    ex.add_argument("--since-days", type=float, help="只处理最近 N 天改动过的转录文件")
    ex.add_argument("--hosts", help="只处理这些宿主（逗号分隔）")
    ex.add_argument("--force", action="store_true", help="忽略进度，全部重提")
    ex.add_argument("--no-git", action="store_true", help="不做 revert 的提交时间查询")
    ex.add_argument("--no-attribution", action="store_true", help="只提信号，不判记忆使用与根因")
    ex.add_argument("--archives", type=int, default=2, help="送达记录另外翻几份轮转归档（默认 2，约覆盖三天；回填历史时调大）")
    ex.add_argument("--credits-db", help="信用库路径；用了 --db 而没给这个就不记分")
    ch = sub.add_parser("chain")
    ch.add_argument("identifier")
    ch.add_argument("--archives", type=int, default=0)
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
    rc.add_argument("--credits-db", help="信用库路径；用了 --db 而没给这个就不撤回记分")
    args = ap.parse_args(argv)

    if args.cmd == "chain":
        from lib.turn_chain import load_chain
        chain = load_chain(args.identifier, archives=args.archives)
        print(json.dumps(chain, ensure_ascii=False, indent=2))
        return 0 if len(chain["missing"]) < len(chain["stages"]) else 1

    conn = osig.connect(args.db)
    if args.cmd == "extract":
        since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=args.since_days) if args.since_days else None
        sources = osig.default_sources()
        hosts = _split(args.hosts)
        if hosts:
            sources = [s for s in sources if s[1] in hosts]
        ingress = osig.ingress_index(since=since - _dt.timedelta(days=1) if since else None)
        delivered = credits = None
        if not args.no_attribution:
            from lib.turn_chain import delivered_memories
            delivered = delivered_memories(set(ingress.values()), archives=args.archives)
            credits = _credits(args.credits_db) if args.credits_db or not args.db else None
        stats = osig.extract(conn, sources, delivered=delivered, credits=credits, since=since, ingress=ingress, force=args.force,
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
        if args.cause != "rule_wrong" and (args.credits_db or not args.db):
            _credits(args.credits_db).revoke_task(args.signal_id)
        print("已写入根因")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
