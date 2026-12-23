"""One full pass instead of a narrow pass followed by the same searches again.

A question that needs broad coverage used to run twice when the first pass left a required side
uncovered. The second pass sent the same query texts with only a larger result limit (2,000 to 4,000
tokens), and its result was used only when nothing at all was missing. Measured 2026-12-21/22 on 30
real pairs: 438 s of waiting, not one second result used, some of them longer than the first.
Asking for the larger limit costs the search nothing measurable, so such a question now starts with it.

``EP_RECALL_ONE_PASS=0`` restores the two passes.
"""
from __future__ import annotations

import os
from typing import Any

from lib import semantic_rescue

RESCUE_ITEMS = 10  # replayed on 27 real slow prompts: 6 lost 19 delivered rows, 10 lost 8, 16 crowded out others

def enabled() -> bool:
    return os.environ.get("EP_RECALL_ONE_PASS", "1").strip() != "0"


def starts_full(plan: dict[str, Any], config: dict[str, Any], *, foreground: bool, transport_limited: bool) -> bool:
    """True when a second, deeper pass could have followed this plan."""
    return bool(
        enabled() and foreground and not transport_limited
        and config.get("foregroundCompletionEnabled", True)
        and plan.get("coverage_required") and not plan.get("explicit_deep_recall")
        and plan.get("memory_action") not in {"noop_long_term", "source_first", "guidance_only"}
    )


def rescue_items(plan: dict[str, Any]) -> int:
    """How many rows the similarity rescue may bring back.

    A full pass reads twice as many rows. With the ordinary six places the extra rows pushed out useful ones
    that the narrow pass had delivered.
    """
    return RESCUE_ITEMS if plan.get("one_pass") else semantic_rescue.MAX_ITEMS
