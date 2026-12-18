"""K1 的执行与入账：dry-run 计划、跑任务包（真调模型，走 lib.llm_entry）、读结果入账（K2+K3+K4）。

三步彼此独立，都可断点续做：
  plan   选轮 + 估 token + 可选落任务包（不调模型）
  run    读任务包，对缺的臂调模型生成回答，每次调用后立即落盘；预算触线保存断点退出
  ingest 读结果 → 判定（编码走确定性，对话走异源盲评+位置互换）→ 根因分流 → 写信用库
"""
from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

from . import utility_judge as J
from . import utility_rootcause as RC
from . import utility_select as S
from .utility_config import family_of_host
from .utility_credits import CreditStore


def plan(cfg: dict, turns: dict, signals_by_check: dict, *, replayed: set | None = None, max_turns: int | None = None,
         max_tokens: int | None = None) -> dict:
    sel = S.select_turns(turns, signals_by_check, cfg, already_replayed=replayed, max_turns=max_turns)
    tasks = [S.build_task(turns[s["check_id"]], s, cfg) for s in sel["selected"]]
    est = S.estimate_tokens(tasks, cfg)
    cap = int(max_tokens if max_tokens is not None else cfg["replay"]["nightly_max_tokens"])
    kept, cap_info = S.apply_token_cap(tasks, est, cap)
    missing_text = sum(1 for t in kept if all(m["text_missing"] for m in t["memories"]))
    return {"selection": sel, "tasks": kept, "estimate": S.estimate_tokens(kept, cfg), "cap": cap_info,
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


def _pair_outcome(task: dict, with_runs: list[dict], without_runs: list[dict], judge: J.BlindJudge | None) -> tuple[dict, str]:
    if task["kind"] == S.CODING:
        w = [J.deterministic_pass(r) for r in with_runs]
        wo = [J.deterministic_pass(r) for r in without_runs]
        return S.paired_outcome(wo, w), "deterministic"
    if judge is None:
        return {"outcome": "inconclusive", "stable": False, "votes": {}}, "judge"
    background = J.render_background([m.get("text") for m in task.get("memories") or []])
    verdicts = [judge.judge(task["prompt"], a["answer"], b["answer"], background)["verdict"]
                for a, b in zip(with_runs, without_runs)]
    return J.dialog_outcome(verdicts), "judge"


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
        outcome, basis = _pair_outcome(task, with_runs, without_runs, judge)
        label = outcome["outcome"]
        rc = rootcause_fn(task, result)
        summary["outcomes"][label] = summary["outcomes"].get(label, 0) + 1
        changed = False
        if label != "inconclusive":
            changed = store.record_pair(task=task, family=family, outcome=label, stable=outcome["stable"], basis=basis,
                                        root_cause=rc["cause"], batch_id=batch_id)
            summary["ingested"] += int(changed)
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
            sub, sub_basis = _pair_outcome(task, with_runs[:len(drop_runs)], drop_runs, judge)
            sub_label = sub["outcome"]
            if sub_label == "inconclusive":
                continue
            delta, note = RC.gate_delta(DELTA.get(sub_label, 0), rc, measured=True)
            summary["events"] += int(store.record_event(task=task, memory_id=arm["memory_id"], family=family, delta=delta,
                                                        basis=sub_basis, stable=sub["stable"], scope="drop",
                                                        root_cause=rc["cause"], gate_note=note, batch_id=batch_id))
    return summary
