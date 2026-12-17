#!/usr/bin/env python3
"""过程记忆可检索视图的命令行：去噪规则报告、生成/刷新视图、与原始层核对。

原始层（records.json）只读，从不被本脚本修改。`build` 只写视图文件（--view-path，默认在 records.json 旁）。

  process-search-view.py report [--store P] [--sample 40]   # 只读：各规则排除数、按工具分布、抽样
  process-search-view.py build  [--store P] [--view-path V]  # 生成或重建视图（写 V）
  process-search-view.py verify [--store P] [--view-path V]  # 视图与原始层逐项核对
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import process_search_view as psv  # noqa: E402


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["report", "build", "verify"])
    parser.add_argument("--store", default=os.environ.get("EVOLVING_PROFILE_PROCESS_MEMORY_PATH") or str(Path.home() / ".evolving-profile/process-memory/records.json"))
    parser.add_argument("--view-path", default=None)
    parser.add_argument("--sample", type=int, default=40)
    args = parser.parse_args(argv)
    store = Path(args.store).expanduser()
    view_path = Path(args.view_path).expanduser() if args.view_path else psv.view_path_for(store)
    if args.command == "report":
        data = _load(store)
        print(json.dumps(psv.dry_run_report(data["records"], sample=args.sample), ensure_ascii=False, indent=2))
        return 0
    if args.command == "build":
        from lib.process_memory import ProcessMemoryStore
        started = time.time()
        raw = ProcessMemoryStore(store)
        with raw.locked():
            data = raw._read()
            result = psv.SearchView(view_path, store).rebuild(data.get("records") or [], data.get("profiles") or {})
        print(json.dumps({"view_path": str(view_path), "seconds": round(time.time() - started, 2), **result}, ensure_ascii=False))
        return 0
    data = _load(store)
    view = psv.SearchView(view_path, store)
    loaded = view.load()
    raw_ids = [psv.record_id(r, i) for i, r in enumerate(data["records"])]
    expected_retained = [r for r in data["records"] if psv.classify_record(r)[0] == "retain"]
    problems = []
    if not view.is_current():
        problems.append("view_not_current_with_source")
    if set(raw_ids) != loaded["all_ids"]:
        problems.append("id_set_mismatch")
    if loaded["total"] != len(raw_ids):
        problems.append("total_mismatch")
    if loaded["records"] != expected_retained:
        problems.append("retained_records_differ")
    print(json.dumps({"ok": not problems, "problems": problems, "total": len(raw_ids), "retained": len(loaded["records"])}, ensure_ascii=False))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
