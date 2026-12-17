"""Embedding-model isolation for stored vectors (EP 7.0 M3 round 2, workflow H6).

A stored vector is only comparable with a query vector made by the SAME embedding model
(and the same pooling / prefix / dimension). The dimension is already guarded by the schema;
two different models of equal dimension are not, and mixing them yields confident-looking but
meaningless similarities. This module makes the model identity explicit:

* ``embedding_model_id`` — a short readable identity for the running embeddings provider:
  ``provider:model:dNNN:hash``, where the hash covers provider, model name, file, pooling,
  normalisation, prefixes and an optional operator tag
  (``EVOLVING_PROFILE_API_EMBEDDING_MODEL_TAG``) for "same name, new weights";
* a per-bank stamp in ``banks.config`` under ``ep_embedding_model`` (``{"id", "dimension",
  "stamped_at"}``). The configuration readers ignore unknown keys, so the table needs no change.
  Stamping is an explicit operator step (``tools/stamp_embedding_model.py``): a recall must never
  bless a mixed index by stamping it automatically;
* ``check`` — compares the running identity with the bank's stamp, cached briefly. ``match``,
  ``unstamped`` (no stamp: behaves as before, flagged), or ``mismatch``: the dense arm, the
  graph arm's dense entry points and the temporal arm's dense pool are skipped for that recall
  and the coverage report says so, instead of silently ranking by incomparable vectors. The
  keyword and typed-value arms still answer.

Switching the embedding model is a full rebuild, never an in-place mix (see
``docs`` in the M3 round-2 report): re-embed every memory (and the warm tier) with the new model
into the same dimension, then re-stamp. This module does not implement the rebuild.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

STAMP_KEY = "ep_embedding_model"
ENV_MODEL_TAG = "EVOLVING_PROFILE_API_EMBEDDING_MODEL_TAG"
CACHE_TTL_SECONDS = 60.0

_IDENTITY_ATTRS = (
    "model_id", "model_name", "_model_id", "model", "onnx_file", "pooling", "normalize",
    "query_prefix", "passage_prefix", "tokenizer_name_or_path", "max_tokens", "output_name",
)

_semantic_disabled: ContextVar[bool] = ContextVar("ep_semantic_arm_disabled", default=False)


def semantic_disabled() -> bool:
    """True while a recall runs with the dense arm switched off (embedding-model mismatch)."""
    return _semantic_disabled.get()


def set_semantic_disabled(value: bool):
    return _semantic_disabled.set(value)


def reset_semantic_disabled(token) -> None:
    _semantic_disabled.reset(token)


# ---- write side (retain / consolidation) ----------------------------------------------------
#
# The mirror of the recall guard: with ``EVOLVING_PROFILE_API_RETAIN_EMBEDDING_GUARD`` on and a
# stamped bank whose stamp differs from the running model, new memories are stored WITHOUT a
# vector (a NULL embedding is a valid state: warm-tier rows have one, and the keyword arms, graph
# links by entity, ``read_source`` and exhaustive search all work without it). The semantic links
# that compare a new vector with stored ones are skipped too. Rows written this way carry
# ``metadata.ep_embedding_skipped = "model_mismatch"`` so the rebuild can find them. An unstamped
# bank behaves exactly as before.

ENV_RETAIN_GUARD = "EVOLVING_PROFILE_API_RETAIN_EMBEDDING_GUARD"
SKIPPED_METADATA_KEY = "ep_embedding_skipped"
SKIPPED_METADATA_VALUE = "model_mismatch"

_write_vectors_disabled: ContextVar[bool] = ContextVar("ep_write_vectors_disabled", default=False)


def retain_guard_enabled() -> bool:
    return os.environ.get(ENV_RETAIN_GUARD, "").strip().lower() in ("1", "true", "yes", "on")


def write_vectors_disabled() -> bool:
    """True while a write runs against a bank whose stamped model differs from the running one."""
    return _write_vectors_disabled.get()


def set_write_vectors_disabled(value: bool):
    return _write_vectors_disabled.set(value)


def reset_write_vectors_disabled(token) -> None:
    _write_vectors_disabled.reset(token)


async def enter_write_guard(conn, fq_banks: str, bank_id: str, embeddings: Any):
    """Decide once per write batch. Returns a ContextVar token to reset, or None (nothing changed).

    Fail-open: ``unstamped`` / ``error`` / ``match`` all write vectors as before.
    """
    if not retain_guard_enabled():
        return None
    state = await check(conn, fq_banks, bank_id, embeddings)
    if state.status != "mismatch":
        return None
    logger.warning(
        "embedding model %s differs from the stamp %s of bank %s: writing memories without vectors",
        state.current, state.stored, bank_id,
    )
    return set_write_vectors_disabled(True)


def describe(embeddings: Any) -> dict[str, Any]:
    """The facts that make one embeddings configuration comparable only with itself."""
    info: dict[str, Any] = {"provider": str(getattr(embeddings, "provider_name", type(embeddings).__name__))}
    for attr in _IDENTITY_ATTRS:
        value = getattr(embeddings, attr, None)
        if value is not None and not callable(value):
            info[attr.lstrip("_")] = value
    try:
        info["dimension"] = int(embeddings.dimension)
    except Exception:
        info["dimension"] = None
    tag = os.getenv(ENV_MODEL_TAG)
    if tag:
        info["tag"] = tag
    return info


def embedding_model_id(embeddings: Any) -> str:
    info = describe(embeddings)
    digest = hashlib.sha1(json.dumps(info, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:8]
    model = str(info.get("model_id") or info.get("model_name") or info.get("model") or "unknown")
    return f"{info['provider']}:{model}:d{info.get('dimension')}:{digest}"


@dataclass
class GuardState:
    status: str  # match | mismatch | unstamped | error
    current: str
    stored: str | None = None
    checked_at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "current": self.current, "stored": self.stored}


_CACHE: dict[str, GuardState] = {}


def reset_cache() -> None:
    _CACHE.clear()


async def read_stamp(conn, fq_banks: str, bank_id: str) -> dict[str, Any] | None:
    row = await conn.fetchrow(f"SELECT config FROM {fq_banks} WHERE bank_id = $1", bank_id)
    if row is None or not row["config"]:
        return None
    cfg = row["config"]
    cfg = json.loads(cfg) if isinstance(cfg, str) else cfg
    stamp = cfg.get(STAMP_KEY)
    return stamp if isinstance(stamp, dict) else None


async def check(conn, fq_banks: str, bank_id: str, embeddings: Any, *, ttl: float = CACHE_TTL_SECONDS) -> GuardState:
    """Compare the running model with the bank's stamp. Never raises: ``error`` means "could not tell"."""
    cached = _CACHE.get(bank_id)
    if cached is not None and time.monotonic() - cached.checked_at < ttl:
        return cached
    current = embedding_model_id(embeddings)
    try:
        stamp = await read_stamp(conn, fq_banks, bank_id)
        stored = (stamp or {}).get("id")
        status = "unstamped" if not stored else ("match" if stored == current else "mismatch")
        state = GuardState(status, current, stored, time.monotonic())
    except Exception:
        logger.warning("embedding-model stamp check failed", exc_info=True)
        state = GuardState("error", current, None, time.monotonic())
    _CACHE[bank_id] = state
    return state


async def write_stamp(conn, fq_banks: str, bank_id: str, model_id: str, dimension: int | None) -> None:
    """Record which model made the bank's vectors (operator tool; an explicit decision)."""
    stamp = {"id": model_id, "dimension": dimension, "stamped_at": datetime.now(UTC).isoformat()}
    await conn.execute(
        f"UPDATE {fq_banks} SET config = COALESCE(config, '{{}}'::jsonb) || jsonb_build_object($2::text, $3::jsonb) "
        f"WHERE bank_id = $1",
        bank_id,
        STAMP_KEY,
        json.dumps(stamp),
    )
    _CACHE.pop(bank_id, None)
