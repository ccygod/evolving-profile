"""Head rerank: a local cross-encoder reorders only the top of the fused list.

Why only the head. A cross-encoder's cost grows linearly with the candidate
count (bge-reranker-v2-m3 on an M4: ~4.7 s for 100 pairs, ~1.8 s for 30), while
on the dev set 161 of 180 targets that make the returned pool are already in the
fused top 30. Reordering just the head buys most of the precision for a third of
the time; the tail keeps its fusion order, so pool coverage cannot regress.

Why fuse instead of replace. Taking the cross-encoder order outright lifted
rank-1 hits from 69 to 93 but also pushed 32 queries down; fusing its rank with
the incoming rank (reciprocal-rank, k=60) kept 82 rank-1 hits with only 15
queries worse. The switch keeps the fused variant; ``..._MODE=replace`` exists
for experiments.

The step is advisory: any failure (model missing, load error, timeout) leaves
the incoming order untouched and logs once. Recall never fails because of it.

Environment:
    EVOLVING_PROFILE_API_RECALL_HEAD_RERANK              true/false (default false)
    EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_MODEL_PATH   local model directory
    EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_TOP_N        head size (default 10)
    EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_MAX_LENGTH   tokens per pair (default 256)
    EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_MODE         fuse | replace (default fuse)
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

logger = logging.getLogger(__name__)

ENV_SWITCH = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK"
ENV_MODEL_PATH = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_MODEL_PATH"
ENV_TOP_N = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_TOP_N"
ENV_MAX_LENGTH = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_MAX_LENGTH"
ENV_MODE = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_MODE"
ENV_TIMEOUT_MS = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_TIMEOUT_MS"
ENV_FP16 = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_FP16"

DEFAULT_MODEL_PATH = "~/.evolving-profile/models/bge-reranker-v2-m3"
DEFAULT_TOP_N = 10
DEFAULT_MAX_LENGTH = 256
RRF_K = 60
DOC_CHAR_LIMIT = 1000
# Whole-step deadline. Rerank is advisory: past this the recall keeps its fused
# order instead of making the hook wait (12-21: busy machine pushed it to 26 s).
DEFAULT_TIMEOUT_MS = 1500

_model: Any = None
_load_failed = False
_lock = threading.Lock()
_predict_lock = threading.Lock()


def enabled() -> bool:
    return os.getenv(ENV_SWITCH, "").strip().lower() in ("1", "true", "yes", "on")


def _int_env(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, "") or default)
    except ValueError:
        return default
    return value if value > 0 else default


def top_n() -> int:
    return _int_env(ENV_TOP_N, DEFAULT_TOP_N)


def timeout_seconds() -> float:
    return _int_env(ENV_TIMEOUT_MS, DEFAULT_TIMEOUT_MS) / 1000.0


def mode() -> str:
    value = os.getenv(ENV_MODE, "fuse").strip().lower()
    return value if value in ("fuse", "replace") else "fuse"


def model_path() -> str:
    return os.path.expanduser(os.getenv(ENV_MODEL_PATH, "") or DEFAULT_MODEL_PATH)


def half_precision(device: str) -> bool:
    """fp16 on the GPU unless switched off: same order as fp32 (12-21 check), ~20% faster, less memory."""
    if device == "cpu":
        return False
    return os.getenv(ENV_FP16, "true").strip().lower() not in ("0", "false", "no", "off")


def _load():
    """Load the cross-encoder once; a failed load is remembered, not retried per query."""
    global _model, _load_failed
    if _model is not None or _load_failed:
        return _model
    with _lock:
        if _model is not None or _load_failed:
            return _model
        try:
            import torch
            from sentence_transformers import CrossEncoder

            device = "mps" if torch.backends.mps.is_available() else "cpu"
            half = half_precision(device)
            _model = CrossEncoder(
                model_path(),
                device=device,
                max_length=_int_env(ENV_MAX_LENGTH, DEFAULT_MAX_LENGTH),
                model_kwargs={"torch_dtype": torch.float16} if half else None,
            )
            logger.info("head rerank model loaded from %s on %s%s", model_path(), device, " (fp16)" if half else "")
        except Exception as exc:  # noqa: BLE001 - advisory step, never fail recall
            _load_failed = True
            logger.warning("head rerank disabled for this process: %s", exc)
    return _model


def warm_up() -> None:
    """Load the model and run one tiny inference, so the first real query is fast."""
    model = _load()
    if model is None:
        return
    try:
        with _predict_lock:
            model.predict([("warm up", "warm up")], show_progress_bar=False)
    except Exception as exc:  # noqa: BLE001 - advisory step
        logger.warning("head rerank warm-up failed: %s", exc)


def document_text(retrieval: Any) -> str:
    """The text the reranker scored offline: ``[date] text`` with the date when known."""
    stamp = getattr(retrieval, "occurred_start", None) or getattr(retrieval, "mentioned_at", None)
    prefix = f"[{stamp.date().isoformat()}] " if stamp is not None and hasattr(stamp, "date") else ""
    return prefix + (getattr(retrieval, "text", "") or "")[:DOC_CHAR_LIMIT]


def reorder(order: list[int], scores: list[float], how: str) -> list[int]:
    """Return a permutation of ``order`` (incoming positions) by reranker score.

    ``fuse`` adds 1/(k+rank) from the reranker to 1/(k+rank) from the incoming order;
    ties keep the incoming order. ``replace`` sorts by reranker score alone.
    """
    by_score = sorted(range(len(order)), key=lambda i: (-scores[i], i))
    if how == "replace":
        return [order[i] for i in by_score]
    fused = [1.0 / (RRF_K + i + 1) for i in range(len(order))]
    for rank, i in enumerate(by_score, 1):
        fused[i] += 1.0 / (RRF_K + rank)
    return [order[i] for i in sorted(range(len(order)), key=lambda i: (-fused[i], i))]


def score_head(query: str, scored_results: list, lock_wait: float | None = None) -> list[int] | None:
    """Return the new order of the first ``top_n()`` results, or None when skipped.

    Pure: never touches ``scored_results``, so a caller that stopped waiting can
    drop the answer safely. Skips (None) when another query holds the model longer
    than ``lock_wait`` seconds instead of queueing behind it.
    """
    n = min(top_n(), len(scored_results))
    if n < 2:
        return None
    model = _load()
    if model is None:
        return None
    pairs = [(query, document_text(sr.candidate.retrieval)) for sr in scored_results[:n]]
    wait = timeout_seconds() if lock_wait is None else lock_wait
    # Parallel facet requests share one model; one inference at a time keeps the
    # device from thrashing and the model's tokenizer state thread-safe.
    if not _predict_lock.acquire(timeout=max(0.0, wait)):
        return None
    try:
        scores = [float(s) for s in model.predict(pairs, batch_size=32, show_progress_bar=False)]
    finally:
        _predict_lock.release()
    return reorder(list(range(n)), scores, mode())


def apply_order(scored_results: list, new_order: list[int]) -> dict[str, Any]:
    """Apply ``score_head``'s order in place.

    The head's existing weights are kept as a set and handed out again in the new
    order, so every later stage that sorts or cuts by weight sees the new order and
    nothing below the head moves. Only the order changes: cross_encoder_score keeps
    its meaning for the min_scores.reranker floor and the per-result breakdown.
    """
    n = len(new_order)
    head = scored_results[:n]
    weights = sorted((sr.weight for sr in head), reverse=True)
    reordered = [head[i] for i in new_order]
    for sr, w in zip(reordered, weights):
        sr.weight = w
    scored_results[:n] = reordered
    moved = sum(1 for pos, i in enumerate(new_order) if pos != i)
    return {"head": n, "moved": moved, "mode": mode()}


def rerank_head(query: str, scored_results: list) -> dict[str, Any] | None:
    """Blocking score-and-apply (tests and synchronous callers)."""
    new_order = score_head(query, scored_results)
    if new_order is None:
        return None
    return apply_order(scored_results, new_order)
