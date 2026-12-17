#!/usr/bin/env python3
"""两份基准结果逐题配对比较（EP 7.0 L1）：与 6.2 的历史结果对比用。

  compare_results.py 旧结果.json 新结果.json [--json]

按 question_id 配对（只比两边都评过且没出错的题），输出：
  - 总体与分类准确率（旧、新、差）；
  - 逐题"修好"（旧错新对）与"改坏"（旧对新错）的清单与数目；
  - 精确双侧 McNemar 检验的 p 值（只在有不一致题时有意义）；
  - 按 PRD 第 7 节口径的判语：修好:改坏 达到 6:0 或 8:1 才算"改进"，改坏数大于修好数的一半才算"退步"，其余"没有稳定差异"。
    单人本机、样本几十题：不以平均分高几个点作结论。
不调用任何模型。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path


def load(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def usable(result: dict) -> dict:
    return {r["question_id"]: r for r in result.get("results") or [] if r.get("question_id") and not r.get("error")}


def mcnemar_exact(fixed: int, broken: int) -> float:
    n = fixed + broken
    if n == 0:
        return 1.0
    k = min(fixed, broken)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2 ** n)
    return min(1.0, 2 * tail)


def verdict(fixed: int, broken: int) -> str:
    if broken == 0 and fixed >= 6:
        return "改进（修好:改坏 ≥ 6:0）"
    if broken >= 1 and fixed >= 8 * broken:
        return "改进（修好:改坏 ≥ 8:1）"
    if broken > fixed / 2 and broken >= 2:
        return "退步（改坏数超过修好数的一半）"
    return "没有稳定差异（不构成改进也不构成退步）"


def compare(old: dict, new: dict) -> dict:
    a, b = usable(old), usable(new)
    paired = sorted(set(a) & set(b))
    fixed = [q for q in paired if not a[q].get("correct") and b[q].get("correct")]
    broken = [q for q in paired if a[q].get("correct") and not b[q].get("correct")]
    by_cat: dict[str, dict] = {}
    for q in paired:
        cat = b[q].get("question_type") or a[q].get("question_type") or "unknown"
        row = by_cat.setdefault(cat, {"n": 0, "old_correct": 0, "new_correct": 0})
        row["n"] += 1
        row["old_correct"] += bool(a[q].get("correct"))
        row["new_correct"] += bool(b[q].get("correct"))
    n = len(paired)
    old_c = sum(bool(a[q].get("correct")) for q in paired)
    new_c = sum(bool(b[q].get("correct")) for q in paired)
    return {
        "benchmark": {"old": old.get("benchmark"), "new": new.get("benchmark")},
        "mode": {"old": old.get("mode"), "new": new.get("mode")},
        "config": {"old": old.get("config"), "new": new.get("config")},
        "paired": n, "only_old": len(set(a) - set(b)), "only_new": len(set(b) - set(a)),
        "old_correct": old_c, "new_correct": new_c,
        "old_accuracy": round(old_c / n, 4) if n else None, "new_accuracy": round(new_c / n, 4) if n else None,
        "fixed": fixed, "broken": broken, "mcnemar_p": round(mcnemar_exact(len(fixed), len(broken)), 4),
        "verdict": verdict(len(fixed), len(broken)) if n else "没有可配对的题",
        "by_category": by_cat,
        "same_benchmark": old.get("benchmark") == new.get("benchmark"),
        "caveat": "配对题数少、单次运行；p 值只作参考，结论按修好:改坏口径。不同模型、不同抽样规则、不同判分器之间不可比。",
    }


def render(report: dict) -> str:
    lines = [f"基准：{report['benchmark']['old']} -> {report['benchmark']['new']}  模式：{report['mode']['old']} -> {report['mode']['new']}",
             f"配对 {report['paired']} 题（仅旧 {report['only_old']}，仅新 {report['only_new']}）"]
    if not report["same_benchmark"]:
        lines.append("警告：两份结果不是同一个基准，比较没有意义")
    if report["paired"]:
        lines.append(f"准确率：{report['old_correct']}/{report['paired']} = {report['old_accuracy']:.1%}  ->  "
                     f"{report['new_correct']}/{report['paired']} = {report['new_accuracy']:.1%}")
    lines.append(f"修好 {len(report['fixed'])}：{', '.join(report['fixed'][:12])}")
    lines.append(f"改坏 {len(report['broken'])}：{', '.join(report['broken'][:12])}")
    lines.append(f"McNemar 精确检验 p = {report['mcnemar_p']}    判语：{report['verdict']}")
    for cat, row in sorted(report["by_category"].items()):
        lines.append(f"  {cat}: {row['old_correct']}/{row['n']} -> {row['new_correct']}/{row['n']}")
    lines.append(report["caveat"])
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("old", type=Path)
    ap.add_argument("new", type=Path)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        report = compare(load(args.old), load(args.new))
    except (OSError, ValueError) as exc:
        print(f"无法读取结果文件：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=1) if args.json else render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
