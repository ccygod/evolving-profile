"""J10 规则依赖图：规则—黄金题、规则—规则、规则—回放案例；变更只重跑受影响的题；一条规则一次提交，回归可二分定位。

图的三类边（全部由现有数据确定性导出，不调模型）：
  规则 → 规则      规则正文里引用了另一条编号（A 引用 B：B 变了，A 的含义可能变），或台账里的 depends_on
  规则 → 回放案例  回放案例 rules 字段指向的条目
  规则 → 黄金题    黄金题期望命中的文档就是这条规则所在的文档（文档级粗粒度；题带 rules 字段时按条精确）
``affected`` 给出改了哪些规则之后需要重跑的题；``bisect_regression`` 在“一条规则一次提交”的前提下对数步定位坏规则。
"""
from __future__ import annotations

import math
import re
from typing import Callable

REF = re.compile(r"(?<![\w-])((?:g|r)-\d{2,3})(?!\d)")


def build_graph(rules: dict[str, dict], cases: list[dict], golden: list[dict]) -> dict:
    """rules：{编号: {"doc": 文档相对路径, "text": 正文, "depends_on": [编号]?}}；cases：回放案例；golden：黄金题。
    返回 {"rule_deps": {A: [B...]}（A 依赖 B）, "case_rules": {案例: [规则]}, "golden_rules": {题: [规则]}}。"""
    rule_deps: dict[str, list[str]] = {}
    for rid, r in rules.items():
        refs = {x for x in REF.findall(r.get("text") or "")} | set(r.get("depends_on") or [])
        refs.discard(rid)
        rule_deps[rid] = sorted(x for x in refs if x in rules)
    by_doc: dict[str, list[str]] = {}
    for rid, r in rules.items():
        by_doc.setdefault(r.get("doc") or "", []).append(rid)
    case_rules = {c["id"]: sorted(x for x in (c.get("rules") or []) if x in rules) for c in cases if c.get("id")}
    golden_rules: dict[str, list[str]] = {}
    for q in golden:
        qid = q.get("id")
        if not qid:
            continue
        if q.get("rules"):
            golden_rules[qid] = sorted(x for x in q["rules"] if x in rules)
            continue
        hit: set[str] = set()
        for e in q.get("expect") or []:
            hit.update(by_doc.get(e.get("path") if isinstance(e, dict) else str(e), []))
        golden_rules[qid] = sorted(hit)
    return {"rule_deps": rule_deps, "case_rules": case_rules, "golden_rules": golden_rules, "by_doc": by_doc}


def dependents(graph: dict, changed: set[str]) -> set[str]:
    """改了 changed 之后，含义可能受影响的规则：自己，加上（传递地）引用了它们的规则。"""
    rev: dict[str, set[str]] = {}
    for a, deps in graph["rule_deps"].items():
        for b in deps:
            rev.setdefault(b, set()).add(a)
    seen, stack = set(changed), list(changed)
    while stack:
        cur = stack.pop()
        for nxt in rev.get(cur, ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


def affected(graph: dict, changed: list[str] | set[str]) -> dict:
    """受影响的回放案例与黄金题（只重跑它们）。saved：相对“全部重跑”省下的比例。"""
    rules = dependents(graph, set(changed))
    cases = sorted(c for c, rs in graph["case_rules"].items() if rules & set(rs))
    golden = sorted(q for q, rs in graph["golden_rules"].items() if rules & set(rs))
    total = len(graph["case_rules"]) + len(graph["golden_rules"])
    run = len(cases) + len(golden)
    return {"rules": sorted(rules), "cases": cases, "golden": golden, "rerun": run, "total": total,
            "saved": round(1 - run / total, 3) if total else None}


def graph_stats(graph: dict) -> dict:
    """真实数据上的图概况：每条规则改动时平均要重跑多少题。"""
    ids = sorted(graph["rule_deps"])
    per = {rid: affected(graph, [rid]) for rid in ids}
    total = len(graph["case_rules"]) + len(graph["golden_rules"])
    avg = (sum(p["rerun"] for p in per.values()) / len(ids)) if ids else 0
    return {"rules": len(ids), "rule_edges": sum(len(v) for v in graph["rule_deps"].values()),
            "cases": len(graph["case_rules"]), "golden": len(graph["golden_rules"]),
            "cases_with_rule": sum(1 for v in graph["case_rules"].values() if v),
            "golden_with_rule": sum(1 for v in graph["golden_rules"].values() if v),
            "rules_without_any_question": sorted(r for r, p in per.items() if p["rerun"] == 0),
            "avg_rerun_per_rule_change": round(avg, 2), "total_questions": total,
            "avg_saved": round(1 - avg / total, 3) if total else None,
            "max_rerun": max((p["rerun"] for p in per.values()), default=0)}


# ---------------------------------------------------------------- 二分定位

def bisect_regression(changes: list, check: Callable[[list], bool]) -> dict:
    """一条规则一次提交：changes 是按提交顺序排好的单条变更。check(已应用的前缀) → True = 没有回归。
    前提：空前缀通过、全部应用后不通过（否则返回 status 说明）。找最小的 k 使前 k 个变更会出回归，坏变更 = changes[k-1]。
    最多调用 check ⌈log2 n⌉ + 2 次（含两端各一次）。多条坏变更时找到的是最早那条。"""
    n = len(changes)
    calls = {"n": 0}

    def probe(k: int) -> bool:
        calls["n"] += 1
        return bool(check(list(changes[:k])))

    if n == 0:
        return {"status": "no_changes", "culprit": None, "steps": 0}
    if not probe(0):
        return {"status": "baseline_already_bad", "culprit": None, "steps": calls["n"]}
    if probe(n):
        return {"status": "no_regression", "culprit": None, "steps": calls["n"]}
    lo, hi = 0, n  # probe(lo) 好，probe(hi) 坏
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if probe(mid):
            lo = mid
        else:
            hi = mid
    return {"status": "found", "culprit": changes[hi - 1], "index": hi - 1, "steps": calls["n"],
            "bound": math.ceil(math.log2(n)) + 2 if n > 1 else 2}


def bisect_on_affected(changes: list[str], run_case: Callable[[list, str], bool], failing_cases: list[str]) -> dict:
    """把二分和依赖图合起来：回归只在“全量跑出来失败的那几题”上复测。run_case(已应用的前缀, 题号) → 是否通过。
    返回二分结果，外加 case_runs（实际调用 run_case 的次数，≤ steps × 失败题数）。"""
    counter = {"runs": 0}

    def check(prefix: list) -> bool:
        ok = True
        for c in failing_cases:
            counter["runs"] += 1
            ok = run_case(prefix, c) and ok
        return ok

    res = bisect_regression(changes, check)
    res["case_runs"] = counter["runs"]
    res["failing_cases"] = list(failing_cases)
    return res
