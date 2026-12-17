#!/usr/bin/env python3
"""H5：（技能，模型家族）有效性汇总与吊销建议。只读，只出清单。

  process-skill-effect.py [--activity 审计.jsonl] [--signals signals.sqlite] [--window-hours 6] [--revoke-after 3]
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import process_skill_effect as se  # noqa: E402

HOME = Path.home() / ".evolving-profile"
ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument("--activity", default=str(HOME / "audit/mcp-tool-activity.jsonl"))
ap.add_argument("--signals", default=str(HOME / "eval/outcome-signals/signals.sqlite"))
ap.add_argument("--window-hours", type=float, default=6.0)
ap.add_argument("--revoke-after", type=int, default=3)
ap.add_argument("--store", default=str(HOME / "process-memory/records.json"), help="过程记忆库：用 tool_call_id 对上 trace 的模型标识")
args = ap.parse_args()
from lib.process_memory import ProcessMemoryStore  # noqa: E402
events = se.load_events(args.activity, model_by_call=se.model_index_from_records(ProcessMemoryStore(args.store).all()))
print(json.dumps(se.summarize(events, se.load_signals(args.signals), window_hours=args.window_hours, revoke_after=args.revoke_after), ensure_ascii=False, indent=2))
