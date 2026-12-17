"""Source authority levels for memory units (EP 7.0 M2, workflow E2).

Who said a memory decides what it may overturn. A user's own statement is first-hand; an
assistant's self-report ("tests pass", "I fixed it") is a claim nobody confirmed; a repeated
external text is a quotation, not new testimony; an observation is the model's synthesis of
other memories. The stored signals already exist but are scattered:

* ``metadata.source_role`` / ``statement_kind`` / ``independent_user_evidence`` (retain since
  source attribution), ``metadata.trust_level == "assistant_unconfirmed"``;
* legacy text prefixes ``Assistant statement (not user-confirmed)``, ``【助手·未确认`` and
  ``Source repetition (not new user testimony)`` written by the migration that predates the
  metadata fields;
* ``metadata.supporting_source_authority`` on observations (their source witnesses).

This module folds them into one structured level, ``metadata.ep_source_authority``. It is a
pure function of the stored row — no model call — so the backfill can map the existing rows
deterministically and the read path can compute it for rows that were never backfilled.

The level is an annotation for the reader, never a recall filter (PRD principle 10: give the
model information, do not decide for it). The one place it constrains anything is the
supersession rule: a lower-authority statement can never supersede a higher-authority one.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping

USER_STATED = "user_stated"
USER_CONFIRMED = "user_confirmed"
UNKNOWN_LEGACY = "unknown_legacy"
ASSISTANT_UNCONFIRMED = "assistant_unconfirmed"
EXTERNAL_TEXT = "external_text"
SYSTEM_INFERRED = "system_inferred"

#: Ordering used by the supersession rule. ``unknown_legacy`` (rows retained before any
#: attribution existed — most of an old bank) sits between the user levels and the
#: unconfirmed ones: it is not confirmed testimony, but it is not known to be a quotation
#: or an assistant claim either, so legacy rows may supersede each other.
AUTHORITY_RANK: dict[str, int] = {
    USER_STATED: 5,
    USER_CONFIRMED: 4,
    UNKNOWN_LEGACY: 3,
    ASSISTANT_UNCONFIRMED: 2,
    EXTERNAL_TEXT: 2,
    SYSTEM_INFERRED: 1,
}
AUTHORITY_LEVELS = tuple(AUTHORITY_RANK)

ASSISTANT_PREFIXES = ("Assistant statement (not user-confirmed)", "【助手·未确认")
REPETITION_PREFIXES = ("Source repetition",)

#: Acceptance E2 (2026-12-17): rows without role metadata were all ``unknown_legacy`` (rank 3,
#: above an assistant's claim), including fresh rows that say who spoke. The signals below are
#: read case-insensitively, after normalising ASCII brackets to the full-width ones.
#: Narrated assistant self-reports ("助手报告已发布…", "The assistant committed…").
#: Product names ("Claude", "Codex") and "agent"/"智能体" are left out: they start world facts too.
_ASSISTANT_SUBJECT_RE = re.compile(r"^(?:助手|ai\s*助手|assistant\b|the assistant\b)", re.IGNORECASE)
#: Third-party / quoted / web content markers.
_EXTERNAL_MARKERS = ("【第三方", "【转述", "【引用", "【网页", "【外部", "third-party:", "quoted:")
#: Ledger bridges relay a host's own session ledger as plain text: an agent's narration of what
#: happened, never the user's first-hand words.
_RELAY_SOURCE_SUFFIXES = ("-ledger-bridge",)


ENV_TEXT_SIGNALS = "EVOLVING_PROFILE_API_SOURCE_AUTHORITY_TEXT_SIGNALS"


def text_signals_enabled() -> bool:
    """The E2 signals above (default on; ``0`` restores the prefix-only rule)."""
    import os

    return os.environ.get(ENV_TEXT_SIGNALS, "1").strip().lower() not in ("0", "false", "no", "off")


def _norm_head(body: str) -> str:
    head = body[:80].replace("[", "【").replace("]", "】")
    return head.lower()


def _relay_source(meta: Mapping[str, Any]) -> bool:
    src = str(meta.get("source") or "").strip().lower()
    return any(src.endswith(sfx) for sfx in _RELAY_SOURCE_SUFFIXES)

META_SOURCE_AUTHORITY = "ep_source_authority"
META_SOURCE_AUTHORITY_BASIS = "ep_source_authority_basis"


def _as_dict(metadata: Any) -> dict[str, Any]:
    if isinstance(metadata, Mapping):
        return dict(metadata)
    if isinstance(metadata, str) and metadata:
        try:
            value = json.loads(metadata)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def _truthy(value: Any) -> bool:
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


def _classify_witness(witness: Mapping[str, Any]) -> str:
    """Level of one source witness recorded on an observation (role fields only, no text)."""
    role = witness.get("source_role")
    kind = witness.get("statement_kind")
    if kind == "source_repetition":
        return EXTERNAL_TEXT
    if role == "assistant":
        return ASSISTANT_UNCONFIRMED
    if role == "user":
        if kind in ("user_confirmation", "user_confirmed"):
            return USER_CONFIRMED
        return USER_STATED if _truthy(witness.get("independent_user_evidence")) else USER_CONFIRMED
    if role == "inferred_projection":
        return SYSTEM_INFERRED
    return UNKNOWN_LEGACY


def weakest(levels: list[str]) -> str | None:
    """The lowest-authority level of ``levels`` (taint inheritance), or None when empty."""
    known = [lv for lv in levels if lv in AUTHORITY_RANK]
    if not known:
        return None
    return min(known, key=lambda lv: AUTHORITY_RANK[lv])


def classify_source_authority(text: str | None, metadata: Any, fact_type: str | None = None) -> tuple[str, str]:
    """Return ``(level, basis)`` for a memory row.

    ``basis`` names the signal that decided it, so a reader (and the backfill report) can see
    why. A stored ``ep_source_authority`` wins: it is either the backfill's own mapping or a
    later explicit correction.
    """
    meta = _as_dict(metadata)
    stored = meta.get(META_SOURCE_AUTHORITY)
    if stored in AUTHORITY_RANK:
        return str(stored), str(meta.get(META_SOURCE_AUTHORITY_BASIS) or "stored")

    body = str(text or "").lstrip()
    role = meta.get("source_role")
    kind = meta.get("statement_kind")

    if fact_type == "observation" or role == "inferred_projection" or kind == "derived_observation":
        # Derived memory: authority is the weakest of its sources (taint inheritance). The
        # witnesses carry the sources' role fields; with no witness it is a bare inference.
        support = _as_dict(meta.get("supporting_source_authority"))
        witnesses = support.get("sources") if isinstance(support.get("sources"), list) else []
        levels = [_classify_witness(w) for w in witnesses if isinstance(w, Mapping)]
        inherited = weakest(levels)
        if inherited is None:
            return SYSTEM_INFERRED, "derived:no_source_witness"
        if inherited == UNKNOWN_LEGACY and text_signals_enabled():
            # A synthesis over sources nobody attributed is the system's inference, not legacy
            # testimony (E2: derived rows used to outrank assistant claims this way).
            return SYSTEM_INFERRED, "derived:unattributed_source"
        # A synthesis is never more authoritative than its weakest source.
        return inherited, "derived:weakest_source"

    if kind == "source_repetition" or body.startswith(REPETITION_PREFIXES):
        return EXTERNAL_TEXT, "statement_kind:source_repetition" if kind == "source_repetition" else "prefix:source_repetition"
    if role == "user":
        if kind in ("user_confirmation", "user_confirmed") or _truthy(meta.get("user_confirmed")):
            return USER_CONFIRMED, "metadata:user_confirmed"
        if _truthy(meta.get("independent_user_evidence")):
            return USER_STATED, "metadata:user_statement"
        return USER_CONFIRMED, "metadata:source_role_user"
    if role == "assistant" or kind in ("assistant_statement", "assistant_proposal"):
        return ASSISTANT_UNCONFIRMED, f"metadata:{kind or 'source_role_assistant'}"
    if meta.get("trust_level") == "assistant_unconfirmed":
        return ASSISTANT_UNCONFIRMED, "metadata:trust_level"
    if not text_signals_enabled():
        if body.startswith(ASSISTANT_PREFIXES):
            return ASSISTANT_UNCONFIRMED, "prefix:assistant_statement"
        return UNKNOWN_LEGACY, "no_signal"
    head = _norm_head(body)
    if head.startswith(tuple(p.lower() for p in ASSISTANT_PREFIXES)) or head.startswith("【助手"):
        return ASSISTANT_UNCONFIRMED, "prefix:assistant_statement"
    if head.startswith(tuple(p.lower() for p in REPETITION_PREFIXES)):
        return EXTERNAL_TEXT, "prefix:source_repetition"
    if head.startswith(_EXTERNAL_MARKERS):
        return EXTERNAL_TEXT, "prefix:third_party"
    if _ASSISTANT_SUBJECT_RE.match(body):
        return ASSISTANT_UNCONFIRMED, "text:assistant_subject"
    if _relay_source(meta):
        return ASSISTANT_UNCONFIRMED, "source:relay_unattributed"
    return UNKNOWN_LEGACY, "no_signal"


def may_supersede(new_level: str, old_level: str) -> bool:
    """A statement may only supersede one of equal or lower authority."""
    return AUTHORITY_RANK.get(new_level, 0) >= AUTHORITY_RANK.get(old_level, 0)
