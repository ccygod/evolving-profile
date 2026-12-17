"""K1 夜间配对重放（记忆侧）：选轮、构造配对输入、任务包落盘、结果读取与配对统计。

不调模型。选轮是确定性的（按 check_id 哈希排序），同一份数据重跑选出同一批。
配对思路沿用 meta-replay.py --paired：同一轮提问，带这批记忆 / 不带，只比差值；
两边结果不一致（或判不出）的补跑到 runs_escalated 次，按多数判定。
四种结果：两边都对 / 两边都错 / 带了才对（mem_helps）/ 带了反而错（mem_hurts）。
没送达的记忆直接判零（不进重放）。先整体对照，再对整体有差异的轮逐条单删。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path

CODING, DIALOG = "coding", "dialog"
OUTCOMES = ("both_pass", "both_fail", "mem_helps", "mem_hurts", "inconclusive")
ARM_WITH, ARM_WITHOUT = "with_memory", "without_memory"


def _h(*parts) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def task_kind(signals: list[dict]) -> str:
    return CODING if any(s.get("category") == CODING for s in signals or []) else DIALOG


def leverage_signals(signals: list[dict], cfg: dict) -> list[dict]:
    rc = cfg["replay"]
    types = set(rc["leverage_signal_types"])
    floor = float(rc["min_signal_confidence"])
    out = []
    for s in signals or []:
        if s.get("type") in types and float(s.get("confidence") or 0) >= floor:
            out.append(s)
    return out


def eligibility(turn: dict, cfg: dict) -> str | None:
    """返回不可重放的原因；可重放返回 None。"""
    if turn.get("prompt_origin") not in set(cfg["data"]["prompt_origins"]):
        return "prompt_origin"
    if not turn.get("injected_ids"):
        return "nothing_injected"  # 没送达的记忆直接判零
    if not (turn.get("prompt_preview") or turn.get("prompt")):
        return "no_prompt_text"
    return None


def first_delivery_ids(turns: dict) -> dict:
    """记忆 id → 首次送达的 check_id（按时间）。新规则首次送达是高杠杆轮次之一。"""
    first: dict = {}
    for turn in sorted(turns.values(), key=lambda t: str(t.get("at") or "")):
        for mid in turn.get("injected_ids") or []:
            first.setdefault(mid, turn["check_id"])
    return first


def select_turns(turns: dict, signals_by_check: dict, cfg: dict, *, already_replayed: set | None = None,
                 max_turns: int | None = None) -> dict:
    """挑重放轮次。返回 {selected:[{check_id,reason,kind}], pool:{...}, ...}。

    池 = 可重放轮（有注入、有提问文本、来源是真实用户提问）。
    高杠杆 = 池里之后出现纠正/重问/测试失败/回滚信号、或含"首次送达"记忆的轮；
    对照 = 池里其余轮的随机小部分。总数取 池×high_leverage_fraction 与 nightly_max_turns 的较小者，
    其中对照约占 control_fraction/(high_leverage_fraction+control_fraction)... 但至少保证有对照时留 1 个位置。
    """
    rc = cfg["replay"]
    already = already_replayed or set()
    excluded: dict = {}
    pool = {}
    for cid, turn in turns.items():
        why = eligibility(turn, cfg)
        if why:
            excluded[why] = excluded.get(why, 0) + 1
        elif cid in already:
            excluded["already_replayed"] = excluded.get("already_replayed", 0) + 1
        else:
            pool[cid] = turn
    firsts = {mid: cid for mid, cid in first_delivery_ids(turns).items()}
    lever, rest = [], []
    for cid, turn in pool.items():
        sigs = leverage_signals(signals_by_check.get(cid, []), cfg)
        new_rule = [m for m in turn["injected_ids"] if firsts.get(m) == cid] if rc.get("first_delivery_leverage") else []
        if sigs or new_rule:
            reasons = sorted({s["type"] for s in sigs}) + (["first_delivery"] if new_rule else [])
            lever.append((cid, reasons))
        else:
            rest.append(cid)
    cap = int(max_turns if max_turns is not None else rc["nightly_max_turns"])
    replayed_n = excluded.get("already_replayed", 0)
    # 累计比例：已重放 + 新选 ≈ 全部可重放轮的 (高杠杆比例 + 对照比例)，不会靠逐夜消耗把整池重放完
    target_total = math.ceil((len(pool) + replayed_n) * (float(rc["high_leverage_fraction"]) + float(rc["control_fraction"])))
    target = max(0, target_total - replayed_n) if pool else 0
    budget = min(cap, target)
    n_control = min(len(rest), max(1 if budget >= 1 and rest else 0,
                                   round(budget * float(rc["control_fraction"]) / max(1e-9, float(rc["high_leverage_fraction"]) + float(rc["control_fraction"])))))
    lever.sort(key=lambda x: _h("lever", x[0]))
    chosen = [{"check_id": cid, "reason": reasons, "stratum": "high_leverage"} for cid, reasons in lever[:max(0, budget - n_control)]]
    controls = sorted(rest, key=lambda c: _h("control", c))[:n_control]
    chosen += [{"check_id": cid, "reason": ["random_control"], "stratum": "control"} for cid in controls]
    for item in chosen:
        item["kind"] = task_kind(signals_by_check.get(item["check_id"], []))
    return {"selected": chosen[:budget] if budget else [], "pool_size": len(pool), "high_leverage_available": len(lever),
            "control_available": len(rest), "excluded": excluded, "budget_turns": budget}


# ---------------------------------------------------------------- 配对输入

def build_task(turn: dict, selection: dict, cfg: dict) -> dict:
    """一轮 → 一个重放任务（落盘即任务包的一项）。

    arms: 整体对照两臂；单删臂在整体有差异后由 expand_single_drops 追加。
    memories 里带的是当时送达的记忆原文预览（旧回执才有；缺失标 text_missing，重放时该条无法构造，计入报告）。
    """
    mem = [{"id": m["id"], "score": m.get("score"), "type": m.get("type"), "text": m.get("text"),
            "text_missing": not m.get("text")} for m in turn["injected"]]
    return {
        "schema": "ep.utility.task.v1", "task_id": "ut-" + _h(turn["check_id"])[:16], "check_id": turn["check_id"],
        "kind": selection["kind"], "stratum": selection["stratum"], "reason": selection["reason"],
        "host": turn.get("host"), "model": turn.get("model"), "session_id": turn.get("session_id"),
        "prompt": turn.get("prompt") or turn.get("prompt_preview"),
        "prompt_truncated": turn.get("prompt") is None,
        "transcript_path": turn.get("transcript_path"),
        "memories": mem,
        "arms": [{"arm": ARM_WITH, "drop": []}, {"arm": ARM_WITHOUT, "drop": [m["id"] for m in mem]}],
        "needs_sandbox": selection["kind"] == CODING,
        "runs_initial": cfg["replay"]["runs_initial"], "runs_max": cfg["replay"]["runs_escalated"],
    }


def render_arm_prompt(task: dict, arm: dict) -> str:
    """一个臂实际发给模型的用户消息：保留的记忆块（如有）+ 原提问。两臂只差记忆块。"""
    drop = set(arm.get("drop") or [])
    kept = [m for m in task["memories"] if m["id"] not in drop and m.get("text")]
    if not kept:
        return str(task["prompt"])
    block = "\n".join(f"- {m['text']}" for m in kept)
    return f"以下是与你对话的用户相关的记忆（可能与当前问题相关，也可能无关，请自行判断）：\n{block}\n\n用户的提问：\n{task['prompt']}"


def expand_single_drops(task: dict, outcome: dict, cfg: dict) -> list[dict]:
    """整体对照有差异（带了才对 / 带了反而错）才逐条单删；按送达分数取前 max_single_drops 条（有原文的）。"""
    if outcome.get("outcome") not in ("mem_helps", "mem_hurts"):
        return []
    mems = [m for m in task["memories"] if m.get("text")]
    mems.sort(key=lambda m: -(m.get("score") or 0))
    limit = int(cfg["replay"]["max_single_drops"])
    if len(mems) <= 1:
        return []  # 只有一条时整体对照就是它自己
    return [{"arm": f"drop:{m['id']}", "drop": [m["id"]], "memory_id": m["id"]} for m in mems[:limit]]


# ---------------------------------------------------------------- 估算

def estimate_tokens(tasks: list[dict], cfg: dict) -> dict:
    rc = cfg["replay"]
    cpt = float(rc["chars_per_token"])
    per_task = []
    for t in tasks:
        arms = list(t["arms"])
        total = 0
        for arm in arms:
            inp = len(render_arm_prompt(t, arm)) / cpt + rc["overhead_tokens"]
            total += (inp + rc["assumed_output_tokens"]) * rc["runs_initial"]
        # 判定器：对话类每个整体对照两次（位置互换）
        judge = 0
        if t["kind"] == DIALOG:
            judge = 2 * (len(str(t["prompt"])) / cpt + 2 * rc["assumed_output_tokens"] + rc["overhead_tokens"])
        # 悲观上界：整体有差异时单删（max_single_drops 条）+ 临界翻转补跑到 runs_max
        mid = sum((len(render_arm_prompt(t, {"drop": []})) / cpt + rc["overhead_tokens"] + rc["assumed_output_tokens"])
                  for _ in range(min(len(t["memories"]), rc["max_single_drops"])))
        per_task.append({"task_id": t["task_id"], "base": round(total + judge),
                         "upper": round((total + judge) * rc["runs_escalated"] / max(1, rc["runs_initial"]) + mid * rc["runs_escalated"])})
    return {"tasks": len(tasks), "expected_tokens": sum(p["base"] for p in per_task),
            "upper_bound_tokens": sum(p["upper"] for p in per_task), "per_task": per_task,
            "assumptions": {"chars_per_token": cpt, "assumed_output_tokens": rc["assumed_output_tokens"],
                            "note": "expected = 整体两臂×首轮 + 对话判定两次; upper = 补跑到 runs_escalated 并含单删"}}


def apply_token_cap(tasks: list[dict], estimate: dict, cap: int) -> tuple[list[dict], dict]:
    """用"期望值"累计卡上限：超出的任务整体不进包（保守，不做半个任务）。"""
    kept, used = [], 0
    per = {p["task_id"]: p for p in estimate["per_task"]}
    for t in tasks:
        cost = per[t["task_id"]]["base"]
        if used + cost > cap:
            continue
        kept.append(t)
        used += cost
    return kept, {"cap": cap, "kept": len(kept), "dropped_for_cap": len(tasks) - len(kept), "expected_tokens": used}


# ---------------------------------------------------------------- 任务包落盘与断点

def write_pack(tasks: list[dict], out_dir: Path, meta: dict | None = None) -> dict:
    out_dir = Path(out_dir)
    (out_dir / "tasks").mkdir(parents=True, exist_ok=True)
    for t in tasks:
        _atomic(out_dir / "tasks" / f"{t['task_id']}.json", t)
    manifest = {"schema": "ep.utility.pack.v1", "tasks": [t["task_id"] for t in tasks], **(meta or {})}
    _atomic(out_dir / "manifest.json", manifest)
    return manifest


def _atomic(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load_pack(pack_dir: Path) -> list[dict]:
    manifest = json.loads((Path(pack_dir) / "manifest.json").read_text(encoding="utf-8"))
    return [json.loads((Path(pack_dir) / "tasks" / f"{tid}.json").read_text(encoding="utf-8")) for tid in manifest["tasks"]]


def result_path(pack_dir: Path, task_id: str) -> Path:
    return Path(pack_dir) / "results" / f"{task_id}.json"


def load_result(pack_dir: Path, task_id: str) -> dict | None:
    try:
        return json.loads(result_path(pack_dir, task_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_result(pack_dir: Path, task_id: str, result: dict) -> None:
    path = result_path(pack_dir, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic(path, result)


# ---------------------------------------------------------------- 配对统计

def _tally(passes: list) -> dict:
    return {"pass": sum(1 for p in passes if p is True), "fail": sum(1 for p in passes if p is False),
            "invalid": sum(1 for p in passes if p is None)}


def paired_disagree(without: list, with_: list) -> bool:
    seen = list(without) + list(with_)
    return not without or not with_ or None in seen or len(set(seen)) != 1


def paired_outcome(without: list, with_: list) -> dict:
    """每边按有效运行多数判对错（True/False/None）。打平或没有有效运行 → inconclusive。
    stable = 两边各自全部一致且无无效运行。"""
    a, b = _tally(without), _tally(with_)
    if a["pass"] == a["fail"] or b["pass"] == b["fail"]:
        outcome = "inconclusive"
    else:
        a_ok, b_ok = a["pass"] > a["fail"], b["pass"] > b["fail"]
        outcome = ("both_pass" if b_ok else "mem_hurts") if a_ok else ("mem_helps" if b_ok else "both_fail")
    stable = outcome != "inconclusive" and all(not t["invalid"] and not (t["pass"] and t["fail"]) for t in (a, b))
    return {"outcome": outcome, "stable": stable, "without": a, "with": b}
