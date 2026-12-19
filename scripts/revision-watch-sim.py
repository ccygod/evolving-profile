#!/usr/bin/env python3
"""revision_watch 二级检测（伯努利 CUSUM）的蒙特卡洛模拟：默认参数下的误回滚率与发现速度。

纯模拟，不读任何本机数据。用法：
  python scripts/revision-watch-sim.py [--runs 20000] [--h 2.5] [--seed 7]
口径：
  * 误回滚率：修订其实没变差（真实负面率 = 基线 p0），观察期 watch_turns 轮内报警的比例；
  * 发现速度：真实负面率升到 p_bad 时，从观察开始到报警的轮数（中位数、90 分位）与“观察期内发现”的比例；
  * 基线估计也带噪声：修订前同一文档有 nb 轮相关对话（按 p0 随机生成），再用全局负面率（= p0）作 prior_weight 轮先验平滑，
    与 revision_watch.evaluate 的算法一致。
"""
from __future__ import annotations

import argparse
import random
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host-adapter" / "lib"))
import revision_watch as rw  # noqa: E402


def p0_hat(rng: random.Random, p0: float, nb: int, w: dict) -> float:
    neg = sum(1 for _ in range(nb) if rng.random() < p0)
    k = float(w["prior_weight"])
    g = max(float(w["global_floor"]), p0)
    return max(float(w["global_floor"]), (neg + k * g) / (nb + k))


def run_once(rng: random.Random, p_true: float, p0: float, nb: int, w: dict, horizon: int) -> int | None:
    est = p0_hat(rng, p0, nb, w)
    xs = [1 if rng.random() < p_true else 0 for _ in range(horizon)]
    return rw.cusum(xs, est, rw.p1_for(est, w), float(w["cusum_h"]), int(w["min_negatives"]))["alarm_at"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=20000)
    ap.add_argument("--h", type=float, default=None)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    w = dict(rw.WDEFAULTS)
    if args.h is not None:
        w["cusum_h"] = args.h
    rng = random.Random(args.seed)
    n = int(w["watch_turns"])
    print(f"参数：cusum_h={w['cusum_h']} ratio={w['cusum_ratio']} min_delta={w['cusum_min_delta']} min_negatives={w['min_negatives']} "
          f"prior_weight={w['prior_weight']} watch_turns={n} runs={args.runs}")
    print("\n误回滚率（真实没变差，观察期内报警的比例）")
    for p0 in (0.03, 0.05, 0.10):
        for nb in (0, 30):
            fa = sum(1 for _ in range(args.runs) if run_once(rng, p0, p0, nb, w, n) is not None) / args.runs
            print(f"  基线 p0={p0:.2f} 基线轮数={nb:>2}：{fa * 100:5.2f}%")
    print("\n发现速度（真实负面率升到 p_bad）")
    for p0 in (0.03, 0.05, 0.10):
        for p_bad in (0.15, 0.30):
            if p_bad <= p0:
                continue
            hits = [run_once(rng, p_bad, p0, 30, w, 400) for _ in range(args.runs)]
            got = sorted(h for h in hits if h is not None)
            within = sum(1 for h in got if h <= n) / args.runs
            med = statistics.median(got) if got else None
            p90 = got[int(0.9 * (len(got) - 1))] if got else None
            print(f"  p0={p0:.2f}→{p_bad:.2f}：中位 {med} 轮，90 分位 {p90} 轮，{n} 轮内发现 {within * 100:5.1f}%")


if __name__ == "__main__":
    main()
