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


# ---------------------------------------------------------------- 多维量表（judge_scale_v2，默认关）
#
# 每个回答按四个维度各打 1–5 分；同一对回答按 A/B 与 B/A 两种顺序各评一次。
# 每种顺序得一个差值（带记忆均分 − 不带记忆均分），两次取平均：裁判若固定偏向某个位置 b，
# 两次差值分别是 d+b 与 d−b，平均后正好是 d。差值是连续的，平局只在 |差值| < tie_band 时出现。

SCALE_DIMENSIONS = (
    ("correct", "答对了没有",
     "5=完全正确且解决了问题；4=基本正确，有小瑕疵；3=部分正确或缺了关键部分；2=大部分错误；1=错误或答非所问"),
    ("context", "该用的背景用上没有",
     "5=该用的背景都用上且准确（问题本不需要背景、回答也没受影响时同样给 5）；4=用上了主要的背景；"
     "3=漏了一部分重要背景；2=基本没用上相关背景，只给了泛泛的回答；1=与已知背景相矛盾"),
    ("distraction", "有没有被无关或过时的内容带偏",
     "5=没有引入任何无关或过时内容；4=有少量无关内容但不影响结论；3=无关内容明显，稀释了回答；"
     "2=被无关或过时内容带偏，部分结论错误；1=主要结论被无关或过时内容带偏"),
    ("habit", "是否符合用户的习惯与要求",
     "5=完全符合背景里体现的用户习惯与要求（格式、语言、详略等）；4=基本符合；3=背景里没有相关习惯，或符合与违背各半；"
     "2=部分违背；1=明显违背"),
)
SCALE_KEYS = tuple(k for k, _n, _a in SCALE_DIMENSIONS)

SCALE_TEMPLATE = (
    "你是一名严格、公正的评审。下面是用户的提问和两个回答（A 与 B）。请分别给两个回答按四个维度各打 1 到 5 分，"
    "只依据回答对提问的实际帮助，不要因为回答更长、更有礼貌或排在前面而加分。\n\n"
    "{background}"
    "【评分维度与各档含义】\n{rubric}\n\n"
    "【用户的提问】\n{question}\n\n【回答 A】\n{a}\n\n【回答 B】\n{b}\n\n"
    "请只输出一个 JSON 对象，键的顺序必须是：先 \"reason\"（先写评判理由，三句话以内），"
    "再 \"a\"、\"b\"，各是一个对象，含 {keys} 四个键，值为 1 到 5 的整数。不要输出其他内容。")


def render_rubric() -> str:
    return "\n".join(f"- {key}（{name}）：{anchors}" for key, name, anchors in SCALE_DIMENSIONS)


def parse_scale_judgement(raw: str) -> dict | None:
    """解析量表输出；理由必须先于分数且非空，每个维度都要是 1–5 的整数，否则这一轮作废（None）。"""
    text = str(raw or "")
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    blob = m.group(0)
    try:
        data = json.loads(blob)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    reason = str(data.get("reason") or "").strip()
    if not reason:
        return None
    scores = {}
    for side in ("a", "b"):
        part = data.get(side)
        if not isinstance(part, dict):
            return None
        row = {}
        for key in SCALE_KEYS:
            value = part.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value or not 1 <= value <= 5:
                return None
            row[key] = int(value)
        scores[side] = row
    pos_reason = blob.find('"reason"')
    pos_scores = min(blob.find('"a"'), blob.find('"b"'))
    if pos_reason < 0 or pos_scores < 0 or pos_reason > pos_scores:
        return None  # 先打分后补理由
    return {"reason": reason[:400], "a": scores["a"], "b": scores["b"]}


def _mean(row: dict) -> float:
    return sum(row[k] for k in SCALE_KEYS) / len(SCALE_KEYS)


def verdict_from_delta(delta: float | None, tie_band: float) -> str | None:
    if delta is None:
        return None
    if delta >= tie_band:
        return "with"
    if delta <= -tie_band:
        return "without"
    return "tie"


class ScaleJudge(BlindJudge):
    """异源盲评 + 多维量表 + 顺序互换取平均。构造约束（异家族）与 BlindJudge 相同。

    judge() 的返回在 BlindJudge 的 verdict/consistent/rounds 之外多出：delta（带记忆减不带记忆，−4..4）、
    position_bias（(第一次差值 − 第二次差值)/2，即裁判对 A 位的偏好量）、各顺序的原始分。
    swap_positions=False 时只评一次（不抵消位置偏差，记 swapped=False）。"""

    scale = "v2"

    def __init__(self, judge_fn, *, judge_model: str, exec_model: str, require_different_family: bool = True,
                 swap_positions: bool = True, tie_band: float = 0.25):
        super().__init__(judge_fn, judge_model=judge_model, exec_model=exec_model,
                         require_different_family=require_different_family, swap_positions=swap_positions)
        self.tie_band = float(tie_band)

    def _scale_round(self, question: str, a: str, b: str, background: str, with_is_a: bool) -> dict | None:
        prompt = SCALE_TEMPLATE.format(question=question, a=a, b=b, background=background, rubric=render_rubric(),
                                       keys="、".join(f'"{k}"' for k in SCALE_KEYS))
        parsed = parse_scale_judgement(self.judge_fn(prompt))
        if parsed is None:
            return None
        with_row, without_row = (parsed["a"], parsed["b"]) if with_is_a else (parsed["b"], parsed["a"])
        diff = _mean(with_row) - _mean(without_row)
        return {"order": "with_first" if with_is_a else "without_first", "reason": parsed["reason"],
                "score_a": parsed["a"], "score_b": parsed["b"], "with_scores": with_row, "without_scores": without_row,
                "with_mean": round(_mean(with_row), 4), "without_mean": round(_mean(without_row), 4), "diff": round(diff, 4)}

    def judge(self, question: str, answer_with: str, answer_without: str, background: str = "") -> dict:
        rounds = [self._scale_round(question, answer_with, answer_without, background, True)]
        if self.swap:
            rounds.append(self._scale_round(question, answer_without, answer_with, background, False))
        base = {"scale": self.scale, "dimensions": list(SCALE_KEYS), "tie_band": self.tie_band, "swapped": self.swap,
                "judge_family": self.judge_family, "exec_family": self.exec_family}
        if any(r is None for r in rounds):
            return {**base, "verdict": None, "delta": None, "consistent": None, "position_bias": None, "rounds": rounds}
        diffs = [r["diff"] for r in rounds]
        delta = sum(diffs) / len(diffs)
        verdicts = [verdict_from_delta(d, self.tie_band) for d in diffs]
        return {**base, "verdict": verdict_from_delta(delta, self.tie_band), "delta": round(delta, 4),
                "consistent": len(set(verdicts)) == 1,
                "position_bias": round((diffs[0] - diffs[1]) / 2, 4) if len(diffs) == 2 else None, "rounds": rounds}


def scale_outcome(judgements: list[dict], tie_band: float) -> dict:
    """一个任务多次运行的量表判定 → 结果。取各次有效差值的平均，按 tie_band 换算成旧的胜/负/平标签。

    stable：每次都有效且各次换算出的标签相同。没有有效判定 → inconclusive。"""
    deltas = [j["delta"] for j in judgements if isinstance(j, dict) and j.get("delta") is not None]
    if not deltas:
        return {"outcome": "inconclusive", "stable": False, "votes": {}, "delta": None, "deltas": []}
    delta = sum(deltas) / len(deltas)
    labels = [verdict_from_delta(d, tie_band) for d in deltas]
    votes = {k: labels.count(k) for k in ("with", "without", "tie")}
    outcome = {"with": "mem_helps", "without": "mem_hurts", "tie": "tie"}[verdict_from_delta(delta, tie_band)]
    stable = len(deltas) == len(judgements) and len(set(labels)) == 1
    return {"outcome": outcome, "stable": stable, "votes": votes, "delta": round(delta, 4), "deltas": deltas}
