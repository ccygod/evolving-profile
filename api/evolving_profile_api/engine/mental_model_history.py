"""Compact storage of ``based_on`` in ``mental_model_history``.

Every refresh snapshots the facts the previous version was based on. Consecutive versions share almost all
of them, so only the newest snapshot of a model is stored in full; once a newer one exists, the older one is
rewritten as a difference against it. Differences point from old to new, so trimming the oldest rows never
breaks a chain.

Row ``content`` (JSONB):

* full:       ``{"based_on_full": true, "previous_reflect_response": {"based_on": {type: [fact, ...]}, ...}}``
* difference: ``{"previous_reflect_response": {"based_on_delta": {"base": <row id>, "types": {type: [part, ...]}}, ...}}``
  where a part is ``[start, count]`` (that run of the base's list) or a fact stored whole.
* rows written before this format carry a full ``based_on`` without the marker and are never rewritten.
"""

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

FULL_MARKER = "based_on_full"
DELTA_KEY = "based_on_delta"


def _load(content: Any) -> dict[str, Any]:
    if isinstance(content, str):
        content = json.loads(content) if content else {}
    return content or {}


def _identity(fact: Any) -> str:
    return json.dumps(fact, sort_keys=True, ensure_ascii=False)


def _encode_list(older: list[Any], newer: list[Any]) -> list[Any]:
    position: dict[str, int] = {}
    for index, fact in enumerate(newer):
        position.setdefault(_identity(fact), index)
    parts: list[Any] = []
    for fact in older:
        # Extending the current run first keeps repeated facts in one run.
        run = parts[-1] if parts and isinstance(parts[-1], list) else None
        if run is not None and run[0] + run[1] < len(newer) and newer[run[0] + run[1]] == fact:
            run[1] += 1
            continue
        index = position.get(_identity(fact))
        parts.append(fact if index is None else [index, 1])
    return parts


def _decode_list(parts: list[Any], newer: list[Any]) -> list[Any]:
    facts: list[Any] = []
    for part in parts:
        if not isinstance(part, list):
            facts.append(part)
            continue
        start, count = part
        run = newer[start : start + count]
        if len(run) != count:
            raise ValueError("based_on difference points outside its base")
        facts.extend(run)
    return facts


def _decode(types: dict[str, list[Any]], newer: dict[str, Any]) -> dict[str, Any]:
    return {fact_type: _decode_list(parts, newer.get(fact_type) or []) for fact_type, parts in types.items()}


def full_content(previous_content: str | None, previous_reflect_response: dict[str, Any] | None) -> dict[str, Any]:
    """``content`` for a new snapshot; marked when a later refresh may turn it into a difference."""
    content: dict[str, Any] = {
        "previous_content": previous_content,
        "previous_reflect_response": previous_reflect_response,
    }
    if (previous_reflect_response or {}).get("based_on"):
        content[FULL_MARKER] = True
    return content


def as_difference(older_content: Any, newer_based_on: Any, newer_row_id: int) -> dict[str, Any] | None:
    """``older_content`` rewritten against the snapshot that followed it, or None to leave it as it is.

    None for rows of the old format, for shapes that are not lists of facts, when nothing would be saved,
    and whenever the difference does not read back to exactly the same facts.
    """
    content = _load(older_content)
    if content.get(FULL_MARKER) is not True:
        return None
    snapshot = content.get("previous_reflect_response") or {}
    older = snapshot.get("based_on")
    if not isinstance(older, dict) or not isinstance(newer_based_on, dict):
        return None
    if not all(isinstance(v, list) and all(isinstance(f, dict) for f in v) for v in older.values()):
        return None
    if not all(isinstance(newer_based_on.get(t) or [], list) for t in older):
        return None
    types = {t: _encode_list(facts, newer_based_on.get(t) or []) for t, facts in older.items()}
    if _decode(types, newer_based_on) != older or len(json.dumps(types)) >= len(json.dumps(older)):
        return None
    slim = {k: v for k, v in snapshot.items() if k != "based_on"}
    slim[DELTA_KEY] = {"base": newer_row_id, "types": types}
    result = {k: v for k, v in content.items() if k != FULL_MARKER}
    result["previous_reflect_response"] = slim
    return result


def restore_contents(rows: list[tuple[int, Any]]) -> list[dict[str, Any]]:
    """``rows``: (id, content) of one model, newest first. Returns each content with ``based_on`` in full.

    A difference whose base is missing or does not fit is returned without ``based_on`` (the console shows
    "not available" for it) and logged; the text of that version is unaffected.
    """
    restored: list[dict[str, Any]] = []
    based_on_by_id: dict[int, dict[str, Any]] = {}
    for row_id, raw in rows:
        content = _load(raw)
        snapshot = content.get("previous_reflect_response")
        if isinstance(snapshot, dict) and DELTA_KEY in snapshot:
            delta = snapshot[DELTA_KEY]
            snapshot = {k: v for k, v in snapshot.items() if k != DELTA_KEY}
            try:
                snapshot["based_on"] = _decode(delta["types"], based_on_by_id[delta["base"]])
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("mental_model_history row %s: based_on cannot be restored (%r)", row_id, exc)
            content = {**content, "previous_reflect_response": snapshot}
        if isinstance(snapshot, dict) and isinstance(snapshot.get("based_on"), dict):
            based_on_by_id[row_id] = snapshot["based_on"]
        restored.append(content)
    return restored
