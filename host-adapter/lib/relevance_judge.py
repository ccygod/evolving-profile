"""Automatic recall: a model that reads question and memory together has the last word on relevance.

The word-overlap rules in ``relevance.py`` and the topic word list for observations decided what was
delivered. Measured on 64 real prompts (2026-12-05 to 12-22, 701 candidates labelled blind): the local
cross-encoder that already orders the head of every search tells useful from useless with 0.85 (1 is
perfect, 0.5 is chance). Against the rules of that day its choice raised the useful rows delivered from
35 to 68 and the prompts helped from 20 to 34 of 37.

``judge`` runs once per hook recall, after every rule and the governance ledger. It scores what was
admitted and what was refused only for being unrelated, then keeps
  * the best ``MAX_ITEMS`` at or above ``MIN_SCORE``, and
  * further rows the rules had admitted, if they reach ``MIN_SCORE`` too.
It may reopen a boundary that only guessed the topic (``scope_block`` false), and never touches scope,
source, conflict or echo refusals, policies, authorities, or rows admitted by a
dedicated rule (identity, evolution, direct evidence). Without scores (model busy, unloaded, too slow)
the rules' decision stands. So it does for a short prompt that names nothing.

The numbers belong to bge-reranker-v2-m3 reading at most ``DOC_CHARS`` of a memory. Measure again when
the model changes. EVOLVING_PROFILE_RELEVANCE_JUDGE: on (default) / off.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from collections import OrderedDict
from typing import Any, Callable

from .bare_command import names_something
from .memory_background import background

ENV_KEY = "EVOLVING_PROFILE_RELEVANCE_JUDGE"
ROUTE = "/internal/relevance"
MIN_SCORE = 0.1
OTHER_FILE_SCORE = 0.5  # for a memory refused because the prompt names a file it does not mention
# Refusals that only guess from words what kind of request this is: "wants a quote", "wants tender rules",
# "edits a document". They kept out the very remark asked for; noise among their rows ends about here.
GUESS_SCORE = 0.3
GUESS_BLOCKS = frozenset({"rejected_provenance_proposition_mismatch", "rejected_procurement_scope_mismatch",
                          "rejected_document_change_scope_mismatch"})
MAX_ITEMS = 8
MAX_ITEMS_BROAD = 14
BROAD_SHAPES = frozenset({"inventory", "timeline", "synthesis"})
MAX_CANDIDATES = 36  # about 40 ms each
MIN_PROMPT_CHARS = 25
QUERY_CHARS = 160  # 260 and 240 were slower and no better (0.82 against 0.85)
DOC_CHARS = 160
MAX_TEXTS = 64  # the route takes no more
TIMEOUT_SECONDS = 4.0
MIN_SECONDS = 0.5
DECISION = "qualified_judge"
BELOW = "rejected_by_judge"
# One recall merges its lanes more than once; a pair is scored the first time only.
_RECENT: OrderedDict[tuple[str, str], float] = OrderedDict()
_RECENT_MAX = 512
_JUDGED_TYPES = frozenset({"world", "experience", "observation"})
_REOPENABLE = frozenset({"rejected", "rejected_artifact_scope_mismatch", "rejected_path_scope_mismatch"}) | GUESS_BLOCKS
_RULE_DECISIONS = frozenset({"qualified", "qualified_semantic"})

_PASTE = re.compile(r"<pasted_content.*?</pasted_content[^>]*>", re.S)
_NOT_WORDS = re.compile(r"https?://\S+|<[^>]+>|@?['\"]?/(?:Users|Volumes)/[^'\"\n]*?['\"]?(?=\s|$|[，。])")


def enabled(env: dict[str, str] | None = None) -> bool:
    value = str((os.environ if env is None else env).get(ENV_KEY) or "on").strip().lower()
    return value not in ("0", "off", "false", "no")


def question(prompt: Any) -> str:
    """The user's own words, without pastes, links and paths; the whole prompt when nothing else is left."""
    text = str(prompt or "")
    own = " ".join(_NOT_WORDS.sub(" ", _PASTE.sub(" ", text)).split())
    if len(own) < 12:
        own = " ".join(re.sub(r"https?://\S+|<[^>]+>", " ", text).split())
    return own[:QUERY_CHARS]


def asked(raw: Any, resolved: Any) -> str:
    """The prompt as retrieval understood it. "Do that" was searched with what it refers to, but judged bare,
    so what the search found was thrown out again."""
    raw, resolved = str(raw or ""), str(resolved or "")
    return resolved if "（接上文：" in resolved and "（接上文：" not in raw else raw or resolved


def worth_judging(prompt: Any) -> bool:
    """A short prompt counts when it names something; "go on, all of it" only finds other times that was said."""
    return len(re.sub(r"\s", "", str(prompt or ""))) >= MIN_PROMPT_CHARS or names_something(prompt)


def bar(decision: dict[str, Any]) -> float | None:
    """The score that overrules this refusal, or None when no score may."""
    if decision.get("file_name_block"):
        return OTHER_FILE_SCORE
    if decision.get("scope_block", True):
        return None
    return GUESS_SCORE if decision.get("decision") in GUESS_BLOCKS else MIN_SCORE


def _flat(text: Any) -> str:
    return re.sub(r"\W+", "", str(text or "").replace("Source repetition (not new user testimony):", "")).casefold()


def _admission(item: dict[str, Any]) -> dict[str, Any]:
    value = (item.get("metadata") or {}).get("_ccy_admission")
    return value if isinstance(value, dict) else {}


def _text(item: dict[str, Any]) -> str:
    said = str(item.get("text") or item.get("content") or "")[:DOC_CHARS]
    about = background(item)
    return f"{said}\n{about}" if about else said


def is_judged(item: dict[str, Any]) -> bool:
    return _admission(item).get("judge_score") is not None


def ask_api(base_url: str, query: str, texts: list[str], timeout: float = TIMEOUT_SECONDS) -> list[float] | None:
    """Scores from the API, or None when it has none or ``timeout`` (what the caller has left) is too short."""
    timeout = min(timeout, TIMEOUT_SECONDS)
    if timeout < MIN_SECONDS:
        return None
    body = json.dumps({"query": query, "texts": texts, "timeout": timeout}, ensure_ascii=False).encode()
    request = urllib.request.Request(base_url.rstrip("/") + ROUTE, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout + 0.3) as response:
        scores = json.loads(response.read()).get("scores")
    return [float(s) for s in scores] if isinstance(scores, list) and len(scores) == len(texts) else None


def _with(item: dict[str, Any], **changes: Any) -> dict[str, Any]:
    metadata = dict(item.get("metadata") or {})
    metadata["_ccy_admission"] = {**_admission(item), **changes}
    return {**item, "metadata": metadata}


def judge(
    prompt: Any,
    admitted: list[dict[str, Any]],
    rejected: list[dict[str, Any]],
    *,
    shape: str,
    score: Callable[[str, list[str]], list[float] | None],
    needs: Callable[[dict[str, Any]], float | None],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """``(admitted, rejected, receipt)``; both lists come back unchanged when nothing was scored."""
    if not worth_judging(prompt):
        return admitted, rejected, {"status": "short_prompt"}
    def judged(item: dict[str, Any], decisions: frozenset[str]) -> bool:
        return str(item.get("type") or "") in _JUDGED_TYPES and _admission(item).get("decision") in decisions

    ours = [i for i in admitted if judged(i, _RULE_DECISIONS)][:MAX_TEXTS]
    asked = _flat(prompt)
    seen = {" ".join(_text(i).split()) for i in admitted}
    spare, line = [], {}
    for item in rejected:
        flat = " ".join(_text(item).split())
        if not judged(item, _REOPENABLE) or not flat or flat in seen:
            continue
        needed = needs(item)
        if needed is not None:
            line[id(item)] = needed
            seen.add(flat)
            spare.append(item)
    spare.sort(key=lambda i: -float((i.get("scores") or {}).get("final") or 0.0))
    spare = spare[: max(0, MAX_CANDIDATES - len(ours))]
    pool = ours + spare
    if not pool:
        return admitted, rejected, {"status": "no_candidates"}
    query, texts = question(prompt), [_text(i) for i in pool]
    cache = {t: _RECENT[(query, t)] for t in texts if (query, t) in _RECENT}
    missing = [t for t in dict.fromkeys(texts) if t not in cache]
    if missing:
        scores = score(query, missing)
        if scores is None:
            return admitted, rejected, {"status": "no_scores", "candidates": len(pool)}
        cache.update(zip(missing, scores))
        _RECENT.update({(query, t): cache[t] for t in missing})
        while len(_RECENT) > _RECENT_MAX:
            _RECENT.popitem(last=False)

    order = sorted(range(len(pool)), key=lambda i: -cache[texts[i]])
    limit = MAX_ITEMS_BROAD if shape in BROAD_SHAPES else MAX_ITEMS
    kept, dropped, promoted = [], [], set()
    for place, index in enumerate(order):
        item, value, by_rule = pool[index], round(cache[texts[index]], 4), index < len(ours)
        if len(_flat(item.get("text"))) >= 12 and _flat(item.get("text")) in asked:
            value = 0.0  # an earlier copy of these very words tells nothing new
        if value >= line.get(id(item), MIN_SCORE) and (place < limit or by_rule):
            if by_rule:
                kept.append(_with(item, judge_score=value))
            else:
                promoted.add(id(item))
                kept.append(_with(
                    item, decision=DECISION, judge_score=value, relevance_strength="direct", gate_reason=_admission(item).get("reason"),
                    reason=f"重排模型判断与本轮提问相关（{value:.2f}）；仍是待核实的来源陈述。"))
        elif by_rule:
            dropped.append(_with(item, decision=BELOW, judge_score=value,
                                 reason=f"字词规则放行，但重排模型判断与本轮提问无关（{value:.2f}），未送达；可按编号回读。"))
    ours_ids = {id(i) for i in ours}
    others = [i for i in admitted if id(i) not in ours_ids]
    receipt = {"status": "judged", "candidates": len(pool), "kept": len(kept), "promoted": len(promoted), "dropped": len(dropped)}
    return others + kept, [i for i in rejected if id(i) not in promoted] + dropped, receipt


def related_files(
    prompt: Any, rows: list[Any], describe: Callable[[Any], str], score: Callable[[str, list[str]], list[float] | None],
) -> list[Any]:
    """The files produced earlier that belong to this prompt; they were found by words in their path alone.

    All of them when the prompt is short or nothing could be scored.
    """
    if not rows or not worth_judging(prompt):
        return rows
    scores = score(question(prompt), [describe(row)[:DOC_CHARS] for row in rows])
    return rows if scores is None else [row for row, value in zip(rows, scores) if value >= MIN_SCORE]
