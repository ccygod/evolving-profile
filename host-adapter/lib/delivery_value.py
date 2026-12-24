"""Automatic recall: hold back what is on the subject but tells the reader nothing.

The relevance judge rewards likeness, and nothing is more alike than the last time somebody asked for the same
thing. Of 221 delivered memories labelled by hand (2026-12-24) a third were useful, and among them its score hardly
told useful from useless (0.59, at best 0.67; 1 is perfect, 0.5 is chance; the start of the text, its closest sentences, a longer
piece or the extractor's paraphrase made no difference). Plain facts about the text do better (0.78 with the score, each prompt
predicted from the others; on 40 fresh prompts, 0.09 held back 6 of 99 useful rows,
five of them repeating a row that went out; the line is 0.06, which costs 3% of the useful rows on the first set and 4% on the second,
and takes away a fifth of the unrelated ones there): the user's own request says less than a statement; a memory that shares words with the
prompt AND says much besides is the most useful; one that repeats a memory already chosen is the least.

``hold`` turns those facts and the judge's score into a chance of being useful and holds back what is below
``LINE``. The best of a prompt always stays, and so do rows without a score, rules, standing instructions and
everything when the user asks for earlier words. Held rows are listed in the receipt and can be read by id.

``mark_elsewhere`` does not hold back but labels: "all files go to folder X", "this is no Git repository" said while
working in another folder reads like an order for this one. Half of the misleading rows were of that kind.

A copy from an imported archive needs ``ARCHIVE_SCORE``: old exports are full of generated stubs.

EVOLVING_PROFILE_DELIVERY_VALUE: on (default) / off.
"""
from __future__ import annotations

import math
import os
import re
from typing import Any

from .bare_command import _same_folder
from .memory_background import ELSEWHERE_FIELD, OUTCOME_FIELD
from .speech_act import asks_own_words
from .speech_act_rules import META_KEY, STANDING

ENV_KEY = "EVOLVING_PROFILE_DELIVERY_VALUE"
LINE = 0.06
ARCHIVE_SCORE = 0.7
REPEATS = 0.65
# constant, own speech, answer attached, observation, repeats another, shared with the prompt, new, judge's score
WEIGHTS = (-4.11, -0.88, -0.24, 0.25, -0.71, 1.64, 1.57, 0.34)

_RETOLD = re.compile(r"\bInvolving: |\bWhen: |^\s*-?\s*(?:【|用户|助手|Assistant statement)")
_BOUND = re.compile(r"只能|不得|必须|只允许|规定|不要|严禁|当前|目前|本次|本轮|这次|最终交付|\b(?:must|only|do not|currently)\b", re.I)
_LINK = re.compile(r"https?://\S+|(?:/[\w.\-]+){2,}")


def enabled(env: dict[str, str] | None = None) -> bool:
    value = str((os.environ if env is None else env).get(ENV_KEY) or "on").strip().lower()
    return value not in ("0", "off", "false", "no")


def pairs(text: str) -> set[str]:
    flat = re.sub(r"\W+", "", _LINK.sub("", text)).casefold()
    return {flat[i:i + 2] for i in range(len(flat) - 1)}


def features(prompt: str, rows: list[tuple[str, bool, bool]]) -> list[list[float]]:
    """``rows``: (text, is an observation, carries an answer) of one prompt, best first."""
    asked, out, before = pairs(prompt), [], []
    for text, observation, answered in rows:
        words = pairs(text)
        speech = not observation and not _RETOLD.search(text) and bool(re.search(r"[你我咱]", text))
        repeats = any(len(words & other) >= REPEATS * max(1, min(len(words), len(other))) for other in before)
        before.append(words)
        out.append([1.0, float(speech), float(answered), float(observation), float(repeats),
                    min(len(words & asked) / max(1, len(words)), 0.4) * 5, min(len(words - asked), 80) / 40])
    return out


def chance(weights, row: list[float]) -> float:
    return 1 / (1 + math.exp(-max(-30.0, min(30.0, sum(w * x for w, x in zip(weights, row))))))


def odds(score: float) -> float:
    return math.log(max(score, 0.02) / (1.02 - score))


def hold(prompt: Any, items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """``items`` in the same order without what tells nothing, and the ids held back."""
    prompt = str(prompt or "")
    if not enabled() or asks_own_words(prompt):
        return items, []
    scored = []
    for item in items:
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        score = (metadata.get("_ccy_admission") or {}).get("judge_score")
        if isinstance(score, (int, float)) and metadata.get(META_KEY) != STANDING:
            scored.append((float(score), item, metadata))
    scored.sort(key=lambda row: -row[0])
    rows = features(prompt, [(str(i.get("text") or ""), i.get("type") == "observation", bool(m.get(OUTCOME_FIELD))) for _, i, m in scored])
    values = [chance(WEIGHTS, row + [odds(score)]) for row, (score, _, _) in zip(rows, scored)]
    best = max(range(len(values)), key=values.__getitem__, default=None)
    held = {id(item) for n, (value, (score, item, metadata)) in enumerate(zip(values, scored))
            if (n != best and value < LINE) or (metadata.get("scope") == "archive" and score < ARCHIVE_SCORE)}
    return [i for i in items if id(i) not in held], [str(i.get("id") or "") for i in items if id(i) in held]


def mark_elsewhere(items: list[dict[str, Any]], cwd: str) -> list[dict[str, Any]]:
    """``items`` with a note on demands and states that belonged to work in another folder."""
    if not enabled() or str(cwd or "").rstrip("/").count("/") < 3:
        return items
    out = []
    for item in items:
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        project = str(metadata.get("project") or "")
        foreign = project.count("/") >= 3 and not _same_folder(project, cwd)
        if foreign and metadata.get(META_KEY) != STANDING and _BOUND.search(str(item.get("text") or "")):
            item = {**item, "metadata": {**metadata, ELSEWHERE_FIELD: True}}
        out.append(item)
    return out
