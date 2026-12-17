"""Per-model sampling-parameter table (EP 7.0).

Some model families reject a non-default ``temperature`` (the Haiku 5 family answered a 0.0 request with
a 400, which failed a consolidation run). Instead of hard-coding one model name, the models that do not
accept it are listed as glob patterns in configuration; for those the parameter is simply not sent.

``EVOLVING_PROFILE_API_LLM_NO_TEMPERATURE_MODELS``: comma-separated ``fnmatch`` patterns matched against
the lower-cased model id (provider prefixes included, so ``*haiku-5*`` also matches
``anthropic/claude-haiku-5-5``). Empty string turns the table off. Switch
``EVOLVING_PROFILE_API_LLM_SAMPLING_TABLE`` (default on) disables the whole mechanism.
"""

from __future__ import annotations

import os
from fnmatch import fnmatchcase

DEFAULT_NO_TEMPERATURE_MODELS = "*claude-haiku-5*"


def _patterns() -> list[str]:
    raw = os.environ.get("EVOLVING_PROFILE_API_LLM_NO_TEMPERATURE_MODELS")
    if raw is None:
        raw = DEFAULT_NO_TEMPERATURE_MODELS
    return [p.strip().lower() for p in raw.split(",") if p.strip()]


def accepts_temperature(model: str | None) -> bool:
    if os.environ.get("EVOLVING_PROFILE_API_LLM_SAMPLING_TABLE", "1").strip().lower() in ("0", "false", "no", "off"):
        return True
    name = (model or "").lower()
    return not any(fnmatchcase(name, p) for p in _patterns())


def effective_temperature(model: str | None, temperature: float | None) -> float | None:
    """``temperature``, or None when the model does not accept it."""
    if temperature is None or accepts_temperature(model):
        return temperature
    return None
