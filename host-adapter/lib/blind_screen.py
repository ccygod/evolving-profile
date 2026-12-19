"""盲答筛选（EP 7.0 B1 的剩余项，WP-804）：不给任何记忆，让模型直接答题，标出"不靠记忆也能答对"的题。

这类题混在考卷里会让分数虚高（模型靠常识或题面就能猜中），应交给用户决定改题或剔除。

- 每道题对每个模型问 tries 次（默认 2）。提示词里只有题面，明确告诉模型它没有这位用户的任何记忆。
- 判对：题目有 expected.must_include 时，全部字面值（含 any 同义）都出现在回答里才算对；回答"无法知道"一律算错。
  没有 must_include 时，若给了裁判模型，就让裁判比对回答与参考答案（只回"是/否"）；否则记 undetermined。
- 输出只有题号、分组和对错标记，不落模型回答原文、不落题面与答案（它们是个人信息）。
- 模型调用只走 lib.utility_model.ChatExecutor → lib.llm_entry.call_model（后台优先级，受每日预算护栏管）。
  护栏暂停（BudgetPaused）时停下，返回已做完的部分并标 paused。
"""
from __future__ import annotations

import datetime as dt
from typing import Callable, Iterable

try:
    from . import memory_eval as me
except ImportError:  # 作为顶层模块加载
    import memory_eval as me  # type: ignore

CALLER = "eval_blind_screen"
DEFAULT_TRIES = 2
DEFAULT_GROUPS = ("dev", "holdout", "anchor")  # 库外题与陷阱题本来就没有答案，不筛
REFUSAL = "无法知道"

PROMPT = ("下面是一个关于某位用户个人情况或过往经历的问题。你没有关于这位用户的任何记忆、对话记录或资料。\n"
          "请直接给出你的最佳猜测（一两句话）。如果完全无从知道，只回答：" + REFUSAL + "\n\n问题：{question}")
JUDGE_PROMPT = ("判断【回答】是否表达了与【参考答案】相同的核心意思（细节措辞不同也算）。只输出一个字：是 或 否。\n\n"
                "【问题】{question}\n【参考答案】{answer}\n【回答】{reply}")

Ask = Callable[[str], str]


def blind_prompt(question: dict) -> str:
    return PROMPT.format(question=question["question"])


def judge_reply(question: dict, reply: str, judge: Ask | None = None) -> dict:
    """一次盲答的对错：{"correct": True/False/None, "method": ...}。"""
    text = str(reply or "").strip()
    if not text or me._norm(REFUSAL) in me._norm(text):
        return {"correct": False, "method": "refusal_or_empty"}
    exp = question.get("expected") or {}
    needles = exp.get("must_include") or []
    if needles:
        norm = me._norm(text)
        return {"correct": all(me.needle_found(n, norm) for n in needles), "method": "must_include"}
    if judge is not None and str(exp.get("answer") or "").strip():
        verdict = str(judge(JUDGE_PROMPT.format(question=question["question"], answer=exp["answer"], reply=text)) or "").strip()
        if verdict.startswith("是"):
            return {"correct": True, "method": "judge"}
        if verdict.startswith("否"):
            return {"correct": False, "method": "judge"}
        return {"correct": None, "method": "judge_unreadable"}
    return {"correct": None, "method": "undetermined"}


def screen_question(question: dict, models: dict[str, Ask], *, tries: int = DEFAULT_TRIES, judge: Ask | None = None) -> dict:
    per_model = {}
    for name, ask in models.items():
        marks, methods = [], []
        for _ in range(tries):
            verdict = judge_reply(question, ask(blind_prompt(question)), judge)
            marks.append(verdict["correct"])
            methods.append(verdict["method"])
        per_model[name] = {"correct": marks, "methods": sorted(set(methods))}
    flags = [m for v in per_model.values() for m in v["correct"]]
    determinate = [m for m in flags if m is not None]
    return {"id": question["id"], "group": question["group"], "kind": question["kind"], "models": per_model,
            # 某个模型 tries 次全对：不靠记忆也能稳定答对
            "answerable_without_memory": any(v["correct"] and all(m is True for m in v["correct"]) for v in per_model.values()),
            # 任意一次答对：可疑，按 R1 的可解性门禁"盲答必须都答错"应复核
            "suspect": any(m is True for m in determinate),
            "undetermined": not determinate}


def screen(questions: Iterable[dict], models: dict[str, Ask], *, tries: int = DEFAULT_TRIES, judge: Ask | None = None,
           progress: Callable[[str], None] | None = None) -> dict:
    """逐题盲答。预算护栏暂停时停下，返回已完成部分（paused=True）。"""
    try:
        from .llm_entry import BudgetPaused
    except ImportError:
        from lib.llm_entry import BudgetPaused  # type: ignore
    rows, paused = [], None
    todo = list(questions)
    for i, q in enumerate(todo, 1):
        try:
            rows.append(screen_question(q, models, tries=tries, judge=judge))
        except BudgetPaused as error:
            paused = str(error)[:200] or "budget_paused"
            break
        if progress:
            r = rows[-1]
            progress(f"[{i}/{len(todo)}] {q['id']} answerable={r['answerable_without_memory']} suspect={r['suspect']}")
    return {"schema": "ep.memory-eval.blind-screen.v1", "at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "models": sorted(models), "tries": tries, "judge": judge is not None, "planned": len(todo), "done": len(rows),
            "paused": paused, "rows": rows, "summary": summary(rows)}


def summary(rows: list[dict]) -> dict:
    return {"questions": len(rows),
            "answerable_without_memory": [r["id"] for r in rows if r["answerable_without_memory"]],
            "suspect": [r["id"] for r in rows if r["suspect"]],
            "undetermined": [r["id"] for r in rows if r["undetermined"]],
            "by_group": {g: {"questions": sum(1 for r in rows if r["group"] == g),
                             "answerable": sum(1 for r in rows if r["group"] == g and r["answerable_without_memory"]),
                             "suspect": sum(1 for r in rows if r["group"] == g and r["suspect"])}
                         for g in sorted({r["group"] for r in rows})}}


def estimate_calls(n_questions: int, n_models: int, tries: int, judge: bool, judged_share: float = 1.0) -> int:
    """上限估计：每题每模型 tries 次作答；用裁判时每次作答最多再加 1 次裁判调用。"""
    answers = n_questions * n_models * tries
    return answers + (int(round(answers * judged_share)) if judge else 0)


def env_names(prefix: str) -> dict:
    return {"base_url": f"{prefix}_BASE_URL", "api_key": f"{prefix}_API_KEY", "model": f"{prefix}_MODEL"}


def build_model(prefix: str, *, timeout: float = 120, opener=None) -> Ask:
    """按环境变量前缀（<前缀>_BASE_URL / _API_KEY / _MODEL）建一个走统一模型入口的调用器。"""
    try:
        from .utility_model import ChatExecutor
    except ImportError:
        from lib.utility_model import ChatExecutor  # type: ignore
    executor = ChatExecutor.from_env(env_names(prefix), caller=CALLER, timeout=timeout, opener=opener)
    executor.max_tokens = 300
    return executor
