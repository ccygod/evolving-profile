"""One set of local embedding models for every EP process.

The API and the worker each loaded E5, EmbeddingGemma and Qwen3-Embedding, and every MCP process that
answered a ``kb_search`` loaded EmbeddingGemma once more. Here the process that owns the models (the API)
answers ``POST /internal/encode`` and the others ask it.

* Server: :func:`register` adds the route to a FastAPI app. Work from other processes runs on its own two
  threads and waits behind the API's own queries at the model (``PRIORITY_WORKER``), so a consolidation
  batch cannot use up the threads or the turn of a person's recall.
* Client: with ``EVOLVING_PROFILE_API_ENCODER_URL`` set (worker only, never in the API's own environment)
  ``create_embeddings_from_env`` returns :class:`RemoteOnnxEmbeddings` and ``dense_v2`` sends its texts
  here. No model, tokenizer or runtime is loaded in that process. Unset = everything local, as before.

Same model, same call, same grouping, and JSON carries a Python float exactly: the vectors are
bit-identical to local ones. When the API is restarting the client waits (``WAIT_SECONDS``), then raises
:class:`EncoderUnavailable`; the worker turns that into a deferred task, never into a recall without its
dense arms (consolidation would miss the existing twin and write a duplicate).
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Literal

from .embeddings import OnnxEmbeddings

logger = logging.getLogger(__name__)

ENV_URL = "EVOLVING_PROFILE_API_ENCODER_URL"
ENV_WAIT = "EVOLVING_PROFILE_API_ENCODER_WAIT_SECONDS"
WAIT_SECONDS = 120.0
REQUEST_TIMEOUT = 120.0
RETRY_AFTER_SECONDS = 60
ROUTE = "/internal/encode"
RELEVANCE_ROUTE = "/internal/relevance"  # the controller asks here which candidates answer the prompt
MAX_TEXTS = 256  # per request; the client splits longer lists on E5 group boundaries


class EncoderUnavailable(RuntimeError):
    """The process that owns the models did not answer in time. Nothing was computed; try later."""


def is_unavailable(exc: BaseException | None) -> bool:
    """True when ``exc`` or anything it was raised from / during is an :class:`EncoderUnavailable`."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, EncoderUnavailable):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


# --------------------------------------------------------------------------- client

def remote_url() -> str | None:
    return os.environ.get(ENV_URL, "").strip().rstrip("/") or None


_client: Any = None
_client_lock = threading.Lock()


def _http() -> Any:
    global _client
    with _client_lock:
        if _client is None:
            import httpx

            # trust_env=False: a system proxy must never see memory text.
            _client = httpx.Client(timeout=httpx.Timeout(REQUEST_TIMEOUT, connect=2.0), trust_env=False)
        return _client


def encode_remote(model: str, kind: Literal["query", "document"], texts: list[str]) -> list[list[float]]:
    """Blocking; call from a worker thread. ``model``: ``e5`` or a dense arm name."""
    import httpx

    url = remote_url()
    if url is None:
        raise RuntimeError(f"{ENV_URL} is not set")
    deadline = time.monotonic() + float(os.environ.get(ENV_WAIT) or WAIT_SECONDS)
    delay, warned = 0.25, False
    while True:
        try:
            res = _http().post(url + ROUTE, json={"model": model, "kind": kind, "texts": texts})
            if res.status_code == 200:
                vectors = res.json()["vectors"]
                if len(vectors) != len(texts):
                    raise RuntimeError(f"encoder returned {len(vectors)} vectors for {len(texts)} texts")
                return vectors
            if res.status_code <= 500:  # refused, or the model failed on these texts: waiting would not help
                raise RuntimeError(f"encoder refused the request: HTTP {res.status_code} {res.text[:200]}")
            problem = f"HTTP {res.status_code}"
        except httpx.TransportError as exc:
            problem = type(exc).__name__
        if time.monotonic() + delay > deadline:
            raise EncoderUnavailable(f"encoder at {url} unavailable: {problem}")
        if not warned:
            logger.warning("encoder at %s not answering (%s); waiting for it", url, problem)
            warned = True
        time.sleep(delay)
        delay = min(delay * 2, 5.0)


class RemoteOnnxEmbeddings(OnnxEmbeddings):
    """The configured ONNX model, run by the encoder service. Same identity (provider, model, prefixes) as
    the local one, so the bank's embedding stamp still matches."""

    async def initialize(self) -> None:
        # No request here: worker and API start in any order. The dimension comes from the configuration.
        if self.configured_dimensions is None:
            raise ValueError("EVOLVING_PROFILE_API_EMBEDDINGS_ONNX_DIMENSIONS is required with " + ENV_URL)
        self._dimension = self.configured_dimensions
        logger.info("Embeddings: %s served by %s", self.model_id, remote_url())

    def encode(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("use encode_query or encode_documents: the service adds the prefix")

    def _remote(self, kind: Literal["query", "document"], texts: list[str]) -> list[list[float]]:
        from .onnx_memory import length_groups

        if not texts:
            return []
        if len(texts) <= MAX_TEXTS:
            return encode_remote("e5", kind, texts)
        # Whole groups per request, so every text is padded with the same neighbours as in one local call.
        prefix = self.query_prefix if kind == "query" else self.passage_prefix
        out: list[list[float]] = [[] for _ in texts]
        for group in length_groups([prefix + t for t in texts]):
            for i, vector in zip(group, encode_remote("e5", kind, [texts[i] for i in group]), strict=True):
                out[i] = vector
        return out

    def encode_query(self, texts: list[str]) -> list[list[float]]:
        return self._remote("query", texts)

    def encode_documents(self, texts: list[str]) -> list[list[float]]:
        return self._remote("document", texts)


# --------------------------------------------------------------------------- server

def register(app: Any, get_embeddings: Any) -> None:
    """Add the route. ``get_embeddings()`` returns the process's own initialized E5 provider."""
    from fastapi import HTTPException
    from pydantic import BaseModel, Field

    from .search import dense_v2, head_rerank

    class RelevanceRequest(BaseModel):
        query: str = Field(min_length=1, max_length=2000)
        texts: list[str] = Field(min_length=1, max_length=64)
        timeout: float = Field(default=4.0, gt=0, le=15)

    class EncodeRequest(BaseModel):
        model: Literal["e5", "semantic_v2", "semantic_v3"]
        kind: Literal["query", "document"]
        texts: list[str] = Field(min_length=1, max_length=MAX_TEXTS)

    # FastAPI resolves string annotations in module globals; this class is local.
    globals()["EncodeRequest"] = EncodeRequest
    globals()["RelevanceRequest"] = RelevanceRequest
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="encoder")
    arms = {a.arm: a for a in dense_v2.ARMS}
    judges = ThreadPoolExecutor(max_workers=2, thread_name_prefix="relevance")

    @app.post(RELEVANCE_ROUTE, include_in_schema=False)
    async def internal_relevance(body: RelevanceRequest) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        try:
            return {"scores": await loop.run_in_executor(judges, head_rerank.score_texts, body.query, body.texts, body.timeout)}
        except Exception as exc:
            logger.warning("relevance request failed (%d texts)", len(body.texts), exc_info=True)
            raise HTTPException(status_code=500, detail=f"relevance_failed: {type(exc).__name__}") from exc

    def run(body: Any, backend: Any) -> list[list[float]]:
        if body.model == "e5":
            return backend.encode_query(body.texts) if body.kind == "query" else backend.encode_documents(body.texts)
        spec = arms[body.model]
        if body.kind == "query":
            return [dense_v2.encode_query(t, spec, priority=dense_v2.PRIORITY_WORKER) for t in body.texts]
        return dense_v2.encode_documents(body.texts, spec)

    @app.post(ROUTE, include_in_schema=False)
    async def internal_encode(body: EncodeRequest) -> dict[str, Any]:
        backend = get_embeddings() if body.model == "e5" else None
        if body.model == "e5" and backend is None:
            raise HTTPException(status_code=503, detail="encoder_starting")
        try:
            return {"vectors": await asyncio.get_running_loop().run_in_executor(pool, run, body, backend)}
        except Exception as exc:
            logger.warning("encode request failed (%s, %d texts)", body.model, len(body.texts), exc_info=True)
            raise HTTPException(status_code=500, detail=f"encode_failed: {type(exc).__name__}") from exc


def main() -> None:
    """Stand-alone service (own process instead of inside the API)."""
    import argparse

    import uvicorn
    from fastapi import FastAPI

    from .embeddings import create_embeddings_from_env

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    os.environ.pop(ENV_URL, None)  # this process owns the models
    embeddings = create_embeddings_from_env()
    asyncio.run(embeddings.initialize())
    app = FastAPI()
    register(app, lambda: embeddings)
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
