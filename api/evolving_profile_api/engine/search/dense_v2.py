"""Second dense recall arm: EmbeddingGemma vectors searched next to the E5 arm (EP 7.1.1).

Why a second arm instead of a model swap. On the 2026-12-21 shadow A/B over the golden set
(dev group, 180 user_recall questions with sources in the hot tier) EmbeddingGemma-300M put the
expected source in its own top 300 for 175 questions against E5-small's 165, and in the top 10
for 141 against 127; on the groups never used for tuning (anchor + holdout, 95 questions) its MRR
was 0.620 against 0.515. Replayed through the live fusion (same arm lists, same RRF and weights),
adding it as an extra arm raised the expected source into the fused top 10 for 144 questions
against 134 and lost one, while replacing E5 outright kept the top 10 at 134. Every similarity
threshold in the engine (dedupe, graph seeds, rewrite trigger, temporal entry points) was tuned on
E5 cosines, which sit on a different scale, so E5 stays the ``semantic`` arm and this one only
adds votes to fusion.

Pieces:

* ``encode_query`` / ``encode_documents`` — llama.cpp in process, model loaded once per process
  (the API is one long-lived process; ~330 MB), serialised by a gate that lets queries go before the sync's
  documents (a llama context is not thread-safe). EmbeddingGemma's prompt format is fixed: ``task: search result | query: …`` for
  queries, ``title: none | text: …`` for documents.
* ``retrieve_dense_v2_sql`` — nearest rows of the side table ``memory_unit_dense_v2`` joined
  to ``memory_units``, per fact type, under the same visibility filters as the E5 arm (bank, hot
  tier, tags, tag groups, update window, lifecycle view). Scores go to ``similarity_v2``, never to
  ``similarity``: nothing downstream may compare them with E5 cosines. The planner picks the HNSW
  index or a full scan by cost; ``arm_limit`` keeps the row count where the index wins.
* ``sync_once`` / ``sync_loop`` — keep the side table current: embed hot units with no row, with a
  row from another model, or whose text changed since (``text_sha``). Runs inside the API on a
  timer while the switch is on; a failure only delays the next round.

Switch: ``EVOLVING_PROFILE_API_RECALL_DENSE_V2`` (default off). Off = the arm never runs and the
side table is ignored. Model file: ``EVOLVING_PROFILE_API_RECALL_DENSE_V2_MODEL_PATH``.

A third arm, ``semantic_v3`` (Qwen3-Embedding-0.6B, 1024 dims, side table ``memory_unit_dense_v3``),
reuses the same code through a :class:`DenseArm` spec; switch ``EVOLVING_PROFILE_API_RECALL_DENSE_V3``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import threading
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..memory_engine import fq_table
from .tags import TagGroup, TagsMatch, build_tag_groups_where_clause, build_tags_where_clause_simple
from .types import RetrievalResult

logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class DenseArm:
    """One extra dense arm: which model, which side table, how texts are framed for it."""

    arm: str  # fusion arm name, also the RecallArms attribute
    score_field: str  # RetrievalResult attribute the arm's cosine goes to
    table: str
    dimensions: int
    env_switch: str
    env_model_path: str
    default_model_path: str
    query_prefix: str
    doc_prefix: str
    last_token_pooling: bool = False  # Qwen3-Embedding: hidden state of the appended <|endoftext|>

    def enabled(self) -> bool:
        return os.environ.get(self.env_switch, "").strip().lower() in ("1", "true", "yes", "on")

    def model_path(self) -> str:
        return str(Path(os.environ.get(self.env_model_path) or self.default_model_path).expanduser())

    def model_id(self) -> str:
        """What the stored vectors were made with; rows from another model are re-embedded."""
        return "gguf:" + Path(self.model_path()).name


GEMMA = DenseArm(
    arm="semantic_v2",
    score_field="similarity_v2",
    table="memory_unit_dense_v2",
    dimensions=768,
    env_switch="EVOLVING_PROFILE_API_RECALL_DENSE_V2",
    env_model_path="EVOLVING_PROFILE_API_RECALL_DENSE_V2_MODEL_PATH",
    default_model_path="~/.evolving-profile/models/embeddinggemma-300M-Q8_0.gguf",
    query_prefix="task: search result | query: ",
    doc_prefix="title: none | text: ",
)
#: Third dense arm (EP 7.1.1). Qwen3-Embedding-0.6B on its own is not better than EmbeddingGemma on
#: the golden dev group (MRR 0.456 vs 0.512 within fact type) but it finds different sources: replayed
#: through the live fusion as an extra arm at weight 0.6 it raised the fused top 5 from 124 to 132 and
#: the top 60 from 161 to 166 of 180 questions and dropped none; replacing EmbeddingGemma lost two.
QWEN3 = DenseArm(
    arm="semantic_v3",
    score_field="similarity_v3",
    table="memory_unit_dense_v3",
    dimensions=1024,
    env_switch="EVOLVING_PROFILE_API_RECALL_DENSE_V3",
    env_model_path="EVOLVING_PROFILE_API_RECALL_DENSE_V3_MODEL_PATH",
    default_model_path="~/.evolving-profile/models/Qwen3-Embedding-0.6B-Q8_0.gguf",
    query_prefix=(
        "Instruct: Given a question about the user's past work and life, retrieve memory records that answer it\n"
        "Query:"
    ),
    doc_prefix="",
    last_token_pooling=True,
)
ARMS = (GEMMA, QWEN3)

# Backward-compatible names for the EmbeddingGemma arm.
ENV_SWITCH = GEMMA.env_switch
ENV_MODEL_PATH = GEMMA.env_model_path
ENV_SYNC_SECONDS = "EVOLVING_PROFILE_API_RECALL_DENSE_V2_SYNC_SECONDS"
DEFAULT_MODEL_PATH = GEMMA.default_model_path
TABLE = GEMMA.table
DIMENSIONS = GEMMA.dimensions
MAX_CHARS = 1500  # same cut as the knowledge plane's GGUF encoder; ~512 tokens of Chinese text
QUERY_PREFIX = GEMMA.query_prefix
DOC_PREFIX = GEMMA.doc_prefix
SYNC_BATCH = 64

#: Rows per fact type each extra arm returns, whatever the recall budget. These arms only vote by rank
#: and the fused pool is cut to 100, so what they rank below a few hundred hardly matters (12-21, 323
#: golden questions replayed: no hit entered or left the top 1, 5 or 10), while asking for 1000 can
#: make PostgreSQL read every stored vector (hundreds of MB that may have been paged out).
#: 0 = follow the recall budget, as before.
ENV_LIMIT = "EVOLVING_PROFILE_API_RECALL_DENSE_EXTRA_LIMIT"
DEFAULT_LIMIT = 300
#: HNSW candidate list for these arms: wider than the row cap, so the approximate walk
#: rarely misses a neighbour the exact scan would have returned. 0 = the connection's own setting.
ENV_EF_SEARCH = "EVOLVING_PROFILE_API_RECALL_DENSE_EXTRA_EF_SEARCH"
DEFAULT_EF_SEARCH = 800
QUERY_CACHE_SIZE = 64


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, "").strip() or default))
    except ValueError:
        return default


def arm_limit(limit: int) -> int:
    cap = _int_env(ENV_LIMIT, DEFAULT_LIMIT)
    return min(int(limit), cap) if cap else int(limit)


def ef_search() -> int:
    return min(1000, _int_env(ENV_EF_SEARCH, DEFAULT_EF_SEARCH))  # 1000 is pgvector's maximum


def enabled() -> bool:
    return GEMMA.enabled()


def model_path() -> str:
    return GEMMA.model_path()


def model_id() -> str:
    return GEMMA.model_id()


def enabled_arms() -> list[DenseArm]:
    return [a for a in ARMS if a.enabled()]


def text_sha(text: str | None) -> str:
    """Must equal the SQL ``left(encode(sha256(convert_to(text,'UTF8')),'hex'),16)`` used by the sync."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


class _ModelGate:
    """One holder at a time (a llama context is not thread-safe); waiting queries go before documents.

    A plain lock is not enough: the background sync takes it again right after releasing it, and a
    recall query can lose that race many times in a row."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._busy = False
        self._queries_waiting = 0

    @contextmanager
    def hold(self, *, query: bool) -> Iterator[None]:
        with self._cond:
            if query:
                self._queries_waiting += 1
                try:
                    self._cond.wait_for(lambda: not self._busy)
                finally:
                    self._queries_waiting -= 1
            else:
                self._cond.wait_for(lambda: not self._busy and not self._queries_waiting)
            self._busy = True
        try:
            yield
        finally:
            with self._cond:
                self._busy = False
                self._cond.notify_all()


# One model and one gate per arm (two models may run side by side).
_gates: dict[str, _ModelGate] = {a.arm: _ModelGate() for a in ARMS}
_models: dict[str, Any] = {}
# llama.cpp points the whole process's stdout and stderr at /dev/null while it loads a model, then puts
# back what it found. Two loads at once: the second finds /dev/null, and the API logs nowhere from then on.
_load_lock = threading.Lock()


def _llama(spec: DenseArm) -> Any:
    llm = _models.get(spec.arm)
    if llm is None:
        with _load_lock:
            llm = _models[spec.arm] = _load(spec)
    return llm


def _load(spec: DenseArm) -> Any:
    import llama_cpp  # type: ignore

    kwargs: dict[str, Any] = {}
    if spec.last_token_pooling:
        kwargs["pooling_type"] = llama_cpp.LLAMA_POOLING_TYPE_LAST
    llm = llama_cpp.Llama(model_path=spec.model_path(), embedding=True, n_ctx=2048, n_batch=2048,
                          n_ubatch=2048, n_gpu_layers=-1, verbose=False, **kwargs)
    if spec.last_token_pooling:
        # Last-token pooling reads the hidden state of <|endoftext|>; llama.cpp does not append it.
        orig, eos = llm.tokenize, llm.token_eos()

        def tokenize(text: bytes, add_bos: bool = True, special: bool = False) -> list[int]:
            toks = orig(text, add_bos=False, special=True)
            return toks if toks and toks[-1] == eos else toks + [eos]

        llm.tokenize = tokenize
    return llm


def _embed(texts: list[str], spec: DenseArm = GEMMA, *, query: bool = False) -> list[list[float]]:
    """Embed one text per turn at the model, so a query waits for one document, never for a sync batch."""
    out: list[list[float]] = []
    for text in texts:
        with _gates[spec.arm].hold(query=query):
            out.append(list(_llama(spec).embed(text, normalize=True)))
    return out


# One prompt starts several recalls at once (facts, observations, facets) with the same text.
_query_cache: OrderedDict[tuple[str, str, str], list[float]] = OrderedDict()
_query_cache_lock = threading.Lock()


def encode_query(text: str, spec: DenseArm = GEMMA) -> list[float]:
    framed = spec.query_prefix + (text or "")[:MAX_CHARS]
    key = (spec.arm, spec.model_id(), framed)
    with _query_cache_lock:
        if key in _query_cache:
            _query_cache.move_to_end(key)
            return _query_cache[key]
    vec = _embed([framed], spec, query=True)[0]
    with _query_cache_lock:
        _query_cache[key] = vec
        while len(_query_cache) > QUERY_CACHE_SIZE:
            _query_cache.popitem(last=False)
    return vec


def encode_documents(texts: list[str], spec: DenseArm = GEMMA) -> list[list[float]]:
    return _embed([spec.doc_prefix + (t or "")[:MAX_CHARS] for t in texts], spec)


def vector_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in vec) + "]"


async def retrieve_dense_v2_sql(conn, query_text: str, bank_id: str, fact_types: list[str], limit: int,
                                **kwargs: Any) -> dict[str, list[RetrievalResult]]:
    """The EmbeddingGemma arm (kept for callers and tests that predate the third arm)."""
    return await retrieve_dense_sql(GEMMA, conn, query_text, bank_id, fact_types, limit, **kwargs)


async def retrieve_dense_sql(
    spec: DenseArm,
    conn,
    query_text: str,
    bank_id: str,
    fact_types: list[str],
    limit: int,
    tags: list[str] | None = None,
    tags_match: TagsMatch = "any",
    tag_groups: list[TagGroup] | None = None,
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    query_vector: list[float] | None = None,
) -> dict[str, list[RetrievalResult]]:
    """Per fact type, the ``limit`` hot units nearest to the query under ``spec``'s model."""
    result: dict[str, list[RetrievalResult]] = {ft: [] for ft in fact_types}
    if not fact_types or limit <= 0 or not (query_text or "").strip():
        return result
    if getattr(conn, "backend_type", "postgresql") != "postgresql":
        return result
    vec = query_vector if query_vector is not None else await asyncio.to_thread(encode_query, query_text, spec)

    # $1 bank, $2 query vector, $3 model, $4 limit, then tags / tag groups / window.
    tags_clause = build_tags_where_clause_simple(tags, 5, table_alias="u.", match=tags_match)
    groups_start = 5 + (1 if tags else 0)
    groups_clause, groups_params, _ = build_tag_groups_where_clause(tag_groups, groups_start, table_alias="u.")
    next_idx = groups_start + len(groups_params)
    window_clause = ""
    window_params: list[Any] = []
    if created_after is not None:
        window_params.append(created_after)
        window_clause += f" AND u.updated_at > ${next_idx}"
        next_idx += 1
    if created_before is not None:
        window_params.append(created_before)
        window_clause += f" AND u.updated_at < ${next_idx}"
        next_idx += 1
    from ..memories.lifecycle import lifecycle_clause

    window_clause += lifecycle_clause("u")
    cols = (
        "u.id, u.text, u.context, u.event_date, u.occurred_start, u.occurred_end, u.mentioned_at, "
        "u.fact_type, u.document_id, u.chunk_id, u.tags, u.metadata, u.proof_count"
    )
    arms = []
    for ft in fact_types:
        safe_ft = ft.replace("'", "")
        arms.append(
            f"""(SELECT {cols}, 1 - (v.embedding <=> $2::vector) AS dense_score
                 FROM {fq_table(spec.table)} v JOIN {fq_table("memory_units")} u ON u.id = v.unit_id
                 WHERE v.bank_id = $1 AND v.fact_type = '{safe_ft}' AND v.model = $3
                   AND u.bank_id = $1 AND u.fact_type = '{safe_ft}'
                   AND u.embedding IS NOT NULL
                   {tags_clause}
                   {groups_clause}
                   {window_clause}
                 ORDER BY v.embedding <=> $2::vector, u.id
                 LIMIT $4)"""
        )
    params: list[Any] = [bank_id, vector_literal(vec), spec.model_id(), arm_limit(limit)]
    if tags:
        params.append(tags)
    params.extend(groups_params)
    params.extend(window_params)
    ef = ef_search()
    if ef:
        async with conn.transaction():
            await conn.execute(f"SET LOCAL hnsw.ef_search = {ef}")
            rows = await conn.fetch(" UNION ALL ".join(arms), *params)
    else:
        rows = await conn.fetch(" UNION ALL ".join(arms), *params)
    for row in rows:
        data = dict(row)
        ft = data.get("fact_type")
        if ft in result:
            score = float(data.pop("dense_score"))
            item = RetrievalResult.from_db_row(data)
            setattr(item, spec.score_field, score)
            result[ft].append(item)
    return result


async def sync_once(pool, batch: int = SYNC_BATCH, max_batches: int | None = None,
                    spec: DenseArm = GEMMA) -> dict[str, int]:
    """Embed hot units that have no current row. Returns counts; never raises past a failed batch."""
    from ..db_utils import acquire_with_retry

    table = spec.table
    mid = spec.model_id()
    sha_sql = "left(encode(sha256(convert_to(u.text, 'UTF8')), 'hex'), 16)"
    done = failed = rounds = 0
    # Units moved to the warm tier since (their E5 vector left memory_units) drop out of this arm too;
    # the query already skips them, this only keeps the side table and its indexes small.
    async with acquire_with_retry(pool) as conn:
        status = await conn.execute(
            f"""DELETE FROM {fq_table(table)} v USING {fq_table("memory_units")} u
                WHERE u.id = v.unit_id AND u.embedding IS NULL"""
        )
    removed = int(str(status).split()[-1]) if str(status).startswith("DELETE") else 0
    while max_batches is None or rounds < max_batches:
        rounds += 1
        async with acquire_with_retry(pool) as conn:
            rows = await conn.fetch(
                f"""SELECT u.id, u.bank_id, u.fact_type, u.text
                    FROM {fq_table("memory_units")} u
                    LEFT JOIN {fq_table(table)} v ON v.unit_id = u.id
                    WHERE u.embedding IS NOT NULL
                      AND (v.unit_id IS NULL OR v.model <> $1 OR v.text_sha <> {sha_sql})
                    ORDER BY u.id
                    LIMIT $2""",
                mid,
                int(batch),
            )
        if not rows:
            break
        try:
            vecs = await asyncio.to_thread(encode_documents, [r["text"] or "" for r in rows], spec)
        except Exception:
            logger.warning("[%s] embedding batch failed", spec.arm, exc_info=True)
            failed += len(rows)
            break
        async with acquire_with_retry(pool) as conn:
            await conn.executemany(
                f"""INSERT INTO {fq_table(table)} (unit_id, bank_id, fact_type, model, text_sha, embedding, updated_at)
                    VALUES ($1, $2, $3, $4, $5, $6::vector, now())
                    ON CONFLICT (unit_id) DO UPDATE SET bank_id = EXCLUDED.bank_id, fact_type = EXCLUDED.fact_type,
                      model = EXCLUDED.model, text_sha = EXCLUDED.text_sha, embedding = EXCLUDED.embedding,
                      updated_at = now()""",
                [
                    (r["id"], r["bank_id"], r["fact_type"], mid, text_sha(r["text"]), vector_literal(v))
                    for r, v in zip(rows, vecs, strict=True)
                ],
            )
        done += len(rows)
        await asyncio.sleep(0)  # let requests in between batches
    return {"embedded": done, "failed": failed, "removed": removed}


async def sync_loop(pool, interval: float | None = None) -> None:
    """Keep every switched-on arm's side table current. Cancelled with the API."""
    every = interval or float(os.environ.get(ENV_SYNC_SECONDS) or 300)
    while True:
        for spec in enabled_arms():
            try:
                counts = await sync_once(pool, spec=spec)
                if counts["embedded"] or counts["failed"] or counts["removed"]:
                    logger.info("[%s] sync: %s", spec.arm, counts)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("[%s] sync round failed", spec.arm, exc_info=True)
        await asyncio.sleep(every)
