"""K9 效用看板数据：主动版（来自重放的配对结果）与被动版（只用回执 + 结果信号的相关性统计）。

主动版是反事实对照，可以谈因果；被动版是"注入了记忆的轮 vs 没注入的轮"的事后纠正率差，
明确只是相关、不是因果（注入与否与任务类型本就相关）。所有数字都带样本量；样本不足显式标出。
"""
from __future__ import annotations

import math

from .eval_stats import beta_shrink, verdict, wilson
from .utility_config import family_of_host
from .utility_credits import CreditStore, TIER_LABELS_ZH, summarize_events

PASSIVE_CORRECTION_TYPES = ("correction", "explicit_negative", "reask")


def active_report(store: CreditStore, cfg: dict) -> dict:
    pairs = store.pairs()
    min_n = int(cfg["report"]["min_samples_per_host"])
    by_family: dict = {}
    for p in pairs:
        by_family.setdefault(p["family"] or "unknown", []).append(p)
    hosts = {}
    for family, rows in sorted(by_family.items()):
        valid = [r for r in rows if r["outcome"] != "inconclusive"]
        n = len(valid)
        helps = sum(1 for r in valid if r["outcome"] == "mem_helps")
        hurts = sum(1 for r in valid if r["outcome"] == "mem_hurts")
        stable_hurts = sum(1 for r in valid if r["outcome"] == "mem_hurts" and r["stable"])
        neutral = n - helps - hurts
        hosts[family] = {
            "pairs": n, "inconclusive": len(rows) - n,
            "mem_helps": helps, "mem_hurts": hurts, "no_difference": neutral,
            "net_win_rate": round((helps - hurts) / n, 3) if n else None,
            "helpful_share": round(helps / n, 3) if n else None, "neutral_share": round(neutral / n, 3) if n else None,
            "harmful_share": round(hurts / n, 3) if n else None,
            "harmful_ci": wilson(hurts, n) if n else None,
            "decisive_win_shrunk": beta_shrink(helps, helps + hurts) if helps + hurts else None,
            "verdict": verdict(helps, hurts, stable_regressions=stable_hurts, rule="evalue")["decision"] if n else None,
            "sample_insufficient": n < min_n, "min_required": min_n,
        }
    by_memory: dict = {}
    for e in store.events():
        by_memory.setdefault(e["memory_id"], []).append(e)
    worst = []
    for mid, ev in by_memory.items():
        s = summarize_events(ev, cfg)
        if s["harmful_n"] > 0:
            worst.append((s["cumulative_score"], mid, s))
    worst.sort(key=lambda x: (x[0], x[1]))
    top = [{"memory_id": mid, "one_line": f"{s['n']} 次重放里 {s['harmful_n']} 次有害、{s['helpful_n']} 次有益，累计 {s['cumulative_score']} 分"
            + ("（样本不足）" if s["label"] == "insufficient_samples" else ""), "sample_insufficient": s["label"] == "insufficient_samples"}
           for _, mid, s in worst[: int(cfg["report"]["top_harmful"])]]
    overall = summarize_events(store.events(), cfg)
    return {"causal": True, "replayed_pairs": len(pairs), "hosts": hosts,
            "memory_tier_counts_zh": {TIER_LABELS_ZH[k]: v for k, v in overall["counts"].items()},
            "memory_events": overall["n"], "memories_with_credit": len(by_memory), "top_harmful": top,
            "note": "净胜率 = (带了才对 − 带了反而错) / 有效配对数；单条归因只来自单删与单条整体对照"}


def _rate(k: int, n: int) -> dict:
    return {"n": n, "corrected": k, "rate": round(k / n, 4) if n else None, "ci": wilson(k, n, digits=4) if n else None}


def newcombe_diff(k1: int, n1: int, k2: int, n2: int) -> dict | None:
    """两个比例之差（p1 − p2）的 Newcombe 混合分数区间。"""
    if not n1 or not n2:
        return None
    p1, p2 = k1 / n1, k2 / n2
    l1, u1 = wilson(k1, n1, digits=None)
    l2, u2 = wilson(k2, n2, digits=None)
    d = p1 - p2
    return {"diff": round(d, 4), "ci": [round(d - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2), 4),
                                         round(d + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2), 4)]}


def passive_report(turns: dict, signals_by_check: dict, covered_sessions: set, cfg: dict, *, origins=None) -> dict:
    """注入了记忆的轮 vs 没注入的轮，事后被纠正（纠正/明确否定/重问，置信度 >= 0.6）的比例差。

    只统计：来源是真实用户提问、所在会话已做信号提取（"没有信号"才有含义）的轮次。
    check_id 只绑上约六成信号，漏绑对两组大体等同，但绝对数偏低。"""
    origins = set(origins or cfg["data"]["prompt_origins"])
    floor = float(cfg["replay"]["min_signal_confidence"])
    groups: dict = {}
    dropped = {"origin": 0, "session_not_covered": 0}
    for cid, turn in turns.items():
        if turn.get("prompt_origin") not in origins:
            dropped["origin"] += 1
            continue
        if turn.get("session_id") not in covered_sessions:
            dropped["session_not_covered"] += 1
            continue
        fam = family_of_host(cfg, turn.get("host"))
        corrected = any(s["type"] in PASSIVE_CORRECTION_TYPES and float(s.get("confidence") or 0) >= floor
                        for s in signals_by_check.get(cid, []))
        g = groups.setdefault(fam, {"injected": [0, 0], "not_injected": [0, 0]})
        arm = "injected" if turn.get("injected_ids") else "not_injected"
        g[arm][0] += int(corrected)
        g[arm][1] += 1
    min_n = int(cfg["report"]["passive_min_turns_per_arm"])
    out = {}
    tot = {"injected": [0, 0], "not_injected": [0, 0]}
    for fam, g in sorted(groups.items()):
        for arm in tot:
            tot[arm][0] += g[arm][0]
            tot[arm][1] += g[arm][1]
        out[fam] = _entry(g, min_n)
    return {"causal": False, "by_family": out, "overall": _entry(tot, min_n), "dropped_turns": dropped,
            "caveat": "只是相关不是因果：注入与否取决于问题类型；信号只绑上约六成 check_id；对话类信号误报约 10%-20%"}


def _entry(g: dict, min_n: int) -> dict:
    (k1, n1), (k2, n2) = g["injected"], g["not_injected"]
    return {"injected": _rate(k1, n1), "not_injected": _rate(k2, n2),
            "rate_diff_injected_minus_not": newcombe_diff(k1, n1, k2, n2),
            "sample_insufficient": min(n1, n2) < min_n, "min_turns_per_arm": min_n}
