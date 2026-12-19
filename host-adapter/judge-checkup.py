#!/usr/bin/env python3
"""J7 裁判体检命令行（逻辑见 lib/judge_checkup.py）。

  judge-checkup.py run [--dry-run] [--seed N]   手动跑一次体检；--dry-run 只生成样本与词元估算，不调模型、不写盘
  judge-checkup.py status                        最近一次体检是否有效（过期 / 换了裁判 / 失守）及门禁状态
  judge-checkup.py tick                          守护进程定时入口：按 flywheel.judge_checkup_schedule / _gate 决定跑不跑，否则 idle

通用参数：--state-root DIR（缺省 EVOLVING_PROFILE_STATE_ROOT 或 ~/.evolving-profile）。
开关与阈值读 <状态根>/knowledge-plane/config.json 的 flywheel.*；最后一行输出 JSON，处理过的结局都以 0 退出。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state-root")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rn = sub.add_parser("run")
    rn.add_argument("--dry-run", action="store_true")
    rn.add_argument("--seed", type=int)
    rn.add_argument("--trigger", default="manual")
    sub.add_parser("status")
    sub.add_parser("tick")
    args = ap.parse_args(argv)
    if args.state_root:
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(Path(args.state_root).expanduser())
    root = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    from lib import judge_checkup as jc

    try:
        cfg = json.loads((root / "knowledge-plane" / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    if args.cmd == "run":
        out = jc.run(root, cfg, dry_run=args.dry_run, seed=args.seed, trigger=args.trigger)
    elif args.cmd == "status":
        out = {"status": jc.status(root, cfg), "gate": jc.gate(root, cfg), "state": jc.load_state(root),
               "switches": {k: v for k, v in jc.jcfg(cfg).items() if k in ("gate", "schedule")}}
    else:
        out = jc.tick(root, cfg)
    if args.cmd == "run" and not args.dry_run:
        # 逐条样本不打印，只给汇总（详情在 <状态根>/eval/judge-checkup/latest.json）
        out = {k: v for k, v in out.items() if k not in ("missed",)} | {"missed_count": len(out.get("missed") or [])}
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
