"""llama.cpp models without the memory that ``llama_cpp.Llama`` reserves for text generation.

Measured 2026-12-21 (llama-cpp-python 0.3.38, M4), footprint besides the mapped weights:

* ``Llama(embedding=True)`` asks for 256 parallel sequences, and llama.cpp keeps one row of logits per
  sequence: 257 MB for EmbeddingGemma, 149 MB for Qwen3-Embedding, never read. We embed one text at a time.
* a 2048-token context costs Qwen3 224 MB of KV cache plus up to 360 MB of scratch, although nearly every
  text has fewer than 512 tokens. The 512-token context stays; the full one lives only while it is needed.

Vectors are bit-identical to ``Llama(n_ctx=2048).embed`` (162 of 162 texts, 23 of them over 512 tokens).
"""

from __future__ import annotations

import math
import threading
import time
from typing import Any

SMALL_TOKENS = 512
FULL_TOKENS = 2048
FULL_IDLE_SECONDS = 60.0


class SlimEmbedder:
    """``embed(text)`` of one llama.cpp embedding model. Not thread-safe: the caller holds the model's gate."""

    def __init__(self, path: str, *, last_token_pooling: bool = False) -> None:
        import llama_cpp
        import numpy as np
        from llama_cpp import _internals

        self._lib = lib = llama_cpp.llama_cpp
        self._internals = _internals
        kwargs: dict[str, Any] = {"pooling_type": lib.LLAMA_POOLING_TYPE_LAST} if last_token_pooling else {}
        # Llama() takes n_seq_max from this function and offers no argument for it. Loads are serialized.
        original = lib.llama_max_parallel_sequences
        lib.llama_max_parallel_sequences = lambda: 1
        try:
            self._llm = llm = llama_cpp.Llama(
                model_path=path, embedding=True, n_ctx=SMALL_TOKENS, n_batch=SMALL_TOKENS, n_ubatch=SMALL_TOKENS,
                n_gpu_layers=-1, verbose=False, **kwargs,
            )
        finally:
            lib.llama_max_parallel_sequences = original
        if llm.context_params.n_seq_max != 1:
            raise RuntimeError("llama-cpp-python no longer takes n_seq_max from llama_max_parallel_sequences")
        llm.scores = np.empty((0, 0), dtype=np.single)  # logits of a generating model
        self._append_eos = last_token_pooling  # its hidden state is the vector; llama.cpp does not append it
        self._eos = llm.token_eos()
        self._n_embd = llm.n_embd()
        self._small = (llm._ctx, _internals.LlamaBatch(n_tokens=SMALL_TOKENS, embd=0, n_seq_max=1, verbose=False))
        self._full: tuple[Any, Any] | None = None
        self._full_used = 0.0
        self._timer: threading.Timer | None = None

    def tokenize(self, text: str) -> list[int]:
        raw = text.encode("utf-8")
        if not self._append_eos:
            return self._llm.tokenize(raw)[:FULL_TOKENS]
        tokens = self._llm.tokenize(raw, add_bos=False, special=True)
        return (tokens if tokens and tokens[-1] == self._eos else tokens + [self._eos])[:FULL_TOKENS]

    def _full_context(self) -> tuple[Any, Any]:
        if self._full is None:
            small = self._llm.context_params
            params = type(small).from_buffer_copy(small)
            params.n_ctx = params.n_batch = params.n_ubatch = FULL_TOKENS
            self._full = (
                self._internals.LlamaContext(model=self._llm._model, params=params, verbose=False),
                self._internals.LlamaBatch(n_tokens=FULL_TOKENS, embd=0, n_seq_max=1, verbose=False),
            )
        self._full_used = time.monotonic()
        return self._full

    def release_full(self, idle_seconds: float = 0.0) -> bool:
        """Free the full context once idle; True when none is left. Creating it again takes 15-90 ms."""
        if self._full is not None and time.monotonic() - self._full_used >= idle_seconds:
            context, batch = self._full
            self._full = None
            context.close()
            batch.close()
        return self._full is None

    def close(self) -> None:
        self.release_full()
        self._small[1].close()
        self._llm.close()

    def embed(self, text: str, normalize: bool = True) -> list[float]:
        tokens = self.tokenize(text)
        context, batch = self._small if len(tokens) <= SMALL_TOKENS else self._full_context()
        batch.reset()
        batch.add_sequence(tokens, 0, True)
        context.kv_cache_clear()
        context.decode(batch)
        batch.reset()
        vector = self._lib.llama_get_embeddings_seq(context.ctx, 0)[: self._n_embd]
        return self._internals.normalize_embedding(vector) if normalize else vector


class GgufReranker:
    """bge-reranker-v2-m3 from a GGUF file, in place of sentence-transformers and torch.

    Same tokens as the published tokenizer; probabilities differ from torch fp16 by 0.0008 on average (f16 file)."""

    def __init__(self, path: str, tokenizer: Any, max_length: int = 256, pairs: int = 10) -> None:
        import llama_cpp
        from llama_cpp import _internals
        from llama_cpp._logger import set_verbose

        self._lib = lib = llama_cpp.llama_cpp
        set_verbose(False)
        lib.llama_backend_init()
        self._tokenizer, self._max_length, self._pairs = tokenizer, max_length, pairs
        model_params = lib.llama_model_default_params()
        model_params.n_gpu_layers = -1
        self._model = _internals.LlamaModel(path_model=path, params=model_params, verbose=False)
        params = lib.llama_context_default_params()
        params.n_ctx = params.n_batch = params.n_ubatch = pairs * max_length
        params.n_seq_max = pairs
        params.embeddings = params.kv_unified = True
        params.pooling_type = lib.LLAMA_POOLING_TYPE_RANK
        self._context = _internals.LlamaContext(model=self._model, params=params, verbose=False)
        self._batch = _internals.LlamaBatch(n_tokens=pairs * max_length, embd=0, n_seq_max=1, verbose=False)

    def close(self) -> None:
        self._context.close()
        self._batch.close()
        self._model.close()

    def _pair(self, query: str, document: str) -> list[int]:
        a, b = self._tokenizer.ids(query.strip()), self._tokenizer.ids(document.strip())
        room = self._max_length - 4
        if len(a) + len(b) > room:  # as in tokenizers' LongestFirst
            n1, n2 = sorted((len(a), len(b)))
            n2 = n1 if n1 > room else max(n1, room - n1)
            if n1 + n2 > room:
                n1 = room // 2
                n2 = n1 + room % 2
            a, b = (a[:n2], b[:n1]) if len(a) > len(b) else (a[:n1], b[:n2])
        return [0, *a, 2, 2, *b, 2]

    def predict(self, pairs: list[tuple[str, str]], **_: Any) -> list[float]:
        scores: list[float] = []
        for start in range(0, len(pairs), self._pairs):
            chunk = pairs[start : start + self._pairs]
            self._batch.reset()
            for seq, (query, document) in enumerate(chunk):
                self._batch.add_sequence(self._pair(query, document), seq, True)
            self._context.decode(self._batch)
            for seq in range(len(chunk)):
                logit = self._lib.llama_get_embeddings_seq(self._context.ctx, seq)[0]
                scores.append(1.0 / (1.0 + math.exp(-logit)))
        self._batch.reset()
        return scores


def release_when_idle(embedder: SlimEmbedder, hold: Any) -> None:
    """Start the timer that frees the full context after ``FULL_IDLE_SECONDS`` without use. Call while
    holding the model's gate; ``hold`` takes that gate for the timer."""

    def check() -> None:
        with hold():
            embedder._timer = None
            if not embedder.release_full(FULL_IDLE_SECONDS):
                release_when_idle(embedder, hold)

    if embedder._full is not None and embedder._timer is None:
        embedder._timer = threading.Timer(FULL_IDLE_SECONDS, check)
        embedder._timer.daemon = True
        embedder._timer.start()
