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
    EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_IDLE_UNLOAD_MINUTES
        free the model (about 1.5 GB) after this many idle minutes, load it again on the next use;
        0 = keep it loaded (default). 15 is a sensible value. The recalls that arrive while it
        loads keep their fused order.

Every attempt writes one log line, ``head rerank outcome=applied`` or ``head rerank
outcome=skipped reason=...``; ep-health-watch.py reads the skip rate from them.
"""

from __future__ import annotations

import atexit
import hashlib
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from ..local_device import release_local_inference_memory

logger = logging.getLogger(__name__)

ENV_SWITCH = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK"
ENV_MODEL_PATH = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_MODEL_PATH"
ENV_TOP_N = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_TOP_N"
ENV_MAX_LENGTH = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_MAX_LENGTH"
ENV_MODE = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_MODE"
ENV_TIMEOUT_MS = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_TIMEOUT_MS"
#: GGUF file of the same model; when set and present, llama.cpp runs it and torch is never imported.
ENV_GGUF = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_GGUF"
ENV_FP16 = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_FP16"
ENV_CACHE_DIR = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_FP16_DIR"
ENV_IDLE_UNLOAD_MINUTES = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_IDLE_UNLOAD_MINUTES"

DEFAULT_MODEL_PATH = "~/.evolving-profile/models/bge-reranker-v2-m3"
DEFAULT_CACHE_DIR = "~/.evolving-profile/cache/reranker-fp16"
DEFAULT_TOP_N = 10
DEFAULT_MAX_LENGTH = 256
RRF_K = 60
DOC_CHAR_LIMIT = 1000
GPU_POOL_SPARE_BYTES = 256 * 1024 * 1024
# Whole-step deadline. Rerank is advisory: past this the recall keeps its fused
# order instead of making the hook wait (12-21: busy machine pushed it to 26 s).
DEFAULT_TIMEOUT_MS = 1500

# With less than this left after the lock wait, the answer would arrive past the caller's deadline:
# the inference is wasted and the next query queues behind it.
MIN_PREDICT_SECONDS = 0.8
# A busy machine skips many times in a row. Stop trying for a while instead of charging every recall the wait.
BREAKER_SKIPS = 3
BREAKER_SECONDS = 300.0
BREAKER_REASONS = ("timeout", "busy", "no_time_left", "error")

_model: Any = None
_load_failed = False
# One breaker for people, one for evaluation and probes: a test run used to open it for everybody, and
# its own later answers were then measured without the reranker.
_consecutive_skips = {"live": 0, "synthetic": 0}
_breaker_until = {"live": 0.0, "synthetic": 0.0}
EVAL_TIMEOUT_FACTOR = 4  # an evaluation waits its turn instead of measuring a skipped step
_lock = threading.Lock()
_predict_lock = threading.Lock()
_last_used = 0.0
_idle_timer: threading.Timer | None = None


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


def traffic() -> str:
    from ..request_origin import current_synthetic

    return "synthetic" if current_synthetic() else "live"


def timeout_seconds() -> float:
    from ..request_origin import current_synthetic

    seconds = _int_env(ENV_TIMEOUT_MS, DEFAULT_TIMEOUT_MS) / 1000.0
    return seconds * EVAL_TIMEOUT_FACTOR if current_synthetic() == "eval" else seconds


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


def idle_unload_seconds() -> float:
    """Idle time after which the model is freed; 0 keeps it loaded."""
    return _int_env(ENV_IDLE_UNLOAD_MINUTES, 0) * 60.0


def record_outcome(skip_reason: str | None, seconds: float) -> None:
    """Log one rerank attempt. The wording is parsed by ep-health-watch.py; keep both in step."""
    lane = traffic()
    if skip_reason is None:
        _consecutive_skips[lane] = 0
        logger.info("head rerank outcome=applied seconds=%.3f", seconds)
        return
    logger.warning("head rerank outcome=skipped reason=%s seconds=%.3f", skip_reason, seconds)
    if skip_reason not in BREAKER_REASONS:
        return
    _consecutive_skips[lane] += 1
    if _consecutive_skips[lane] >= BREAKER_SKIPS:
        _consecutive_skips[lane] = 0
        _breaker_until[lane] = time.monotonic() + BREAKER_SECONDS
        logger.warning("head rerank breaker open for %.0fs after %d skips in a row", BREAKER_SECONDS, BREAKER_SKIPS)


def breaker_open() -> bool:
    return time.monotonic() < _breaker_until[traffic()]


def _mark_used() -> None:
    """Note a use and make sure an idle check is scheduled (only when idle unload is on)."""
    global _last_used, _idle_timer
    _last_used = time.monotonic()
    idle = idle_unload_seconds()
    if idle and _idle_timer is None:
        _schedule_idle_check(idle)


def _schedule_idle_check(delay: float) -> None:
    global _idle_timer
    _idle_timer = threading.Timer(delay, _idle_check)
    _idle_timer.daemon = True
    _idle_timer.start()


def _idle_check() -> None:
    """Free the model once it has been idle long enough, else look again when it could be."""
    global _model, _idle_timer
    idle = idle_unload_seconds()
    if not idle or _model is None:
        _idle_timer = None
        return
    remaining = _last_used + idle - time.monotonic()
    if remaining <= 0 and _predict_lock.acquire(blocking=False):
        try:
            if hasattr(_model, "close"):
                _model.close()
            _model = None
            _idle_timer = None
            # Also hands freed heap pages back to the system; without that the process stayed ~1.5 GB larger.
            release_local_inference_memory("mps" if "torch" in sys.modules else None)
        finally:
            _predict_lock.release()
        logger.info("head rerank model unloaded after %.0f idle minutes", idle / 60)
        return
    _schedule_idle_check(max(remaining, 1.0))


def _close_at_exit() -> None:
    """llama.cpp aborts the process at exit when a Metal model was not freed."""
    global _model
    if _predict_lock.acquire(timeout=5):
        try:
            if hasattr(_model, "close"):
                _model.close()
            _model = None
        finally:
            _predict_lock.release()


atexit.register(_close_at_exit)


_HALVE = """
import sys
from safetensors.torch import load_file, save_file
weights = load_file(sys.argv[1])
save_file({k: v.half() if v.is_floating_point() else v for k, v in weights.items()}, sys.argv[2], metadata={"format": "pt"})
"""


def half_precision_copy(path: str) -> str:
    """Directory of a copy with fp16 weights, made once; ``path`` itself when that is not possible.

    The published file is fp32, and halving it while loading leaves about 1.1 GB of heap behind for a
    model that needs 1.1 GB. From an fp16 file the scores are identical (12-21)."""
    work = None
    try:
        source = Path(path).resolve(strict=True)
        weights = source / "model.safetensors"
        stat = weights.stat()
        root = Path(os.getenv(ENV_CACHE_DIR, "").strip() or DEFAULT_CACHE_DIR).expanduser()
        key = hashlib.sha256(f"{source}|{stat.st_size}|{stat.st_mtime_ns}".encode()).hexdigest()[:16]
        target = root / key
        if not (target / "model.safetensors").exists():
            root.mkdir(parents=True, exist_ok=True)
            work = tempfile.mkdtemp(prefix="building-", dir=root)
            for item in source.iterdir():
                if item.is_file() and item.name != weights.name:
                    shutil.copy2(item, work)
            # In a child process, so the fp32 weights never enter this one.
            subprocess.run(
                [sys.executable, "-c", _HALVE, str(weights), os.path.join(work, weights.name)],
                check=True, capture_output=True, timeout=180,
            )
            try:
                os.rename(work, target)
                work = None
            except OSError:
                if not (target / "model.safetensors").exists():  # otherwise another process finished first
                    raise
        return str(target)
    except Exception as exc:  # noqa: BLE001 - only a memory saving
        logger.info("head rerank: no fp16 copy, loading the original weights (%s)", exc)
        return path
    finally:
        if work:
            shutil.rmtree(work, ignore_errors=True)


def _load():
    """Load the cross-encoder once; a failed load is remembered, not retried per query."""
    global _model, _load_failed
    if _model is not None or _load_failed:
        return _model
    with _lock:
        if _model is not None or _load_failed:
            return _model
        gguf = os.path.expanduser(os.getenv(ENV_GGUF, "").strip())
        if gguf and os.path.isfile(gguf):
            try:
                from ..llama_slim import GgufReranker
                from ..onnx_memory import SpmTokenizer
                from .dense_v2 import _load_lock  # llama.cpp loads must not overlap

                length = _int_env(ENV_MAX_LENGTH, DEFAULT_MAX_LENGTH)
                spm = os.path.join(model_path(), "sentencepiece.bpe.model")
                with _load_lock:
                    _model = GgufReranker(gguf, SpmTokenizer(spm, length), length, top_n())
                logger.info("head rerank model loaded from %s (llama.cpp)", gguf)
                return _model
            except Exception as exc:  # noqa: BLE001
                logger.warning("head rerank: GGUF not usable, loading with torch: %s", exc)
        try:
            import torch
            from sentence_transformers import CrossEncoder

            device = "mps" if torch.backends.mps.is_available() else "cpu"
            half = half_precision(device)
            _model = CrossEncoder(
                half_precision_copy(model_path()) if half else model_path(),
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
    try:
        with _predict_lock:
            model = _load()
            if model is None:
                return
            model.predict([("warm up", "warm up")], show_progress_bar=False)
            _mark_used()
    except Exception as exc:  # noqa: BLE001 - advisory step
        logger.warning("head rerank warm-up failed: %s", exc)


def _prepare() -> None:
    from .dense_v2 import load_enabled_arms

    try:
        load_enabled_arms()  # needed first, and llama.cpp loads run one at a time
        with _predict_lock:
            if _load() is not None:
                _mark_used()
    except Exception as exc:  # noqa: BLE001 - advisory step
        logger.warning("head rerank early load failed: %s", exc)


def load_ahead() -> None:
    """Start loading an unloaded model while the recall is still searching.

    The first question after an idle spell used to load it after the search: 0.8 s of the step's 1.5 s,
    then no time left to use it (12-22). Returns at once."""
    if enabled() and _model is None and not _load_failed and not _lock.locked() and not breaker_open():
        threading.Thread(target=_prepare, name="head-rerank-load", daemon=True).start()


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


def _trim_gpu_pool() -> None:
    """Hand the GPU buffers of past inputs back once they add up.

    MPS keeps buffers for every input shape it has seen: after 30 varied queries the pool held twice the
    model's 1.1 GB. Emptying it each time costs ~65 ms, so only when enough has piled up."""
    torch = sys.modules.get("torch")
    if torch is None:
        return
    try:
        if torch.backends.mps.is_available():
            idle = torch.mps.driver_allocated_memory() - torch.mps.current_allocated_memory()
            if idle > GPU_POOL_SPARE_BYTES:
                torch.mps.empty_cache()
    except Exception as exc:  # noqa: BLE001 - housekeeping, never fail a finished rerank
        logger.debug("head rerank GPU pool not trimmed: %s", exc)


def score_head(
    query: str,
    scored_results: list,
    lock_wait: float | None = None,
    status: dict[str, str] | None = None,
    deadline_at: float | None = None,
) -> list[int] | None:
    """Return the new order of the first ``top_n()`` results, or None when skipped.

    Pure: never touches ``scored_results``, so a caller that stopped waiting can
    drop the answer safely. Skips (None) when another query holds the model longer
    than ``lock_wait`` seconds instead of queueing behind it, or cannot finish loading it in time.
    ``deadline_at`` (``time.monotonic``) is when the caller stops waiting: an inference
    that cannot finish by then is not started.
    ``status["reason"]`` tells the caller why a step that should have run was skipped.
    """
    status = {} if status is None else status
    n = min(top_n(), len(scored_results))
    if n < 2:
        return None
    if breaker_open():
        status["reason"] = "breaker_open"
        return None
    needed = min(MIN_PREDICT_SECONDS, timeout_seconds() / 2)
    if _model is None:  # another thread may be loading it (load_ahead): wait only as long as it can still be used
        left = 0.0 if deadline_at is None else max(0.0, deadline_at - needed - time.monotonic())
        if not _lock.acquire(timeout=left):
            status["reason"] = "loading"
            return None
        _lock.release()
    if _load() is None:
        status["reason"] = "model_unavailable"
        return None
    pairs = [(query, document_text(sr.candidate.retrieval)) for sr in scored_results[:n]]
    wait = timeout_seconds() if lock_wait is None else lock_wait
    if deadline_at is not None:
        wait = min(wait, deadline_at - needed - time.monotonic())
    # Parallel facet requests share one model; one inference at a time keeps the
    # device from thrashing and the model's tokenizer state thread-safe.
    if not _predict_lock.acquire(timeout=max(0.0, wait)):
        status["reason"] = "busy"
        return None
    if deadline_at is not None and deadline_at - time.monotonic() < needed:
        _predict_lock.release()
        status["reason"] = "no_time_left"
        return None
    try:
        # Read again under the lock: the idle check may have closed the model since _load() above.
        model = _load()
        if model is None:
            status["reason"] = "model_unavailable"
            return None
        scores = [float(s) for s in model.predict(pairs, batch_size=32, show_progress_bar=False)]
        _trim_gpu_pool()
    finally:
        _mark_used()
        _predict_lock.release()
    return reorder(list(range(n)), scores, mode())


def score_texts(query: str, texts: list[str], timeout: float) -> list[float] | None:
    """How well each text answers ``query`` (0 to 1), or None when not all could be scored in time.

    The model is taken for ten texts at a time, so a search that waits to order its head gets its turn.
    """
    if not enabled() or not texts:
        return None
    deadline = time.monotonic() + timeout
    scores: list[float] = []
    for start in range(0, len(texts), 10):
        if not _predict_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return None
        try:
            model = _load()
            if model is None or time.monotonic() >= deadline:
                return None
            pairs = [(query, text[:DOC_CHAR_LIMIT]) for text in texts[start : start + 10]]
            scores.extend(float(s) for s in model.predict(pairs, batch_size=32, show_progress_bar=False))
        finally:
            _mark_used()
            _predict_lock.release()
    return scores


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
