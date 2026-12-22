"""K1 的执行与入账：dry-run 计划、跑任务包（真调模型，走 lib.llm_entry）、读结果入账（K2+K3+K4）。

三步彼此独立，都可断点续做：
  plan   选轮 + 估 token + 可选落任务包（不调模型）
  run    读任务包，对缺的臂调模型生成回答，每次调用后立即落盘；预算触线保存断点退出
  ingest 读结果 → 判定（编码走确定性，对话走异源盲评+位置互换）→ 根因分流 → 写信用库
"""
from __future__ import annotations

import datetime as _dt
import json
from collections import Counter
from pathlib import Path

from . import utility_judge as J
from . import utility_rootcause as RC
from . import utility_select as S
from .utility_config import family_of_host, feature_enabled
from .utility_credits import CreditStore


def plan(cfg: dict, turns: dict, signals_by_check: dict, *, replayed: set | None = None, max_turns: int | None = None,
         max_tokens: int | None = None, environ=None) -> dict:
    split = feature_enabled(cfg, "sampling_split", environ)
    scale = feature_enabled(cfg, "judge_scale_v2", environ)
    select = S.select_turns_split if split else S.select_turns
    sel = select(turns, signals_by_check, cfg, already_replayed=replayed, max_turns=max_turns)
    tasks = [S.build_task(turns[s["check_id"]], s, cfg) for s in sel["selected"]]
    if split:  # 旧选样的任务包逐字节不变
        delivered = Counter(m for t in turns.values() for m in set(t.get("injected_ids") or []))
        for m in (m for task in tasks for m in task["memories"]):
            m["deliveries"] = delivered[m["id"]]
    est = S.estimate_tokens(tasks, cfg, judge_scale=scale)
    cap = int(max_tokens if max_tokens is not None else cfg["replay"]["nightly_max_tokens"])
    kept, cap_info = S.apply_token_cap(tasks, est, cap)
    missing_text = sum(1 for t in kept if all(m["text_missing"] for m in t["memories"]))
    return {"selection": sel, "tasks": kept, "estimate": S.estimate_tokens(kept, cfg, judge_scale=scale), "cap": cap_info,
            "tasks_without_any_memory_text": missing_text,
            "sandbox_needed": sum(1 for t in kept if t["needs_sandbox"])}


def _runs_for(result: dict, arm: str) -> list[dict]:
    return [r for r in result.get("runs", []) if r["arm"] == arm]


def run_pack(pack_dir: Path, executor, cfg: dict, *, token_cap: int, log=print) -> dict:
    """对任务包里缺的运行调模型。返回 {status: done|paused|capped, tokens, calls}。
    预算触线（BudgetPaused）时已落盘的结果保留，写 checkpoint.json 后返回 status=paused。"""
    from .utility_model import BudgetPaused
    pack_dir = Path(pack_dir)
    used = calls = 0
    status = "done"
    failed: list[dict] = []
    try:
        for task in S.load_pack(pack_dir):
            if task.get("needs_sandbox"):
                continue  # 编码轮次由沙箱运行器填 tests_passed，这里不代跑
            result = S.load_result(pack_dir, task["task_id"]) or {"task_id": task["task_id"], "runs": [], "extra_arms": []}
            arms = list(task["arms"]) + list(result.get("extra_arms") or [])
            target = int(task["runs_max"]) if result.get("escalate") else int(task["runs_initial"])
            task_failed = False
            for arm in arms:
                if task_failed:
                    break
                have = len(_runs_for(result, arm["arm"]))
                for idx in range(have, target):
                    if used >= token_cap:
                        status = "capped"
                        break
                    prompt = S.render_arm_prompt(task, arm)
                    try:
                        out = executor.complete(prompt)
                    except (OSError, ValueError) as error:  # 超时、网关 4xx/5xx、返回体不是 JSON：这一轮跳过，其余照跑
                        failed.append({"task_id": task["task_id"], "error": type(error).__name__})
                        log(f"跳过任务 {task['task_id']}：{type(error).__name__}")
                        task_failed = True
                        break
                    result["runs"].append({"arm": arm["arm"], "run": idx, "answer": out["text"], "tokens": out["tokens"],
                                           "at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")})
                    used += out["tokens"]
                    calls += 1
                    S.save_result(pack_dir, task["task_id"], result)
                if status == "capped":
                    break
            if status == "capped":
                break
    except BudgetPaused as error:
        status = "paused"
        log(f"预算触线，保存断点退出：{error}")
    (pack_dir / "checkpoint.json").write_text(json.dumps(
        {"status": status, "tokens": used, "calls": calls, "failed_tasks": failed,
         "at": _dt.datetime.now(_dt.timezone.utc).isoformat()}), encoding="utf-8")
    return {"status": status, "tokens": used, "calls": calls, "failed_tasks": failed}


def default_rootcause(task: dict, result: dict) -> dict:
    with_runs = _runs_for(result, S.ARM_WITH)
    answer = with_runs[0].get("answer") if with_runs else None
    err = next((r.get("error_class") for r in with_runs if r.get("error_class")), None)
    return RC.classify(memory_texts=[m["text"] for m in task["memories"] if m.get("text")], answer_text=answer,
                       tool_error_class=err)


def _pair_outcome(task: dict, with_runs: list[dict], without_runs: list[dict], judge: J.BlindJudge | None,
                  prior: list[dict] | None = None) -> tuple[dict, str]:
    """prior：结果文件里已存的量表判分（按 run 顺序）。同一对回答不再花钱重判，只判新增的那几对。"""
    if task["kind"] == S.CODING:
        w = [J.deterministic_pass(r) for r in with_runs]
        wo = [J.deterministic_pass(r) for r in without_runs]
        return S.paired_outcome(wo, w), "deterministic"
    if judge is None:
        return {"outcome": "inconclusive", "stable": False, "votes": {}}, "judge"
    background = J.render_background([m.get("text") for m in task.get("memories") or []])
    if isinstance(judge, J.ScaleJudge):
        pairs = list(zip(with_runs, without_runs))
        judgements = list(prior or [])[:len(pairs)]
        judgements += [judge.judge(task["prompt"], a["answer"], b["answer"], background) for a, b in pairs[len(judgements):]]
        out = J.scale_outcome(judgements, judge.tie_band)
        out["judgements"] = judgements
        return out, "judge"
    verdicts = [judge.judge(task["prompt"], a["answer"], b["answer"], background)["verdict"]
                for a, b in zip(with_runs, without_runs)]
    return J.dialog_outcome(verdicts), "judge"


def _record_meta(store: CreditStore, task: dict, family: str, outcome: dict, batch_id: str) -> bool:
    """两队列或量表打开时才写 pair_meta；都没有（旧任务 + 旧裁判）时什么也不写。"""
    if not task.get("queue") and "judgements" not in outcome:
        return False
    judge = None
    if "judgements" in outcome:
        judge = {"delta": outcome.get("delta"), "deltas": outcome.get("deltas"), "stable": outcome.get("stable"),
                 "runs": outcome["judgements"]}
    return store.record_meta(task=task, family=family, queue=task.get("queue"), outcome=outcome["outcome"],
                             delta=outcome.get("delta"), scale="v2" if judge else None, sampling=task.get("sampling"),
                             judge=judge, batch_id=batch_id)


DELTA = {"mem_helps": 1, "mem_hurts": -1}


def ingest_pack(pack_dir: Path, store: CreditStore, cfg: dict, *, judge: J.BlindJudge | None, batch_id: str,
                rootcause_fn=default_rootcause) -> dict:
    """读结果入账。整体对照 → pair_results；单删臂 / 单条记忆的整体对照 → memory_events。
    整体有差异且还没单删结果的任务，写 extra_arms 请求下一轮 run；两边不稳定的写 escalate。"""
    pack_dir = Path(pack_dir)
    summary = {"tasks": 0, "ingested": 0, "pending": 0, "outcomes": {}, "events": 0, "followups": 0, "escalations": 0}
    for task in S.load_pack(pack_dir):
        summary["tasks"] += 1
        result = S.load_result(pack_dir, task["task_id"])
        if not result:
            summary["pending"] += 1
            continue
        with_runs, without_runs = _runs_for(result, S.ARM_WITH), _runs_for(result, S.ARM_WITHOUT)
        if not with_runs or not without_runs:
            summary["pending"] += 1
            continue
        family = family_of_host(cfg, task.get("host"))
        outcome, basis = _pair_outcome(task, with_runs, without_runs, judge,
                                       prior=(result.get("judge_scale") or {}).get("runs"))
        label = outcome["outcome"]
        rc = rootcause_fn(task, result)
        summary["outcomes"][label] = summary["outcomes"].get(label, 0) + 1
        changed = False
        if label != "inconclusive":
            if task.get("queue"):  # 两队列选样：排错队列写 debug_pair_results，整体队列照旧进 pair_results
                changed = store.record_pair(task=task, family=family, outcome=label, stable=outcome["stable"], basis=basis,
                                            root_cause=rc["cause"], batch_id=batch_id, queue=task["queue"])
                summary.setdefault("by_queue", {}).setdefault(task["queue"], 0)
                summary["by_queue"][task["queue"]] += int(changed)
            else:
                changed = store.record_pair(task=task, family=family, outcome=label, stable=outcome["stable"], basis=basis,
                                            root_cause=rc["cause"], batch_id=batch_id)
            summary["ingested"] += int(changed)
            if changed and _record_meta(store, task, family, outcome, batch_id) and "judgements" in outcome:
                result["judge_scale"] = {"delta": outcome.get("delta"), "deltas": outcome.get("deltas"),
                                         "runs": outcome["judgements"]}
                S.save_result(pack_dir, task["task_id"], result)
        elif len(with_runs) < task["runs_max"] and not result.get("escalate"):
            result["escalate"] = True  # 判不出或打平：补跑到 runs_max
            S.save_result(pack_dir, task["task_id"], result)
            summary["escalations"] += 1
        if label in DELTA and not outcome["stable"] and len(with_runs) < task["runs_max"] and not result.get("escalate"):
            result["escalate"] = True  # 临界翻转：补跑到 3 次
            S.save_result(pack_dir, task["task_id"], result)
            summary["escalations"] += 1
        texted = [m for m in task["memories"] if m.get("text")]
        if label in DELTA and len(task["memories"]) == 1 and texted:
            delta, note = RC.gate_delta(DELTA[label], rc, measured=True)
            summary["events"] += int(store.record_event(task=task, memory_id=texted[0]["id"], family=family, delta=delta,
                                                        basis=basis, stable=outcome["stable"], scope="set1",
                                                        root_cause=rc["cause"], gate_note=note, batch_id=batch_id))
        elif label in DELTA and not result.get("extra_arms"):
            extra = S.expand_single_drops(task, outcome, cfg)
            if extra:
                result["extra_arms"] = extra
                S.save_result(pack_dir, task["task_id"], result)
                summary["followups"] += len(extra)
        for arm in result.get("extra_arms") or []:
            drop_runs = _runs_for(result, arm["arm"])
            if not drop_runs:
                continue
            # 这条记忆的效应 = 带全部记忆 相对 去掉它之后：with_all 好于 drop → 它有益
            sub, sub_basis = _pair_outcome(task, with_runs[:len(drop_runs)], drop_runs, judge,
                                           prior=((result.get("judge_scale_drops") or {}).get(arm["arm"]) or {}).get("runs"))
            sub_label = sub["outcome"]
            if "judgements" in sub and sub_label != "inconclusive":
                result.setdefault("judge_scale_drops", {})[arm["arm"]] = {"delta": sub.get("delta"), "runs": sub["judgements"]}
                S.save_result(pack_dir, task["task_id"], result)
            if sub_label == "inconclusive":
                continue
            delta, note = RC.gate_delta(DELTA.get(sub_label, 0), rc, measured=True)
            summary["events"] += int(store.record_event(task=task, memory_id=arm["memory_id"], family=family, delta=delta,
                                                        basis=sub_basis, stable=sub["stable"], scope="drop",
                                                        root_cause=rc["cause"], gate_note=note, batch_id=batch_id))
    return summary


# ---------------------------------------------------------------- 旧对照重判（judge_scale_v2 上线验证用）

class RejudgeStop(Exception):
    """重判时词元到顶：已判完的照样汇总。"""


def rejudge_packs(packs: list, old_judge: J.BlindJudge, new_judge: J.ScaleJudge, *, stored: dict | None = None,
                  tie_band: float = 0.25, rejudge_old: bool = False) -> dict:
    """同一批已生成的回答，旧裁判（或信用库里已记的结果 stored: task_id → outcome）与量表裁判各判一次，
    汇总方向一致率、平局比例、两次顺序一致率、位置偏差与差值分布。不写信用库。"""
    from .utility_report import paired_delta_summary
    stored = stored or {}
    rows, stopped = [], None
    try:
        for pack in packs:
            for path in sorted((Path(pack) / "tasks").glob("*.json")):  # 跟进轮会缩小 manifest，按目录读全部任务
                task = json.loads(path.read_text(encoding="utf-8"))
                if task.get("kind") != S.DIALOG or task.get("needs_sandbox"):
                    continue
                result = S.load_result(pack, task["task_id"]) or {}
                w = [r for r in result.get("runs", []) if r["arm"] == S.ARM_WITH]
                wo = [r for r in result.get("runs", []) if r["arm"] == S.ARM_WITHOUT]
                if not w or not wo:
                    continue
                bg = J.render_background([m.get("text") for m in task.get("memories") or []])
                old_src = "stored" if task["task_id"] in stored and not rejudge_old else "rejudged"
                if old_src == "stored":
                    old = stored[task["task_id"]]
                else:
                    old = J.dialog_outcome([old_judge.judge(task["prompt"], a["answer"], b["answer"], bg)["verdict"]
                                            for a, b in zip(w, wo)])["outcome"]
                js = [new_judge.judge(task["prompt"], a["answer"], b["answer"], bg) for a, b in zip(w, wo)]
                new = J.scale_outcome(js, tie_band)
                biases = [j["position_bias"] for j in js if j.get("position_bias") is not None]
                rows.append({"pack": Path(pack).name, "task_id": task["task_id"], "stratum": task.get("stratum"),
                             "old_outcome": old, "old_source": old_src, "new_outcome": new["outcome"], "delta": new["delta"],
                             "position_bias": round(sum(biases) / len(biases), 4) if biases else None,
                             "orders_agree": all(j.get("consistent") for j in js)})
    except RejudgeStop:
        stopped = "max_tokens"
    decisive = ("mem_helps", "mem_hurts")
    both = [r for r in rows if r["old_outcome"] in decisive and r["new_outcome"] in decisive]
    valid_old = [r for r in rows if r["old_outcome"] != "inconclusive"]
    valid_new = [r for r in rows if r["new_outcome"] != "inconclusive"]
    deltas = [r["delta"] for r in rows if r["delta"] is not None]
    biases = [r["position_bias"] for r in rows if r["position_bias"] is not None]
    summary = {
        "pairs": len(rows), "tokens": None, "stopped": stopped, "tie_band": tie_band,
        "direction_agreement": {"n_both_decisive": len(both),
                                "agree": sum(1 for r in both if r["old_outcome"] == r["new_outcome"]),
                                "rate": round(sum(1 for r in both if r["old_outcome"] == r["new_outcome"]) / len(both), 3) if both else None},
        "tie_rate_old": round(sum(1 for r in valid_old if r["old_outcome"] == "tie") / len(valid_old), 3) if valid_old else None,
        "tie_rate_new": round(sum(1 for r in valid_new if r["new_outcome"] == "tie") / len(valid_new), 3) if valid_new else None,
        "old_ties_resolved_by_new": sum(1 for r in rows if r["old_outcome"] == "tie" and r["new_outcome"] in decisive),
        "inconclusive_new": len(rows) - len(valid_new),
        "orders_agree_rate": round(sum(1 for r in rows if r["orders_agree"]) / len(rows), 3) if rows else None,
        "position_bias_mean": round(sum(biases) / len(biases), 4) if biases else None,
        "delta": paired_delta_summary(deltas),
        "note": "全部旧样本来自旧选样（偏向被纠正的轮次），这里的差值均值不是整体效果估计，只用来校验量表",
    }
    return {"summary": summary, "pairs": rows}
