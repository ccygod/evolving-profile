#!/usr/bin/env python3
"""H7 统计部分：同类任务下不同宿主/模型的做法与结果对比表（只读，不调模型）。

  process-cross-model.py [--store P] [--signals signals.sqlite] [--out 表.json]
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import process_cross_model as cm  # noqa: E402
from lib import process_skill_effect as se  # noqa: E402

HOME = Path.home() / ".evolving-profile"
ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument("--store", default=str(HOME / "process-memory/records.json"))
ap.add_argument("--signals", default=str(HOME / "eval/outcome-signals/signals.sqlite"))
ap.add_argument("--out")
args = ap.parse_args()
records = json.loads(Path(args.store).read_text(encoding="utf-8"))["records"]
try:
    signals = se.load_signals(args.signals)
except Exception:  # noqa: BLE001
    signals = None
table = cm.comparison_table(records, signals_by_session=signals)
text = json.dumps(table, ensure_ascii=False, indent=2)
if args.out:
    Path(args.out).write_text(text, encoding="utf-8")
print(json.dumps({k: v for k, v in table.items() if k not in ("rows", "candidates")} | {"candidates": len(table["candidates"])}, ensure_ascii=False))
