"""Put back Hook candidates that only the word-overlap gate refused.

The gate asks for a shared word anchor. A short prompt ("再增加50套，都是财经类需要的") and the
memory it needs often share none, so the gate returned nothing although retrieval had found it.
The embedding similarity that comes with every vector hit separates the two: of 1382 refused
candidates on 143 real prompts (2026-12-22, usefulness judged by a model), 2% were useful below
0.84 and 74% above 0.91. Replayed through the controller, the lines below bring back rows that
are 61% useful, the same as the gate's own picks.

Short prompts are left out. Their similarity runs high against everything: "你好呀" scores 0.91
with general notes about memory, and under 12 characters only 13% of the rows were useful.
Observations need a higher line because a few broad ones resemble any prompt.

The numbers below belong to multilingual-e5-small. Re-measure them when the embedding model changes.
Refusals about scope, provenance, files or operations are left alone: ``hard_block`` marks those.
``EP_HOOK_SEMANTIC_RESCUE=0`` turns this off.
"""

from __future__ import annotations

import os
import re
from typing import Any, Callable, Iterable

DECISION = "qualified_semantic"
MIN_PROMPT_CHARS = 20
MIN_SIMILARITY = {"world": 0.89, "experience": 0.89, "observation": 0.91}
MAX_ITEMS = 6
_REPEAT_PREFIX = "Source repetition (not new user testimony):"


def enabled() -> bool:
    return os.environ.get("EP_HOOK_SEMANTIC_RESCUE", "1").strip() != "0"


def similarity(item: dict[str, Any]) -> float | None:
    value = (item.get("scores") or {}).get("semantic")
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def is_rescued(item: dict[str, Any]) -> bool:
    admission = (item.get("metadata") or {}).get("_ccy_admission") or {}
    return admission.get("decision") == DECISION


def _flat(text: Any) -> str:
    return re.sub(r"\W+", "", str(text or "").replace(_REPEAT_PREFIX, "")).casefold()


def rescue(
    query: str,
    admitted: list[dict[str, Any]],
    rejected: Iterable[dict[str, Any]],
    *,
    decide: Callable[[str, dict[str, Any]], dict[str, Any]],
    policy: str,
    max_items: int = MAX_ITEMS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(rescued, still_rejected)``; ``admitted`` is only read."""
    rejected = list(rejected)
    if len(_flat(query)) < MIN_PROMPT_CHARS:
        return [], rejected
    seen = {_flat(item.get("text") or item.get("content")) for item in admitted}
    seen.add(_flat(query))  # an earlier copy of this same prompt tells the agent nothing
    order = sorted(
        (i for i, item in enumerate(rejected)
         if (similarity(item) or 0.0) >= MIN_SIMILARITY.get(str(item.get("type")), 2.0)),
        key=lambda i: -(similarity(rejected[i]) or 0.0),
    )
    chosen: dict[int, dict[str, Any]] = {}
    for i in order:
        if len(chosen) >= max_items:
            break
        item, score = rejected[i], similarity(rejected[i]) or 0.0
        metadata = dict(item.get("metadata") or {})
        previous = dict(metadata.get("_ccy_admission") or {})
        text = _flat(item.get("text") or item.get("content"))
        if previous.get("decision") != "rejected" or not text or text in seen:
            continue
        # The side-lane receipt does not say whether a hard boundary failed, so ask the gate itself.
        if decide(query, item).get("hard_block", True):
            continue
        seen.add(text)
        metadata["_ccy_admission"] = {
            **previous,
            "decision": DECISION,
            "policy": policy,
            "reason": f"没有共同字词，但语义相似度 {score:.2f} 达到放行线；作为背景参考，不是已核实事实。",
            "gate_reason": previous.get("reason"),
            "relevance_strength": "weak",
            "semantic_similarity": round(score, 4),
        }
        chosen[i] = {**item, "metadata": metadata}
    rescued = [chosen[i] for i in order if i in chosen]
    return rescued, [item for i, item in enumerate(rejected) if i not in chosen]
