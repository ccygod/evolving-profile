#!/usr/bin/env python3
"""J5 换模型流水线（骨架）：新模型上线后，哪些 model_workaround 类规则可以删。

  flywheel-modelswap.py plan --model <新模型标识>
        打印各步的模型调用次数与 token 预估（dry-run，不调用任何模型）。
  flywheel-modelswap.py run --model <新模型标识> --executors 模块:工厂函数 [--prev baseline.json] [--out 报告.json]
        真跑。执行器工厂返回 lib.flywheel_modelswap.Executors（由调度者写：黄金题与回放案例怎么真正去跑模型）。
        不给 --executors 就等同 plan。

流程（通则 r-14 的三层漏斗）：
  1 原样跑通新模型（所有规则开着），与旧模型结果配对比较
  2 model_workaround 类成组关掉再跑，与第 1 步配对：没有退化 → 整组都是删除候选
  3 有退化 → 二分定位“关掉就坏”的规则，保留它，对剩下的复测，直到无退化
  4 删除候选逐条用起源案例做“无补丁 / 有补丁”回放（三态）：A 全对才算可删，偶发出错算噪声、不删
  5 产出删除清单（交付物），每条带证据层级与置信度；清单只是建议，规则文档的修订另走 kb_propose
依赖：J3（回放三态）、J10（二分定位）。
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import flywheel_data as fd  # noqa: E402
from lib import flywheel_modelswap as fms  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["plan", "run"])
    ap.add_argument("--model", required=True)
    ap.add_argument("--state-root", default=os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or str(Path.home() / ".evolving-profile"))
    ap.add_argument("--kb-root")
    ap.add_argument("--executors", help="模块:工厂函数，返回 Executors")
    ap.add_argument("--prev", help="旧模型基线结果 JSON（{题号: true/false/null}）")
    ap.add_argument("--out")
    args = ap.parse_args(argv)
    w = fd.load_world(Path(args.state_root), Path(args.kb_root) if args.kb_root else None)
    workaround = sorted(rid for rid in w["rules"] if (w["ledger"].get(rid) or {}).get("kind") == "model_workaround")
    origin = {rid for rid in workaround if (w["ledger"].get(rid) or {}).get("origin_case")}
    n_q = len(w["golden"]) + len(w["cases"])
    ex = None
    if args.cmd == "run" and args.executors:
        mod, _, fn = args.executors.partition(":")
        ex = getattr(importlib.import_module(mod), fn)()
    prev = json.loads(Path(args.prev).read_text(encoding="utf-8")) if args.prev else None
    report = fms.run_pipeline(args.model, workaround, ex, origin, prev, n_questions=n_q)
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
