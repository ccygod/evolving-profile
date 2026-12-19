#!/usr/bin/env python3
"""K1 夜间配对重放的定时入口（由 v6 守护进程的 utility-nightly 任务每 10 分钟调用一次）。

不在 Asia/Shanghai 00:10–05:00 或今晚已跑过时立即退出（status=idle），不写盘、不调模型。
窗口内第一次调用：先占住今晚 → 选执行与异家族裁判 → 查每日护栏 → 选样 → 两端探活 → 重放 → 判定 → 写信用库。
最后一行输出 JSON（守护进程读 status）。处理过的结局（含跳过、部分完成、失败）都以 0 退出，不触发守护进程退避。

  utility-nightly.py [--state-root DIR]          正常调度
  utility-nightly.py --status [--state-root DIR] 只读：打印最近一晚的状态

总开关 EP_UTILITY_NIGHTLY=0 关闭；EP_UTILITY_NIGHTLY_MAX_TURNS / EP_UTILITY_NIGHTLY_MAX_TOKENS 只能把上限调小。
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
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args(argv)
    if args.state_root:
        # 护栏与数据读取模块在导入时读这个变量，必须先设
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(Path(args.state_root).expanduser())
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    from lib import utility_nightly as N

    if args.status:
        print(json.dumps(N.load_state(), ensure_ascii=False))
        return 0
    out = N.tick(log=lambda m: print(m, file=sys.stderr))
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
