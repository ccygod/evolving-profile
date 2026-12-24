"""Did a change to the automatic recall deliver more memories that do not help? Used by hook-replay.py.

Losing a memory shows by itself; an extra one has to be judged. The reranker cannot be asked, because it chose
the memories: whatever it lets through it calls related (0.59 on telling useful rows from the rest among
delivered ones; 0.5 is chance). So the yardstick is people's labels, <state root>/eval/hook-replay/labels.jsonl:
one line per prompt, {"prompt", "items": [{"id", "text", "label"}]}, label D useful, E related, N unrelated,
M misleading, ``text`` the block as delivered.

  * A delivered memory that has a label for that prompt counts as labelled.
  * Any other gets the probability of being useful from a small logistic model fitted to those labels on
    features of the text alone: whose words, whether an answer is attached, how much of it the prompt says
    already and how much is new, whether it repeats another one.

``assess`` compares, prompt by prompt, how many delivered memories do not help. It calls the change worse only
when that number rises by ``MIN_RISE`` a prompt, the share of useful ones falls by ``MIN_FALL``, and both hold in
95 of 100 resamples of the prompts; anything less is reported as chance.

Limits: the model is right about single rows only somewhat more often than not (about 0.7), so it speaks about
sums over some dozens of prompts, never about one row; it does not see a kind of noise nobody has labelled; the
labels are one reader's judgement of one period. Add labels after a real complaint (``hook-replay.py labels FILE``).
"""
from __future__ import annotations

import math
import random
import re

MIN_LABELS = 150
MIN_PROMPTS = 15
MIN_RISE = 0.5
MIN_FALL = 0.03
RESAMPLES = 1000

_HEAD = re.compile(r"^- \[([^\]]*)\]\n?")
_ANSWER = "当时的答复（"
_BACKGROUND = re.compile(r"^\s*背景（AI 概括，非原话）：.*$", re.M)
_RETOLD = re.compile(r"\bInvolving: |\bWhen: |^\s*-?\s*(?:【|用户|助手|Assistant statement)")
_LINK = re.compile(r"https?://\S+|(?:/[\w.\-]+){2,}")


def pairs(text: str) -> set[str]:
    flat = re.sub(r"\W+", "", _LINK.sub("", text)).casefold()
    return {flat[i:i + 2] for i in range(len(flat) - 1)}


def features(prompt: str, blocks: list[str]) -> list[list[float]]:
    """One row per block of the same answer."""
    asked, rows, bodies = pairs(prompt), [], []
    for block in blocks:
        head = (_HEAD.match(block) or [""])[0]
        body = _BACKGROUND.sub("", block[len(head):]).split(_ANSWER)[0]
        words = pairs(body)
        observation = "观察" in head
        speech = not observation and not _RETOLD.search(body) and bool(re.search(r"[你我咱]", body))
        repeats = any(len(words & other) >= 0.65 * max(1, min(len(words), len(other))) for other in bodies)
        bodies.append(words)
        rows.append([1.0, float(speech), float(_ANSWER in block), float(observation), float(repeats),
                     min(len(words & asked) / max(1, len(words)), 0.4) * 5, min(len(words - asked), 80) / 40])
    return rows


def _chance(weights: list[float], row: list[float]) -> float:
    return 1 / (1 + math.exp(-max(-30.0, min(30.0, sum(w * x for w, x in zip(weights, row))))))


def fit(rows: list[list[float]], useful: list[bool], steps: int = 1500, rate: float = 0.5, ridge: float = 0.004) -> list[float]:
    weights = [0.0] * len(rows[0])
    for _ in range(steps):
        slope = [0.0] * len(weights)
        for row, truth in zip(rows, useful):
            miss = _chance(weights, row) - truth
            for i, x in enumerate(row):
                slope[i] += miss * x
        weights = [w - rate * (s / len(rows) + (ridge * w if i else 0)) for i, (w, s) in enumerate(zip(weights, slope))]
    return weights


class Yardstick:
    def __init__(self, labels: list[dict]):
        self.known = {(row["prompt"], item["id"]): item["label"] for row in labels for item in row["items"]}
        rows, useful = [], []
        for row in labels:
            rows += features(row["prompt"], [item["text"] for item in row["items"]])
            useful += [item["label"] == "D" for item in row["items"]]
        self.weights = fit(rows, useful) if len(rows) >= MIN_LABELS else None

    def useful(self, prompt: str, blocks: dict[str, str]) -> list[float]:
        guessed = [_chance(self.weights, row) for row in features(prompt, list(blocks.values()))]
        return [float(self.known[(prompt, k)] == "D") if (prompt, k) in self.known else p for k, p in zip(blocks, guessed)]


def assess(rows: list[tuple[str, dict[str, str], dict[str, str]]], labels: list[dict]) -> dict:
    """``rows``: (prompt, blocks delivered by the old code, by the new code), blocks as {id: text}."""
    yard = Yardstick(labels)
    if yard.weights is None or len(rows) < MIN_PROMPTS:
        return {"status": "skipped", "reason": f"{len(yard.known)} labels, {len(rows)} prompts", "worse": False}
    per_prompt = []
    for prompt, old, new in rows:
        a, b = yard.useful(prompt, old), yard.useful(prompt, new)
        per_prompt.append((len(a), sum(a), len(b), sum(b)))

    def change(sample) -> tuple[float, float]:
        n_old, u_old, n_new, u_new = (sum(row[i] for row in sample) for i in range(4))
        return ((n_new - u_new) - (n_old - u_old)) / len(sample), u_new / max(1, n_new) - u_old / max(1, n_old)

    rise, share = change(per_prompt)
    dice = random.Random(7)
    resampled = [change(dice.choices(per_prompt, k=len(per_prompt))) for _ in range(RESAMPLES)]
    steady = sum(r > 0 and s < 0 for r, s in resampled) / RESAMPLES
    n_old, u_old, n_new, u_new = (sum(row[i] for row in per_prompt) for i in range(4))
    known = sum((p, k) in yard.known for p, _, new in rows for k in new)
    flagged = [(p, new[k]) for p, old, new in rows for k in new if k not in old and yard.known.get((p, k)) in ("N", "M")]
    return {"status": "assessed", "delivered": [n_old, n_new], "useful": [round(u_old, 1), round(u_new, 1)], "labelled": known,
            "rise": round(rise, 2), "share": round(share, 3), "steady": round(steady, 2), "known_useless": flagged,
            "worse": rise >= MIN_RISE and share <= -MIN_FALL and steady >= 0.95}
