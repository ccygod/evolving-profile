"""Write a receipt's repeated parts once, and give the whole receipt back when it is read.

One line of ``memory-effectiveness.jsonl`` held the same candidate, with all its admission checks, in up
to five places (candidates, rejected, deferred, delivered, controller stage): half of every line was a
copy of something else on that line. ``pack`` keeps the first copy and leaves a pointer in the place of
the others; ``unpack`` restores exactly what was written. Lines without pointers read as they are.

What readers take from the raw line (ids, counts, ``injected_items``) is always kept in full.
"""
from __future__ import annotations

import json
from typing import Any

REF = "$same_as"
MARK = "receipt_packed"
MIN_CHARS = 200  # a pointer costs about 60
_FIRST = ("injected_items", "candidate_items")


def _has_ref(value: Any) -> bool:
    if isinstance(value, dict):
        return REF in value or any(_has_ref(v) for v in value.values())
    return isinstance(value, list) and any(_has_ref(v) for v in value)


def pack(event: dict[str, Any]) -> dict[str, Any]:
    """``event`` with later copies of any large part replaced by ``{REF: [path]}``."""
    if not isinstance(event, dict) or MARK in event or _has_ref(event):
        return event
    first: dict[str, list[Any]] = {}
    replaced = 0

    def walk(value: Any, path: list[Any], keep: bool) -> Any:
        nonlocal replaced
        if not isinstance(value, (dict, list)):
            return value
        text = json.dumps(value, ensure_ascii=False)
        if len(text) >= MIN_CHARS:
            if not keep and text in first:
                replaced += 1
                return {REF: first[text]}
            first.setdefault(text, path)
        if isinstance(value, dict):
            return {k: walk(v, [*path, k], keep) for k, v in value.items()}
        return [walk(v, [*path, i], keep) for i, v in enumerate(value)]

    order = [k for k in _FIRST if k in event] + [k for k in event if k not in _FIRST]
    done = {k: walk(event[k], [k], k == "injected_items") for k in order}
    if not replaced:
        return event
    return {**{k: done[k] for k in event}, MARK: replaced}


def unpack(row: Any) -> Any:
    """The receipt as it was before ``pack``. A pointer that leads nowhere stays visible as a pointer."""
    if not isinstance(row, dict) or MARK not in row:
        return row

    def resolve(value: Any, depth: int) -> Any:
        if isinstance(value, dict):
            if set(value) == {REF} and depth < 40:
                target: Any = row
                try:
                    for step in value[REF]:
                        while isinstance(target, dict) and set(target) == {REF}:
                            target = _at(row, target[REF])
                        target = target[step]
                except (KeyError, IndexError, TypeError):
                    return value
                return resolve(target, depth + 1)
            return {k: resolve(v, depth) for k, v in value.items()}
        return [resolve(v, depth) for v in value] if isinstance(value, list) else value

    return {k: resolve(v, 0) for k, v in row.items() if k != MARK}


def _at(root: Any, path: list[Any]) -> Any:
    for step in path:
        root = root[step]
    return root
