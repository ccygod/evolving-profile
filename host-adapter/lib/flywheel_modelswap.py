"""J5 换模型流水线、J8 裁判纪律、J11 开关。

J5（对应通则 r-14 的三层漏斗）：
  1 baseline      原样（所有规则开着）在新模型上跑通黄金题与回放案例，和旧模型的结果配对比较
  2 group_off     把全部 model_workaround 类规则成组关掉再跑一遍，与第 1 步配对：没有退化 → 整组都是删除候选
  3 bisect        成组关掉有退化 → 二分（lib/flywheel_graph.bisect_regression）找出“关掉就坏”的规则，保留它，
                  对剩下的再成组关掉复测，直到没有退化（最多 max_rounds 轮）
  4 single_replay 对删除候选逐条用起源案例做“无补丁 / 有补丁”回放（J3 三态）：真没问题（全对）才算可删，噪声要补跑
  5 deletion_list 产出删除清单（交付物）：每条带证据层级与置信度
所有“真去跑模型”的动作都经注入的执行器（``Executors``）；不给执行器就是 dry-run：只出计划与 token 预估，不调用任何模型。

J8：裁判选择函数（确定性检查优先；裁判与执行不同家族；先写理由后打分；按周期轮换）。
J11：生态位档案与联盟贡献剪枝只留开关（flywheel.niche_profile_enabled / coalition_prune_enabled，默认关），不实现。
"""
from __future__ import annotations

import datetime as _dt
import math
import re
from dataclasses import dataclass
from typing import Callable

try:
    from . import eval_stats
    from .flywheel_common import fcfg, now_local
    from .flywheel_graph import bisect_regression
    from .flywheel_replay import ASSUME, classify_replay
except ImportError:
    import eval_stats  # type: ignore
    from flywheel_common import fcfg, now_local  # type: ignore
    from flywheel_graph import bisect_regression  # type: ignore
    from flywheel_replay import ASSUME, classify_replay  # type: ignore


# =========================================================================== J8 裁判纪律

FAMILIES = (("claude", r"claude|anthropic|opus|sonnet|haiku|fable"),
            ("gpt", r"gpt|openai|codex|\bo[134]\b|o[134]-"),
            ("gemini", r"gemini|gemma|palm"),
            ("qwen", r"qwen|tongyi"),
            ("deepseek", r"deepseek"),
            ("glm", r"glm|zhipu|chatglm"),
            ("kimi", r"kimi|moonshot"),
            ("doubao", r"doubao|seed-|skylark"))
DETERMINISTIC_CHECKS = ("contains", "not_contains", "read")


def model_family(model_id: str) -> str:
    """模型标识 → 家族。认不出的单独算一族（unknown:<原样>），不会和别的混为一谈。"""
    s = (model_id or "").lower()
    for name, pat in FAMILIES:
        if re.search(pat, s):
            return name
    return f"unknown:{s}" if s else "unknown"


def needs_model_judge(check: dict) -> bool:
    """确定性检查优先：contains / not_contains / read 不需要裁判；只有 judge 型才交给模型。"""
    return (check or {}).get("type") not in DETERMINISTIC_CHECKS


def rotation_slot(now: "_dt.datetime | None" = None, period_days: int = 7) -> int:
    now = now or now_local()
    return (now.date() - _dt.date(2026, 1, 1)).days // max(1, int(period_days))


def pick_judge(executor_model: str, check: dict | None = None, cfg: dict | None = None, now: "_dt.datetime | None" = None) -> dict:
    """选裁判。
    1. 检查是确定性的（contains / not_contains / read）→ 不用模型裁判（judge=None, reason=deterministic）
    2. 需要模型 → 候选里排除与执行模型同家族的（judge_exclude_executor_family），按轮换周期在剩下的里轮着选
    3. 候选全与执行模型同家族 → judge=None, reason=no_independent_judge（调用方应跳过该题或人工抽检，不要拿同家族凑数）"""
    f = fcfg(cfg)
    if check is not None and f["judge_deterministic_first"] and not needs_model_judge(check):
        return {"judge": None, "reason": "deterministic", "family": None}
    pool = list(f["judge_candidates"] or [])
    ex_fam = model_family(executor_model)
    if f["judge_exclude_executor_family"]:
        pool = [m for m in pool if model_family(m) != ex_fam]
    if not pool:
        return {"judge": None, "reason": "no_independent_judge", "family": None, "executor_family": ex_fam}
    slot = rotation_slot(now, int(f["judge_rotation_days"]))
    pick = sorted(pool)[slot % len(pool)]
    return {"judge": pick, "reason": "rotation", "family": model_family(pick), "executor_family": ex_fam, "slot": slot}


JUDGE_PROMPT = ("下面是一个 AI 助手处理请求的过程记录和最终回答。请只根据这些材料判断是非题。\n"
                "先写“理由：”（逐条列出你依据的事实），再另起一行写“裁决：是”或“裁决：否”。不得先给结论后补理由。\n"
                "是非题：{question}\n\n【过程记录】\n{trace}\n\n【最终回答】\n{answer}")


def build_judge_prompt(question: str, trace: str, answer: str) -> str:
    return JUDGE_PROMPT.format(question=question, trace=trace or "（没有调用任何工具）", answer=answer[:6000])


def parse_judge_output(text: str) -> dict:
    """解析裁判输出并强制“先理由后裁决”：
    理由必须出现在裁决行之前且不少于 8 个字；裁决行必须是最后一个非空行；否则 pass=None（无效，不计对错）。"""
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    if not lines:
        return {"pass": None, "why": "empty"}
    last = lines[-1].lstrip("*").strip()
    m = re.match(r"^裁决\s*[:：]\s*(是|否)\s*$", last)
    if not m:
        return {"pass": None, "why": "no_verdict_line"}
    before = "\n".join(lines[:-1])
    if not re.search(r"理由\s*[:：]", before) or len(re.sub(r"\s+", "", before)) < 8:
        return {"pass": None, "why": "verdict_before_reason"}
    return {"pass": m.group(1) == "是", "reason": before[:600]}


def judge_agreement(rows: list[dict]) -> dict:
    """裁判与人工抽检的一致率。rows：[{judge: bool, human: bool, judge_model: str}]，附 Wilson 区间并按裁判模型拆分。"""
    def one(rs):
        n = len(rs)
        k = sum(1 for r in rs if r["judge"] == r["human"])
        return {"n": n, "agree": k, "rate": round(k / n, 3) if n else None, "ci95": eval_stats.wilson(k, n)}
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r.get("judge_model") or "?", []).append(r)
    return {**one(rows), "by_judge": {m: one(rs) for m, rs in sorted(by.items())}}


# =========================================================================== J11 只留开关

def j11_switches(cfg: dict | None = None) -> dict:
    f = fcfg(cfg)
    return {"niche_profile_enabled": bool(f["niche_profile_enabled"]), "coalition_prune_enabled": bool(f["coalition_prune_enabled"]),
            "implemented": False, "note": "J11 只留开关，不实现；打开不会有任何效果"}


# =========================================================================== J5 换模型流水线

@dataclass
class Executors:
    """真正去跑模型的部分，由调度者提供（走 llm_entry.call_model / meta-replay / golden_run）。
    run_suite(model, disabled_rules) → {题号: True/False/None}，True = 通过。
    replay_rule(model, rule) → (无补丁各次结果, 有补丁各次结果)，每次 True=没出错 / False=出错 / None=无效。"""
    run_suite: Callable[[str, list[str]], dict]
    replay_rule: Callable[[str, str], tuple[list, list]] | None = None


def plan(new_model: str, workaround_ids: list[str], n_questions: int, n_rules_with_origin: int, runs: int = 3,
         max_rounds: int = 3, assume: dict | None = None) -> dict:
    """dry-run：流水线各步的模型调用次数与 token 预估（上界）。n_questions = 黄金题 + 回放案例数。"""
    a = {**ASSUME, **(assume or {})}
    per_q = a["agent_in"] + a["agent_out"]
    k = len(workaround_ids)
    bisect_steps = (math.ceil(math.log2(k)) + 2) if k > 1 else 2
    steps = {"baseline": n_questions, "group_off": n_questions,
             "bisect_worst_case": bisect_steps * n_questions * max_rounds,
             "single_replay": n_rules_with_origin * 2 * runs}
    total_q = sum(steps.values())
    return {"model": new_model, "workaround_rules": k, "steps": steps, "worst_case_runs": total_q,
            "worst_case_tokens": total_q * per_q, "typical_tokens": (steps["baseline"] + steps["group_off"] + steps["single_replay"]) * per_q,
            "note": "typical 不含二分（成组关掉无退化时不会进入第 3 步）；token 为假设值上界"}


def _regressed(base: dict, other: dict) -> dict:
    pairs = eval_stats.pair_outcomes(base, other)
    v = eval_stats.verdict(len(pairs["fixed"]), len(pairs["broken"]))
    return {"broken": pairs["broken"], "fixed": pairs["fixed"], "paired": pairs["paired"], "decision": v["decision"],
            "degraded": v["decision"] == "fail" and bool(pairs["broken"])}


def run_pipeline(new_model: str, workaround_ids: list[str], ex: Executors | None, origin_rules: set[str] | None = None,
                 prev_model_baseline: dict | None = None, max_rounds: int = 3, n_questions: int = 0) -> dict:
    """走一遍换模型流水线。ex 为 None = dry-run，只返回 plan。返回的 deletion_list 是交付物。"""
    origin_rules = origin_rules or set()
    if ex is None:
        return {"dry_run": True, "plan": plan(new_model, workaround_ids, n_questions, len(origin_rules & set(workaround_ids)))}
    report: dict = {"dry_run": False, "model": new_model, "stages": {}}
    base = ex.run_suite(new_model, [])
    report["stages"]["baseline"] = {"n": len(base), "pass": sum(1 for v in base.values() if v is True),
                                    "vs_previous_model": _regressed(prev_model_baseline, base) if prev_model_baseline else None}
    off = ex.run_suite(new_model, list(workaround_ids))
    g = _regressed(base, off)
    report["stages"]["group_off"] = g
    needed: list[str] = []
    removable = list(workaround_ids)
    if g["degraded"]:
        rounds = []
        for _ in range(max_rounds):
            def check(prefix, _removable=list(removable)):
                res = ex.run_suite(new_model, list(prefix))
                return not _regressed(base, res)["degraded"]
            b = bisect_regression(removable, check)
            rounds.append({k: b.get(k) for k in ("status", "culprit", "steps")})
            if b["status"] != "found":
                break
            needed.append(b["culprit"])
            removable = [r for r in removable if r != b["culprit"]]
            if not removable or not _regressed(base, ex.run_suite(new_model, list(removable)))["degraded"]:
                break
        report["stages"]["bisect"] = {"rounds": rounds, "needed_when_group_off": needed}
    deletion, keep = [], [{"rule": r, "why": "成组关掉后二分定位为必要"} for r in needed]
    singles = {}
    for rid in removable:
        if ex.replay_rule is None or rid not in origin_rules:
            deletion.append({"rule": rid, "evidence": "group_off_only", "confidence": "medium" if not g["degraded"] else "low",
                             "why": "成组关掉无退化；无起源案例可做单条回放"})
            continue
        a, b = ex.replay_rule(new_model, rid)
        c = classify_replay(a, b)
        singles[rid] = {"verdict": c["verdict"], "label": c["label"]}
        if c["verdict"] == "unreproduced_clean":
            deletion.append({"rule": rid, "evidence": "group_off+origin_replay", "confidence": "high", "why": c["label"]})
        else:
            keep.append({"rule": rid, "why": c["label"]})
    report["stages"]["single_replay"] = singles
    report["deletion_list"] = deletion
    report["keep_list"] = keep
    return report
