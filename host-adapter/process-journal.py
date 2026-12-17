#!/usr/bin/env python3
"""过程记忆增量日志：状态查看与压实（把 records.journal.jsonl 并回 records.json，原子替换）。

  process-journal.py status  [--store P]     # 日志大小、条数、基线大小（只读）
  process-journal.py compact [--store P]     # 压实；没有日志时什么也不做
  process-journal.py sweep   [--store P]     # 清理超过 1 小时且无进程持有的 process-memory-*.tmp（移进 quarantine-tmp/）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import process_journal as pj  # noqa: E402
from lib.process_memory import ProcessMemoryStore  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["status", "compact", "sweep"])
    ap.add_argument("--store", default=os.environ.get("EVOLVING_PROFILE_PROCESS_MEMORY_PATH") or str(Path.home() / ".evolving-profile/process-memory/records.json"))
    args = ap.parse_args(argv)
    path = Path(args.store).expanduser()
    if args.command == "status":
        commits = pj.read_commits(path)
        print(json.dumps({"store": str(path), "base_bytes": path.stat().st_size if path.exists() else 0,
                          "journal_bytes": pj.journal_size(path), "journal_commits": len(commits),
                          "journal_records": sum(len(c.get("records") or []) for c in commits),
                          "journal_enabled": pj.journal_enabled()}, ensure_ascii=False, indent=2))
    elif args.command == "compact":
        print(json.dumps(ProcessMemoryStore(path).compact_journal(), ensure_ascii=False))
    else:
        print(json.dumps(pj.sweep_stale_tmp(path.parent), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
