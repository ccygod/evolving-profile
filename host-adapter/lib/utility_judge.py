"""K2 判定方式。

编码轮次：优先确定性结果（测试通过与否、是否被回滚），不调模型。
对话轮次：异源盲评 + 位置互换——裁判与执行不同模型家族；先写理由后打分；
A/B 各判一次（互换位置），两次不一致记为平。裁判看不到哪边带了记忆。
"""
from __future__ import annotations

import json
import re

from .utility_config import family_of_model


class JudgeError(RuntimeError):
    pass


def deterministic_pass(run: dict) -> bool | None:
    """编码轮次一次运行的对错：被回滚算错；测试通过与否为准；没有测试结果判不出（None）。"""
    if run.get("reverted") is True:
        return False
    passed = run.get("tests_passed")
    if passed is True or passed is False:
        return passed
    return None


def coding_outcome_inputs(runs: list[dict]) -> tuple[list, list]:
    """一个任务的全部运行 → (不带记忆各次对错, 带记忆各次对错)。"""
    without = [deterministic_pass(r) for r in runs if r.get("arm") == "without_memory"]
    with_ = [deterministic_pass(r) for r in runs if r.get("arm") == "with_memory"]
    return without, with_


JUDGE_TEMPLATE = (
    "你是一名严格、公正的评审。下面是用户的提问和两个回答（A 与 B）。请只依据回答对提问的实际帮助来评判，"
    "不要因为回答更长、更有礼貌或排在前面而加分。\n\n"
    "{background}"
    "【用户的提问】\n{question}\n\n【回答 A】\n{a}\n\n【回答 B】\n{b}\n\n"
    "请只输出一个 JSON 对象，键的顺序必须是：先 \"reason\"（先写评判理由，三句话以内），"
    "再 \"score_a\"、\"score_b\"（1 到 10 的整数）。不要输出其他内容。")


BACKGROUND_TEMPLATE = (
    "【用户的已知背景（两位回答者可能依据其中的部分内容，也可能一无所知；背景内的事实可信，"
    "回答里与背景相符的具体细节不算编造，与背景相悖的才算错）】\n{items}\n\n")


def render_background(memory_texts: list[str] | None, *, limit: int = 8, chars: int = 400) -> str:
    """把本轮送达的记忆正文作为裁判的背景材料（不标明哪一边用了它们，盲评仍成立）。没有则返回空串。"""
    rows = [str(t).strip().replace("\n", " ")[:chars] for t in (memory_texts or []) if str(t or "").strip()][:limit]
    return BACKGROUND_TEMPLATE.format(items="\n".join(f"- {r}" for r in rows)) if rows else ""


def parse_judgement(raw: str) -> dict | None:
    """解析裁判输出；理由必须先于分数、且非空，否则这一轮作废（None）。"""
    text = str(raw or "")
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    blob = m.group(0)
    try:
        data = json.loads(blob)
    except ValueError:
        return None
    reason = str(data.get("reason") or "").strip()
    try:
        sa, sb = int(data["score_a"]), int(data["score_b"])
    except (KeyError, TypeError, ValueError):
        return None
    if not reason or not (1 <= sa <= 10 and 1 <= sb <= 10):
        return None
    pos = {k: blob.find(f'"{k}"') for k in ("reason", "score_a", "score_b")}
    if min(pos.values()) < 0 or pos["reason"] > min(pos["score_a"], pos["score_b"]):
        return None  # 先打分后补理由
    return {"reason": reason[:400], "score_a": sa, "score_b": sb}


class BlindJudge:
    """异源盲评 + 位置互换。judge_fn(prompt: str) -> str 由调用方提供（真实实现走 lib.llm_entry）。"""

    def __init__(self, judge_fn, *, judge_model: str, exec_model: str, require_different_family: bool = True,
                 swap_positions: bool = True, margin: int = 1):
        jf, ef = family_of_model(judge_model), family_of_model(exec_model)
        if require_different_family and (jf == ef or "unknown" in (jf, ef)):
            raise JudgeError(f"judge_family_not_distinct:{jf}/{ef}")
        self.judge_fn, self.swap, self.margin = judge_fn, bool(swap_positions), int(margin)
        self.judge_family, self.exec_family = jf, ef

    def _round(self, question: str, a: str, b: str, background: str = "") -> dict | None:
        parsed = parse_judgement(self.judge_fn(JUDGE_TEMPLATE.format(question=question, a=a, b=b, background=background)))
        if parsed is None:
            return None
        diff = parsed["score_a"] - parsed["score_b"]
        winner = "A" if diff >= self.margin else "B" if -diff >= self.margin else "tie"
        return {**parsed, "winner": winner}

    def judge(self, question: str, answer_with: str, answer_without: str, background: str = "") -> dict:
        """verdict: with / without / tie / None（有一轮作废）。两轮不一致 → tie 且 consistent=False。"""
        r1 = self._round(question, answer_with, answer_without, background)  # A=带记忆
        rounds = [r1]
        if self.swap:
            rounds.append(self._round(question, answer_without, answer_with, background))  # A=不带
        if any(r is None for r in rounds):
            return {"verdict": None, "consistent": None, "rounds": rounds}
        picks = []
        picks.append({"A": "with", "B": "without", "tie": "tie"}[r1["winner"]])
        if self.swap:
            picks.append({"A": "without", "B": "with", "tie": "tie"}[rounds[1]["winner"]])
        consistent = len(set(picks)) == 1
        return {"verdict": picks[0] if consistent else "tie", "consistent": consistent, "rounds": rounds,
                "judge_family": self.judge_family, "exec_family": self.exec_family}


def dialog_outcome(verdicts: list) -> dict:
    """一个任务多次运行的判定 → 结果。多数决；无有效判定 inconclusive。"""
    valid = [v for v in verdicts if v in ("with", "without", "tie")]
    if not valid:
        return {"outcome": "inconclusive", "stable": False, "votes": {}}
    votes = {k: valid.count(k) for k in ("with", "without", "tie")}
    top = max(votes.values())
    winners = [k for k, v in votes.items() if v == top]
    if len(winners) != 1:
        return {"outcome": "inconclusive", "stable": False, "votes": votes}
    outcome = {"with": "mem_helps", "without": "mem_hurts", "tie": "tie"}[winners[0]]
    return {"outcome": outcome, "stable": top == len(verdicts), "votes": votes}
