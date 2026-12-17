"""J3 回放升级：冻结快照、每例 3 次、三态判读、每晚 token 预估。

本模块不调模型：meta-replay.py 负责真正跑，本模块给它提供
  * ``freeze_snapshot``  回放用的文档版本、检索配置、模型标识一并固定下来（随结果落盘，之后可复核“当时到底测的是什么”）
  * ``tri_state``        一边（通常是“无补丁”那一边）N 次里失败几次 → reproduced / absent / unstable / invalid
  * ``classify_replay``  A、B 两边合起来的裁决，区分“噪声”与“真没问题”
  * ``estimate_nightly_tokens``  每晚回放预估 token（假设值可调，真实成本以首次实跑回填）
统计复用 lib/eval_stats.py（Wilson 区间）。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

try:
    from . import eval_stats
    from .flywheel_common import iso, now_local
except ImportError:  # 直接把 lib 目录放进 sys.path 时
    import eval_stats  # type: ignore
    from flywheel_common import iso, now_local  # type: ignore

RETRIEVAL_KEYS = ("backend", "fusion", "lexical_weight", "vector_weight", "top_k", "chunks_per_doc", "token_budget",
                  "chunk_chars", "embedding_model", "vector_pool", "min_score")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def freeze_snapshot(base: str, docs: list[str], read_doc: Callable[[str], str | None], retrieval: dict | None,
                    models: dict, now: str | None = None) -> dict:
    """冻结一次回放的“考场”。
    base：知识库提交号；docs：要记哈希的文档相对路径（规则文档、宪章等）；read_doc(rel)：读出该提交里的文档文本（读不到返回 None）；
    retrieval：检索配置（只取影响结果的键）；models：{"executor": 模型标识, "judge": 裁判标识}。
    返回的 snapshot_id 只由内容决定（同样的考场得到同样的 id），不含时间。"""
    doc_hash = {rel: (_sha(t) if (t := read_doc(rel)) is not None else "missing") for rel in sorted(docs)}
    ret = {k: (retrieval or {}).get(k) for k in RETRIEVAL_KEYS if k in (retrieval or {})}
    body = {"base": base, "docs": doc_hash, "retrieval": ret, "models": dict(models)}
    sid = "snap-" + _sha(json.dumps(body, sort_keys=True, ensure_ascii=False))
    return {"snapshot_id": sid, **body, "frozen_at": now or iso(now_local())}


def snapshot_diff(a: dict, b: dict) -> list[str]:
    """两次回放的考场差异；不同快照的结果不能直接比。"""
    out = []
    for k in ("base", "retrieval", "models"):
        if a.get(k) != b.get(k):
            out.append(k)
    for rel in sorted(set(a.get("docs") or {}) | set(b.get("docs") or {})):
        if (a.get("docs") or {}).get(rel) != (b.get("docs") or {}).get(rel):
            out.append(f"doc:{rel}")
    return out


def tri_state(passes: list, min_valid: int = 2) -> dict:
    """一边 N 次运行的三态。passes 每项 True（没出错）/ False（出错）/ None（无效，不计）。
      reproduced：有效运行全部出错（稳定复现）
      absent：有效运行全部没出错（真没问题，不是碰巧）
      unstable：有对有错（噪声，样本再大一点才能下结论）
      invalid：有效运行不足 min_valid 次
    fail_rate 附 Wilson 区间。"""
    valid = [p for p in passes if p is not None]
    fails = sum(1 for p in valid if p is False)
    n = len(valid)
    if n < min_valid:
        state = "invalid"
    elif fails == n:
        state = "reproduced"
    elif fails == 0:
        state = "absent"
    else:
        state = "unstable"
    return {"state": state, "n": n, "fail": fails, "invalid": len(passes) - n,
            "fail_rate": round(fails / n, 3) if n else None, "ci95": eval_stats.wilson(fails, n)}


def classify_replay(a_passes: list, b_passes: list) -> dict:
    """“无补丁 A / 有补丁 B”合起来的裁决（补充 meta-replay 原有的 verdict 文字，不替换它）。
      verified          A 多数出错（≥2 次）且 B 全对。a_state 再区分 reproduced（3/3 稳定）与 unstable（噪声里的复现，权重低）
      unreproduced_clean  A 全对：当前模型下真没问题，补丁可能已不需要（退役候选，动手前结合 J12 到期与别的模型再确认）
      unreproduced_noisy  A 偶发出错（<2 次）：可能是噪声，不能据此加规则也不能据此退役，需要补跑
      not_fixed         B 仍出错
      incomplete        B 有无效运行或 A 无效，先补跑
    """
    a, b = tri_state(a_passes), tri_state(b_passes)
    if a["state"] == "invalid" or b["invalid"] or b["n"] == 0:
        verdict = "incomplete"
    elif b["fail"]:
        verdict = "not_fixed"
    elif a["fail"] >= 2:
        verdict = "verified"
    elif a["state"] == "absent":
        verdict = "unreproduced_clean"
    else:
        verdict = "unreproduced_noisy"
    label = {"verified": "通过：无补丁时复现、加补丁后消失" + ("（稳定）" if a["state"] == "reproduced" else "（无补丁一侧不稳定，权重较低）"),
             "unreproduced_clean": f"未复现（真没问题）：无补丁 {a['n']} 次全部做对，当前模型下这条可能已不需要",
             "unreproduced_noisy": f"未复现（可能是噪声）：无补丁出错 {a['fail']}/{a['n']} 次，不稳定，补跑后再判",
             "not_fixed": f"未修好：加补丁仍出错 {b['fail']}/{b['n']} 次",
             "incomplete": "判分不完整：有运行无效，补跑后再下结论"}[verdict]
    needs_more = verdict in ("incomplete", "unreproduced_noisy") or (verdict == "verified" and a["state"] == "unstable")
    return {"verdict": verdict, "label": label, "a": a, "b": b, "needs_more_runs": needs_more}


# ---------------------------------------------------------------- 每晚 token 预估

# 假设值（未实测；首次真实运行后用结果行里的 usage 回填）：一次 claude -p 回放（带 Read/Grep/Glob 多轮读文档）
ASSUME = {"agent_in": 18000, "agent_out": 1500, "judge_in": 1800, "judge_out": 120}


def estimate_nightly_tokens(n_origin_cases: int, n_task_cases: int, judge_cases: int, runs: int = 3,
                            assume: dict | None = None, escalate_ratio: float = 0.5) -> dict:
    """每晚回放预估。
    origin 案例：A、B 两边各 runs 次（meta-replay 补丁对照，固定跑满）。
    task 案例（--paired）：每边先 1 次，不一致才补到 runs 次；escalate_ratio 是预计要补跑的案例比例。
    judge 型检查每次运行另付一次裁判调用（Codex，价格口径不同，单列）。"""
    a = {**ASSUME, **(assume or {})}
    origin_runs = n_origin_cases * 2 * runs
    task_runs = int(round(n_task_cases * 2 * (1 + (runs - 1) * escalate_ratio)))
    agent_runs = origin_runs + task_runs
    judge_calls = int(round(judge_cases * 2 * (runs if judge_cases else 0)))
    agent_tok = agent_runs * (a["agent_in"] + a["agent_out"])
    judge_tok = judge_calls * (a["judge_in"] + a["judge_out"])
    return {"agent_runs": agent_runs, "judge_calls": judge_calls, "agent_tokens": agent_tok, "judge_tokens": judge_tok,
            "total_tokens": agent_tok + judge_tok, "assumptions": a,
            "note": "假设值：单次运行输入含系统提示与多轮读文档；首跑后以真实用量回填"}
