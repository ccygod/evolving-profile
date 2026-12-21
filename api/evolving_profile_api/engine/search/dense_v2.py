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
  (the API is one long-lived process; ~330 MB), serialised by a lock (a llama context is not
  thread-safe). EmbeddingGemma's prompt format is fixed: ``task: search result | query: …`` for
  queries, ``title: none | text: …`` for documents.
* ``retrieve_dense_v2_sql`` — exact cosine scan of the side table ``memory_unit_dense_v2`` joined
  to ``memory_units``, per fact type, under the same visibility filters as the E5 arm (bank, hot
  tier, tags, tag groups, update window, lifecycle view). Scores go to ``similarity_v2``, never to
  ``similarity``: nothing downstream may compare them with E5 cosines.
* ``sync_once`` / ``sync_loop`` — keep the side table current: embed hot units with no row, with a
  row from another model, or whose text changed since (``text_sha``). Runs inside the API on a
  timer while the switch is on; a failure only delays the next round.

Switch: ``EVOLVING_PROFILE_API_RECALL_DENSE_V2`` (default off). Off = the arm never runs and the
side table is ignored. Model file: ``EVOLVING_PROFILE_API_RECALL_DENSE_V2_MODEL_PATH``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from ..memory_engine import fq_table
from .tags import TagGroup, TagsMatch, build_tag_groups_where_clause, build_tags_where_clause_simple
from .types import RetrievalResult

logger = logging.getLogger(__name__)

ENV_SWITCH = "EVOLVING_PROFILE_API_RECALL_DENSE_V2"
ENV_MODEL_PATH = "EVOLVING_PROFILE_API_RECALL_DENSE_V2_MODEL_PATH"
ENV_SYNC_SECONDS = "EVOLVING_PROFILE_API_RECALL_DENSE_V2_SYNC_SECONDS"
DEFAULT_MODEL_PATH = "~/.evolving-profile/models/embeddinggemma-300M-Q8_0.gguf"
TABLE = "memory_unit_dense_v2"
DIMENSIONS = 768
MAX_CHARS = 1500  # same cut as the knowledge plane's GGUF encoder; ~512 tokens of Chinese text
QUERY_PREFIX = "task: search result | query: "
DOC_PREFIX = "title: none | text: "
SYNC_BATCH = 64


def enabled() -> bool:
    return os.environ.get(ENV_SWITCH, "").strip().lower() in ("1", "true", "yes", "on")


def model_path() -> str:
    return str(Path(os.environ.get(ENV_MODEL_PATH) or DEFAULT_MODEL_PATH).expanduser())


def model_id() -> str:
    """What the stored vectors were made with; rows from another model are re-embedded."""
    return "gguf:" + Path(model_path()).name


def text_sha(text: str | None) -> str:
    """Must equal the SQL ``left(encode(sha256(convert_to(text,'UTF8')),'hex'),16)`` used by the sync."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


_lock = threading.Lock()
_model: Any = None


def _llama() -> Any:
    global _model
    if _model is None:
        from llama_cpp import Llama  # type: ignore

        _model = Llama(model_path=model_path(), embedding=True, n_ctx=2048, n_batch=2048, n_ubatch=2048,
                       n_gpu_layers=-1, verbose=False)
    return _model


def _embed(texts: list[str]) -> list[list[float]]:
    with _lock:
        llm = _llama()
        return [list(llm.embed(t, normalize=True)) for t in texts]


def encode_query(text: str) -> list[float]:
    return _embed([QUERY_PREFIX + (text or "")[:MAX_CHARS]])[0]


def encode_documents(texts: list[str]) -> list[list[float]]:
    return _embed([DOC_PREFIX + (t or "")[:MAX_CHARS] for t in texts])


def vector_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in vec) + "]"


async def retrieve_dense_v2_sql(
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
    """Per fact type, the ``limit`` hot units nearest to the query under EmbeddingGemma."""
    result: dict[str, list[RetrievalResult]] = {ft: [] for ft in fact_types}
    if not fact_types or limit <= 0 or not (query_text or "").strip():
        return result
    if getattr(conn, "backend_type", "postgresql") != "postgresql":
        return result
    vec = query_vector if query_vector is not None else await asyncio.to_thread(encode_query, query_text)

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
            f"""(SELECT {cols}, 1 - (v.embedding <=> $2::vector) AS similarity_v2
                 FROM {fq_table(TABLE)} v JOIN {fq_table("memory_units")} u ON u.id = v.unit_id
                 WHERE v.bank_id = $1 AND v.fact_type = '{safe_ft}' AND v.model = $3
                   AND u.bank_id = $1 AND u.fact_type = '{safe_ft}'
                   AND u.embedding IS NOT NULL
                   {tags_clause}
                   {groups_clause}
                   {window_clause}
                 ORDER BY v.embedding <=> $2::vector, u.id
                 LIMIT $4)"""
        )
    params: list[Any] = [bank_id, vector_literal(vec), model_id(), int(limit)]
    if tags:
        params.append(tags)
    params.extend(groups_params)
    params.extend(window_params)
    rows = await conn.fetch(" UNION ALL ".join(arms), *params)
    for row in rows:
        data = dict(row)
        ft = data.get("fact_type")
        if ft in result:
            item = RetrievalResult.from_db_row(data)
            item.similarity_v2 = float(data["similarity_v2"])
            result[ft].append(item)
    return result


async def sync_once(pool, batch: int = SYNC_BATCH, max_batches: int | None = None) -> dict[str, int]:
    """Embed hot units that have no current row. Returns counts; never raises past a failed batch."""
    from ..db_utils import acquire_with_retry

    sha_sql = "left(encode(sha256(convert_to(u.text, 'UTF8')), 'hex'), 16)"
    done = failed = rounds = 0
    # Units moved to the warm tier since (their E5 vector left memory_units) drop out of this arm too;
    # the query already skips them, this only keeps the side table and its indexes small.
    async with acquire_with_retry(pool) as conn:
        status = await conn.execute(
            f"""DELETE FROM {fq_table(TABLE)} v USING {fq_table("memory_units")} u
                WHERE u.id = v.unit_id AND u.embedding IS NULL"""
        )
    removed = int(str(status).split()[-1]) if str(status).startswith("DELETE") else 0
    while max_batches is None or rounds < max_batches:
        rounds += 1
        async with acquire_with_retry(pool) as conn:
            rows = await conn.fetch(
                f"""SELECT u.id, u.bank_id, u.fact_type, u.text
                    FROM {fq_table("memory_units")} u
                    LEFT JOIN {fq_table(TABLE)} v ON v.unit_id = u.id
                    WHERE u.embedding IS NOT NULL
                      AND (v.unit_id IS NULL OR v.model <> $1 OR v.text_sha <> {sha_sql})
                    ORDER BY u.id
                    LIMIT $2""",
                model_id(),
                int(batch),
            )
        if not rows:
            break
        try:
            vecs = await asyncio.to_thread(encode_documents, [r["text"] or "" for r in rows])
        except Exception:
            logger.warning("[dense_v2] embedding batch failed", exc_info=True)
            failed += len(rows)
            break
        async with acquire_with_retry(pool) as conn:
            await conn.executemany(
                f"""INSERT INTO {fq_table(TABLE)} (unit_id, bank_id, fact_type, model, text_sha, embedding, updated_at)
                    VALUES ($1, $2, $3, $4, $5, $6::vector, now())
                    ON CONFLICT (unit_id) DO UPDATE SET bank_id = EXCLUDED.bank_id, fact_type = EXCLUDED.fact_type,
                      model = EXCLUDED.model, text_sha = EXCLUDED.text_sha, embedding = EXCLUDED.embedding,
                      updated_at = now()""",
                [
                    (r["id"], r["bank_id"], r["fact_type"], model_id(), text_sha(r["text"]), vector_literal(v))
                    for r, v in zip(rows, vecs, strict=True)
                ],
            )
        done += len(rows)
        await asyncio.sleep(0)  # let requests in between batches
    return {"embedded": done, "failed": failed, "removed": removed}


async def sync_loop(pool, interval: float | None = None) -> None:
    """Keep the side table current while the switch is on. Cancelled with the API."""
    every = interval or float(os.environ.get(ENV_SYNC_SECONDS) or 300)
    while True:
        if enabled():
            try:
                counts = await sync_once(pool)
                if counts["embedded"] or counts["failed"] or counts["removed"]:
                    logger.info("[dense_v2] sync: %s", counts)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("[dense_v2] sync round failed", exc_info=True)
        await asyncio.sleep(every)
