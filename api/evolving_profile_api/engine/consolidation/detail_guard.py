"""Catch consolidation updates that would silently throw away what an observation already said.

An UPDATE replaces an observation's whole text. Usually that is right (the state changed), but the model
also rewrites an observation into a different matter that merely shares a topic, and everything the old
text said is gone from recall. In the 14 days before 2026-12-21, 182 of 1026 updates dropped three or
more concrete details at once; in 120 of those less than 30% of the old wording survived.

``suspicious`` is a cheap text comparison that costs nothing for normal updates. Only what it flags goes
to one small focused call, which sees the old text, the new facts and the proposed text, and answers:

* ``accept`` — the dropped details are obsolete or unimportant: apply the update as proposed;
* ``merge``  — same matter, but details that still hold went missing: use the returned text instead;
* ``split``  — a different matter: leave the old observation alone, store the new one next to it.

Switch: ``EVOLVING_PROFILE_API_CONSOLIDATION_DETAIL_GUARD`` (default on).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any, Literal

from pydantic import BaseModel, field_validator

from ..llm_interface import ProviderRateLimitResetError

logger = logging.getLogger(__name__)

ENV_SWITCH = "EVOLVING_PROFILE_API_CONSOLIDATION_DETAIL_GUARD"
SCOPE = "consolidation_detail_guard"
MIN_OLD_CHARS = 40
MIN_LOST_DETAILS = 3
LOST_DETAILS_OVERLAP = 0.6
REWRITTEN_OVERLAP = 0.3

_DETAIL = re.compile(r"[A-Za-z][A-Za-z0-9_./\-]*[A-Za-z0-9]|\d+(?:[.,:/\-]\d+)*%?|[「“\"《][^」”\"》]{2,30}[」”\"》]")
_LABEL = re.compile(r"【[^】]{1,12}】")


def enabled() -> bool:
    return os.getenv(ENV_SWITCH, "true").strip().lower() not in ("0", "false", "no", "off")


def details(text: str) -> set[str]:
    """Names, numbers, dates, paths and quoted titles: what a reader cannot reconstruct once it is gone."""
    return {m.strip("「」“”\"《》").lower() for m in _DETAIL.findall(_LABEL.sub("", text or ""))}


def overlap(old: str, new: str) -> float:
    """Share of the old text's character pairs still present in the new one (works without word breaks)."""

    def pairs(text: str) -> set[str]:
        flat = re.sub(r"\s+", "", _LABEL.sub("", text or "")).lower()
        return {flat[i : i + 2] for i in range(len(flat) - 1)}

    before = pairs(old)
    return len(before & pairs(new)) / len(before) if before else 1.0


def lost_details(old: str, new: str) -> list[str]:
    after = (new or "").lower()
    return sorted(d for d in details(old) if d not in after)


def suspicious(old: str, new: str) -> bool:
    if len(old or "") < MIN_OLD_CHARS or not (new or "").strip():
        return False
    kept = overlap(old, new)
    return kept < REWRITTEN_OVERLAP or (
        kept < LOST_DETAILS_OVERLAP and len(lost_details(old, new)) >= MIN_LOST_DETAILS
    )


class DetailReview(BaseModel):
    action: Literal["accept", "merge", "split"] = "accept"
    text: str = ""
    reason: str = ""

    @field_validator("action", mode="before")
    @classmethod
    def _normalize_action(cls, value: object) -> str:
        action = value.strip().lower() if isinstance(value, str) else ""
        return action if action in ("accept", "merge", "split") else "accept"


_PROMPT = """You check one edit to a long-term memory before it is saved. The PROPOSED text would replace \
the OLD text completely, and whatever it leaves out can no longer be found.

[OLD] {old}

[NEW FACTS behind the edit]
{facts}

[PROPOSED] {new}

[In OLD but not in PROPOSED] {lost}

The individual facts stay stored elsewhere, so nothing has to be kept for completeness. The question is only \
whether someone looking for what OLD was about would now be misled or find nothing. Choose one action:
- "accept" (the usual answer): PROPOSED is about the same matter and OLD's missing parts are outdated, replaced \
by newer values, an interim progress report, or incidental. A current state (what is configured, running, blocked, \
planned or unfinished) is outdated as soon as the new facts show a later state. "text" is empty.
- "split": OLD and the new facts are about different matters, occasions, tasks or aspects that merely share a topic, \
and OLD still says something worth finding. "text" is a new observation holding only the new facts; OLD stays as \
it is.
- "merge": the same matter, and OLD holds a requirement, decision, preference, cause or final result that is still \
valid and that PROPOSED lost. "text" is PROPOSED with just those lost points worked in, never longer than about \
one and a half times the longer of the two; leave out everything outdated.

Write "text" in the language of PROPOSED and keep labels such as 【用户】 that still apply. Use only what is \
stated above.

Respond with ONLY one valid JSON object: {{"action": "...", "text": "...", "reason": "..."}}"""


def build_prompt(old: str, new: str, facts: list[str]) -> str:
    return _PROMPT.format(
        old=old,
        new=new,
        facts="\n".join(f"- {f}" for f in facts),
        lost=", ".join(lost_details(old, new)[:30]) or "(wording only)",
    )


def _parse(raw: Any) -> DetailReview:
    try:
        if isinstance(raw, DetailReview):
            return raw
        if isinstance(raw, str):
            return DetailReview.model_validate(json.loads(raw))
        return DetailReview.model_validate(raw)
    except ValueError as exc:
        logger.warning("Invalid detail guard response; update kept as proposed: %s", exc)
        return DetailReview()


async def review(llm: Any, old: str, new: str, facts: list[str], *, temperature: Any, strict: bool) -> DetailReview:
    """One verdict. Any failure keeps the proposed update, except a provider pause, which the job must see."""
    try:
        verdict = _parse(
            await llm.call(
                messages=[{"role": "user", "content": build_prompt(old, new, facts)}],
                response_format=DetailReview,
                temperature=temperature,
                scope=SCOPE,
                strict_schema=strict,
            )
        )
    except (ProviderRateLimitResetError, asyncio.CancelledError):
        raise
    except Exception as exc:  # noqa: BLE001 - advisory step
        logger.warning("Detail guard call failed; update kept as proposed: %s", exc)
        return DetailReview()
    if verdict.action != "accept" and not verdict.text.strip():
        return DetailReview(reason="empty text")
    return verdict
