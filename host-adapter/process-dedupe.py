#!/usr/bin/env python3
"""模板化 pattern/skill 去重：默认只出 dry-run 清单；--apply 才写；revert 按批回退。

  process-dedupe.py [--store P] [--out 清单.json]        # dry-run（默认）
  process-dedupe.py --apply [--store P]                   # 执行并打印 batch_id
  process-dedupe.py revert --batch ID [--store P]         # 回退
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import process_dedupe as dd  # noqa: E402
from lib.process_memory import ProcessMemoryStore  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="plan", choices=["plan", "revert"])
    ap.add_argument("--store", default=os.environ.get("EVOLVING_PROFILE_PROCESS_MEMORY_PATH") or str(Path.home() / ".evolving-profile/process-memory/records.json"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--batch")
    ap.add_argument("--out")
    args = ap.parse_args(argv)
    store = ProcessMemoryStore(args.store)
    if args.command == "revert":
        if not args.batch:
            ap.error("revert 需要 --batch")
        print(json.dumps(dd.revert_batch(store, args.batch), ensure_ascii=False))
        return 0
    the_plan = dd.plan(store._read()["records"])
    if args.out:
        Path(args.out).write_text(json.dumps(the_plan, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.apply:
        print(json.dumps(dd.apply_plan(store, the_plan), ensure_ascii=False))
    else:
        print(json.dumps({k: v for k, v in the_plan.items() if k != "entries"} | {"mode": "dry-run", "top": the_plan["entries"][:5]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
