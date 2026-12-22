"""Literal source-span matching for provenance checks."""
from __future__ import annotations

import hashlib
import re
from typing import Any


_ROLE_SPAN = re.compile(
    r"\[role:\s*(user|assistant|tool|system|developer)\]\s*(.*?)\s*\[(?:user|assistant|tool|system|developer):end\]",
    re.I | re.S,
)


def literal_source_matches(
    text: str,
    *,
    terms: list[str],
    match: str,
    role: str,
    document_id: str,
    chunk_id: str,
) -> list[dict]:
    source = str(text or "")
    needles = [str(value).strip() for value in terms if str(value).strip()]
    if not source or not needles:
        return []
    spans = []
    for found in _ROLE_SPAN.finditer(source):
        spans.append((found.group(1).casefold(), found.start(2), found.end(2), found.group(2)))
    if role == "any":
        candidates = spans or [("unknown", 0, len(source), source)]
    else:
        candidates = [value for value in spans if value[0] == role]
    result = []
    for format_role, start, end, body in candidates:
        hits = [needle.casefold() in body.casefold() for needle in needles]
        if not (all(hits) if match == "all" else any(hits)):
            continue
        positions = [body.casefold().find(needle.casefold()) for needle in needles]
        positions = [value for value in positions if value >= 0]
        anchor = min(positions) if positions else 0
        local_start = max(0, anchor - 700)
        local_end = min(len(body), max(anchor + max(map(len, needles)) + 700, local_start + 1))
        result.append({
            "document_id": document_id,
            "chunk_id": chunk_id,
            "span_start": start + local_start,
            "span_end": start + local_end,
            "text": body[local_start:local_end],
            "format_role": format_role,
            "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
            "anchor_memory_id": None,
        })
    return result


_CJK2_INDEX = "idx_chunks_text_cjk2"
_CJK_PAIR = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]{2}")


async def cjk2_function(conn: Any, chunks_table: str) -> str | None:
    """Qualified name of the pair-splitting function when its index on ``chunks`` is usable."""
    return await conn.fetchval(
        """
        SELECT quote_ident(n.nspname) || '.' || quote_ident(p.proname)
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid AND c.relname = $2 AND i.indisvalid
        JOIN pg_depend d ON d.classid = 'pg_class'::regclass AND d.objid = c.oid
                        AND d.refclassid = 'pg_proc'::regclass
        JOIN pg_proc p ON p.oid = d.refobjid AND p.proname = 'hindsight_cjk_bigrams_v1'
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE i.indrelid = to_regclass($1)
        """,
        chunks_table,
        _CJK2_INDEX,
    )


def source_predicate(needles: list[str], match: str, params: list[Any], *, table: str, pair_fn: str | None) -> str:
    """SQL condition selecting chunks that contain the needles; appends its values to ``params``.

    ``params[0]`` must be the bank id. Terms of three or more characters use the trigram index,
    two-character CJK terms the pair index. The pair condition is only ever an extra AND next to
    the LIKE, so it can speed a search up but not change its result.
    """
    likes, pairs = [], []
    for needle in needles:
        folded = needle.casefold()
        params.append("%" + folded.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        likes.append(f"LOWER(chunk_text) LIKE ${len(params)} ESCAPE E'\\\\'")
        pairs.append(folded if pair_fn and _CJK_PAIR.fullmatch(folded) else None)

    def paired(index: int) -> str:
        params.append(pairs[index])
        return (f"to_tsvector('simple'::regconfig, {pair_fn}(chunk_text)) "
                f"@@ plainto_tsquery('simple'::regconfig, ${len(params)}) AND {likes[index]}")

    if match == "all":
        # One indexed term is enough. More pair conditions would be re-split per row, which costs
        # more than the scan they avoid.
        if any(pairs) and not any(len(needle) >= 3 for needle in needles):
            first = next(index for index, pair in enumerate(pairs) if pair)
            likes[first] = paired(first)
        return " AND ".join(likes)
    if any(pairs) and all(pair or len(needle) >= 3 for pair, needle in zip(pairs, needles)):
        # One index lookup per term, merged. As a plain OR, PostgreSQL re-splits every matching row.
        return "chunk_id IN (" + " UNION ".join(
            f"SELECT chunk_id FROM {table} WHERE bank_id = $1 AND {paired(i) if pairs[i] else likes[i]}"
            for i in range(len(needles))) + ")"
    return " OR ".join(likes)
