"""Read a hook's JSON from the host.

A host that cuts a long text by UTF-16 units can leave half an emoji at the cut. JSON carries it, but it
cannot be written, hashed or sent as UTF-8, and one such character used to cost the whole turn its
memories. It is replaced here, before anything else sees the text.
"""
from __future__ import annotations

import json
import re
import sys
from typing import Any

_HALF = re.compile("[\ud800-\udfff]")


def whole_characters(value: Any) -> Any:
    if isinstance(value, str):
        return _HALF.sub("\ufffd", value) if _HALF.search(value) else value
    if isinstance(value, dict):
        return {whole_characters(k): whole_characters(v) for k, v in value.items()}
    return [whole_characters(v) for v in value] if isinstance(value, list) else value


def read_hook_input(stream: Any = None) -> Any:
    """What ``json.load`` gives (and raises), with half characters replaced."""
    return whole_characters(json.load(sys.stdin if stream is None else stream))
