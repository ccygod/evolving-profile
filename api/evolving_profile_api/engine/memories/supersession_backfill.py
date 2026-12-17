"""Backlog backfill for the supersession chain (EP 7.0 M2, E3 + E2 stock mapping).

Three jobs, all dry-run by default:

(a) **exact duplicates** — live raw facts with byte-identical text (after trim) and fact type.
    One keeper per group (highest source authority, then earliest known); the rest are marked
    superseded by it with ``supersession_scope = 'duplicate'``. proof_count on the keeper:
    re-imports from the same provenance are not new evidence (``max``); copies from different
    sessions are independent mentions (``sum``).
(b) **value-conflict candidates** — the deterministic pre-screen of :mod:`.supersession_rules`
    run bank-wide: for each (non-hub subject entity, attribute) the claims ordered by when they
    were known; consecutive differing values form a candidate pair. Only the list is produced;
    the verdict needs a model. ``apply_decisions`` writes verdicts produced elsewhere.
(c) **source authority** — counts of the E2 mapping (prefix/metadata, no model). Writing the
    level into metadata is optional: the read path computes it for rows without one.

``--apply`` works in batches, each with its own batch id written into the rows it touches,
checkpoints after each batch (resume), and is undone per batch by
:func:`.supersession_store.rollback_batch`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .exact_dedup import provenance
from .source_authority import AUTHORITY_RANK, classify_source_authority
from .supersession_rules import (
    ATTRIBUTE_SLOTS,
    attribute_keyword_regex,
    effective_known_at,
    extract_claims,
    is_generic_subject,
    roles_incompatible,
    values_differ,
)
from .supersession_store import SCOPE_DUPLICATE, apply_supersession, mark_dependents_for_review, new_batch_id

logger = logging.getLogger(__name__)

PROMPT_OVERHEAD_TOKENS = 330  # adjudication template, measured on the prompt text
OUTPUT_TOKENS = 60


def _meta(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def estimate_tokens(text: str) -> int:
    """Rough token count: CJK ~1 token/char, other text ~1 token/4 chars."""
    cjk = sum(1 for ch in text if "㐀" <= ch <= "鿿")
    return cjk + (len(text) - cjk) // 4


def _brief(text: str, n: int = 40) -> str:
    t = " ".join(str(text or "").split())
    for prefix, tag in (("Assistant statement (not user-confirmed)", "[助手]"), ("Source repetition (not new user testimony)", "[转述]")):
        if t.startswith(prefix):
            t = tag + t[len(prefix) :].lstrip(" :：")
    return t if len(t) <= n else t[: n - 1] + "…"


# --------------------------------------------------------------------------- (a) duplicates


@dataclass
class DuplicateGroup:
    key: str
    fact_type: str
    keeper: str
    others: list[str]
    merge_modes: dict[str, str]
    brief: str
    #: A2: copy id -> when it restated the keeper (later, another session, same authority). The
    #: keeper records the latest as ``ep_last_affirmed_at``; value ordering uses it.
    affirmed: dict[str, Any] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)


def _known(row: dict[str, Any]):
    return row["mentioned_at"] or row["created_at"]


def plan_duplicate_group(rows: list[dict[str, Any]], key: str | None = None) -> DuplicateGroup:
    """Choose a keeper and the proof-merge mode for each copy (pure).

    The keeper stays the most authoritative, then earliest copy (first mention). Review A2
    (2026-12-17): hiding the later copies used to make the value look as old as its FIRST
    mention, so "45 -> 50 -> back to 45" was adjudicated as 45 superseded by 50. A later copy
    from another session with the keeper's authority is a re-affirmation: it is recorded on the
    keeper (``affirmed``), and value ordering reads the latest affirmation.

    Proof merge: copies are clustered by overlapping provenance; the first copy of a cluster the
    keeper does not already cover adds (``sum``), the others keep the max (``max``).
    ``key`` is the group key from the database query (see :func:`load_duplicate_groups`).
    """

    def level(row: dict[str, Any]) -> str:
        return classify_source_authority(row["text"], _meta(row["metadata"]), row["fact_type"])[0]

    def rank(row: dict[str, Any]):
        return (-AUTHORITY_RANK.get(level(row), 0), _known(row), str(row["id"]))

    ordered = sorted(rows, key=rank)
    keeper = ordered[0]
    keeper_level = level(keeper)
    covered = [provenance(keeper["metadata"], keeper.get("document_id"))]
    modes: dict[str, str] = {}
    affirmed: dict[str, Any] = {}
    for row in ordered[1:]:
        prov = provenance(row["metadata"], row.get("document_id"))
        same = any(prov.overlaps(p) for p in covered)
        modes[str(row["id"])] = "max" if same else "sum"
        covered.append(prov)
        if not same and level(row) == keeper_level:
            known, kept = _known(row), _known(keeper)
            if known is not None and (kept is None or known > kept):
                affirmed[str(row["id"])] = known
    text = str(keeper["text"] or "").strip()
    tags = sorted(str(t) for t in (keeper.get("tags") or []))
    if key is None:  # pure callers: the same digest the database computes for untagged rows
        key = hashlib.md5(str(keeper["text"] or "").strip(" ").encode("utf-8")).hexdigest() + ":" + keeper["fact_type"]
    return DuplicateGroup(
        key=key,
        fact_type=keeper["fact_type"],
        keeper=str(keeper["id"]),
        others=[str(r["id"]) for r in ordered[1:]],
        merge_modes=modes,
        brief=_brief(text),
        affirmed=affirmed,
        tags=tags,
    )


#: Sorted tag set of a row, as SQL (A2: copies in different tag scopes are not one memory).
_TAG_KEY_SQL = "COALESCE(ARRAY(SELECT unnest({a}tags) ORDER BY 1), '{{}}'::varchar[])"


async def load_duplicate_groups(conn, fq_table, bank_id: str) -> list[DuplicateGroup]:
    """Live raw facts with identical (trimmed) text, fact type AND tag set.

    The group key is computed in the database (C5): ``md5(btrim(text))`` plus the fact type, plus
    a tag digest when the row has tags. Resume (``Checkpoint.last_key``) compares these keys, so
    they must not be recomputed with Python's ``strip()``, which trims more than ``btrim``.
    """
    tk_mu = _TAG_KEY_SQL.format(a="mu.")
    tk = _TAG_KEY_SQL.format(a="")
    rows = await conn.fetch(
        f"""
        WITH d AS (
            SELECT bank_id, fact_type, btrim(text) AS t, {tk} AS tk
            FROM {fq_table("memory_units")}
            WHERE bank_id = $1 AND fact_type IN ('world', 'experience') AND superseded_by_id IS NULL
            GROUP BY 1, 2, 3, 4 HAVING count(*) > 1
        )
        SELECT mu.id, mu.text, mu.fact_type, mu.metadata, mu.document_id, mu.mentioned_at, mu.created_at,
               mu.proof_count, mu.tags,
               md5(d.t) || ':' || mu.fact_type
                 || CASE WHEN cardinality(d.tk) > 0 THEN ':' || left(md5(array_to_string(d.tk, chr(31))), 12) ELSE '' END AS gkey
        FROM d JOIN {fq_table("memory_units")} mu
          ON mu.bank_id = d.bank_id AND mu.fact_type = d.fact_type AND btrim(mu.text) = d.t AND {tk_mu} = d.tk
        WHERE mu.superseded_by_id IS NULL
        """,
        bank_id,
    )
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        groups[r["gkey"]].append(dict(r))
    return [plan_duplicate_group(g, key=k) for k, g in sorted(groups.items())]


# --------------------------------------------------------------------------- (b) value pairs


@dataclass
class ValuePair:
    old_id: str
    new_id: str
    subject: str
    attribute: str
    old_value: str
    new_value: str
    old_authority: str
    new_authority: str
    est_tokens: int
    old_brief: str
    new_brief: str


async def load_value_candidates(
    conn,
    fq_table,
    bank_id: str,
    hub_mentions: int = 1000,
    *,
    attributes: list[str] | None = None,
    role_screen: bool = True,
    drops: dict[str, int] | None = None,
) -> list[ValuePair]:
    """Bank-wide candidate pairs. ``role_screen=False`` reproduces the pre-2026-12-17 list
    (no generic-subject exclusion, no role screen), for before/after counts."""
    drops = drops if drops is not None else {}
    wanted = [a for a in (attributes or list(ATTRIBUTE_SLOTS)) if a in ATTRIBUTE_SLOTS]
    rows = await conn.fetch(
        f"""
        SELECT mu.id, mu.text, mu.fact_type, mu.metadata, mu.mentioned_at, mu.created_at,
               e.id AS entity_id, e.canonical_name
        FROM {fq_table("memory_units")} mu
        JOIN {fq_table("unit_entities")} ue ON ue.unit_id = mu.id
        JOIN {fq_table("entities")} e ON e.id = ue.entity_id AND e.mention_count <= $2
        WHERE mu.bank_id = $1 AND mu.fact_type IN ('world', 'experience')
          AND mu.superseded_by_id IS NULL
          AND mu.text ~* $3
        """,
        bank_id,
        hub_mentions,
        attribute_keyword_regex(wanted),
    )
    claims_cache: dict[str, dict[str, Any]] = {}
    groups: dict[tuple[str, str], list[tuple[Any, dict[str, Any], Any]]] = defaultdict(list)
    names: dict[str, str] = {}
    generic_skipped: set[str] = set()
    for r in rows:
        uid = str(r["id"])
        if role_screen and is_generic_subject(r["canonical_name"]):
            generic_skipped.add(str(r["entity_id"]))
            continue
        if uid not in claims_cache:
            claims_cache[uid] = {c.attribute: c for c in extract_claims(r["text"])}
        names[str(r["entity_id"])] = r["canonical_name"]
        for attribute, claim in claims_cache[uid].items():
            if attribute not in wanted:
                continue
            # A2: a duplicate keeper counts as stated when it was last re-affirmed.
            when = effective_known_at(r["mentioned_at"], r["created_at"], _meta(r["metadata"]))
            groups[(str(r["entity_id"]), attribute)].append((when, dict(r), claim))
    seen: set[tuple[str, str]] = set()
    pairs: list[ValuePair] = []
    for (entity_id, attribute), items in sorted(groups.items()):
        items.sort(key=lambda it: (it[0], str(it[1]["id"])))
        for j in range(1, len(items)):
            _t_new, new, c_new = items[j]
            # The predecessor is the latest earlier claim of a compatible role (without the
            # role screen: simply the previous claim). A rate between two totals must not hide
            # the total -> total change.
            prev = None
            for i in range(j - 1, -1, -1):
                why = roles_incompatible(items[i][2], c_new) if role_screen else None
                if why is None:
                    prev = items[i]
                    break
                if i == j - 1:
                    drops[why] = drops.get(why, 0) + 1
            if prev is None:
                continue
            _t_old, old, c_old = prev
            if old["id"] == new["id"] or str(old["text"]).strip() == str(new["text"]).strip():
                continue
            if not values_differ(c_old.kind, c_old.value, c_new.value):
                continue
            key = (str(old["id"]), str(new["id"]))
            if key in seen:
                continue
            seen.add(key)
            a_old, _ = classify_source_authority(old["text"], _meta(old["metadata"]), old["fact_type"])
            a_new, _ = classify_source_authority(new["text"], _meta(new["metadata"]), new["fact_type"])
            pairs.append(
                ValuePair(
                    old_id=key[0],
                    new_id=key[1],
                    subject=names.get(entity_id, entity_id),
                    attribute=attribute,
                    old_value=c_old.raw,
                    new_value=c_new.raw,
                    old_authority=a_old,
                    new_authority=a_new,
                    est_tokens=PROMPT_OVERHEAD_TOKENS
                    + estimate_tokens(str(old["text"])[:1200])
                    + estimate_tokens(str(new["text"])[:1200])
                    + OUTPUT_TOKENS,
                    old_brief=_brief(old["text"]),
                    new_brief=_brief(new["text"]),
                )
            )
    if generic_skipped:
        drops["generic_subject_entities"] = len(generic_skipped)
    return pairs


# --------------------------------------------------------------------------- (c) authority


async def authority_distribution(conn, fq_table, bank_id: str) -> dict[str, dict[str, int]]:
    rows = await conn.fetch(
        f"SELECT text, fact_type, metadata FROM {fq_table('memory_units')} WHERE bank_id = $1",
        bank_id,
    )
    levels: dict[str, int] = defaultdict(int)
    bases: dict[str, int] = defaultdict(int)
    for r in rows:
        level, basis = classify_source_authority(r["text"], _meta(r["metadata"]), r["fact_type"])
        levels[level] += 1
        bases[basis] += 1
    return {"levels": dict(levels), "bases": dict(bases)}


# --------------------------------------------------------------------------- apply (batched)


@dataclass
class Checkpoint:
    phase: str = "duplicates"
    last_key: str = ""
    batches: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path | None) -> "Checkpoint":
        if path is None or not path.exists():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(**data)

    def save(self, path: Path | None) -> None:
        if path is None:
            return
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)


async def apply_duplicate_groups(
    pool: Any,
    fq_table,
    *,
    bank_id: str,
    groups: list[DuplicateGroup],
    batch_size: int,
    max_batches: int | None,
    checkpoint: Checkpoint,
    checkpoint_path: Path | None,
    journal: Callable[[dict[str, Any]], None],
) -> Checkpoint:
    """Write (a) in batches of ``batch_size`` groups, one transaction and one batch id each."""
    todo = [g for g in groups if g.key > checkpoint.last_key]
    done_batches = 0
    for start in range(0, len(todo), batch_size):
        if max_batches is not None and done_batches >= max_batches:
            break
        chunk = todo[start : start + batch_size]
        batch_id = new_batch_id("backfill-dup")
        applied = 0
        reviews = 0
        async with pool.acquire() as conn:
            async with conn.transaction():
                for g in chunk:
                    for other in g.others:
                        res = await apply_supersession(
                            conn,
                            fq_table,
                            bank_id=bank_id,
                            old_id=other,
                            new_id=g.keeper,
                            new_known_at=None,
                            reason="exact duplicate of keeper",
                            basis=f"text identical (md5 {g.key[:12]}), keeper={g.keeper}",
                            decided_by="rule:exact_duplicate",
                            batch_id=batch_id,
                            scope=SCOPE_DUPLICATE,
                            merge_proof=g.merge_modes.get(other, "max"),
                            affirmed_at=g.affirmed.get(other),
                        )
                        if res.applied:
                            applied += 1
                            journal({"batch_id": batch_id, "op": "supersede_duplicate", "old": other, "new": g.keeper})
                    reviews += len(
                        await mark_dependents_for_review(
                            conn, fq_table, bank_id=bank_id, superseded_ids=g.others, batch_id=batch_id
                        )
                    )
        checkpoint.last_key = chunk[-1].key
        checkpoint.batches.append({"batch_id": batch_id, "groups": len(chunk), "superseded": applied, "reviews": reviews})
        checkpoint.save(checkpoint_path)
        journal({"batch_id": batch_id, "op": "batch_done", "groups": len(chunk), "superseded": applied, "reviews": reviews})
        logger.info("[BACKFILL] batch %s: %d groups, %d superseded, %d reviews", batch_id, len(chunk), applied, reviews)
        done_batches += 1
    return checkpoint


async def apply_decisions(
    pool: Any,
    fq_table,
    *,
    bank_id: str,
    decisions: list[dict[str, Any]],
    pairs_by_key: dict[tuple[str, str], ValuePair],
    journal: Callable[[dict[str, Any]], None],
) -> dict[str, int]:
    """Write (b) verdicts produced elsewhere (``{"old","new","verdict","reason"}`` per line).

    Every verdict goes through the backlog protections
    (:func:`.supersession_adjudicate.backlog_guard`, B6) and then
    :func:`.supersession_rules.decide` (authority + recency + coverage gate), with the full row
    texts. Pairs not present in the current candidate list are refused.
    """
    from .supersession_adjudicate import backlog_guard
    from .supersession_pass import PassStats, record_decision, row_to_memory
    from .supersession_rules import CandidatePair

    stats = PassStats(batch_id=new_batch_id("backfill-value"))
    refused = 0
    async with pool.acquire() as conn:
        async with conn.transaction():
            for d in decisions:
                vp = pairs_by_key.get((str(d.get("old")), str(d.get("new"))))
                if vp is None:
                    refused += 1
                    continue
                rows = await conn.fetch(
                    f"SELECT id, text, fact_type, metadata, mentioned_at, created_at, occurred_start "
                    f"FROM {fq_table('memory_units')} WHERE bank_id = $1 AND id = ANY($2::uuid[])",
                    bank_id,
                    [uuid.UUID(vp.old_id), uuid.UUID(vp.new_id)],
                )
                found = {str(r["id"]): row_to_memory(r) for r in rows}
                if vp.old_id not in found or vp.new_id not in found:
                    refused += 1
                    continue
                pair = CandidatePair(
                    old=found[vp.old_id],
                    new=found[vp.new_id],
                    attribute=vp.attribute,
                    old_value=vp.old_value,
                    new_value=vp.new_value,
                    shared_subjects=[vp.subject],
                )
                verdict, reason = backlog_guard(
                    pair, vp.attribute, vp.old_value, vp.new_value, str(d.get("verdict") or ""), str(d.get("reason") or "")
                )
                action = await record_decision(
                    conn,
                    fq_table,
                    bank_id=bank_id,
                    pair=pair,
                    verdict=verdict,
                    model_reason=reason,
                    decided_by=str(d.get("decided_by") or "external_adjudication"),
                    batch_id=stats.batch_id,
                    stats=stats,
                )
                journal({"batch_id": stats.batch_id, "op": f"value_{action}", "old": vp.old_id, "new": vp.new_id})
    return {
        "batch_id": stats.batch_id,
        "superseded": stats.superseded,
        "conflicts": stats.conflicts,
        "coexist": stats.coexist,
        "reviews": stats.reviews_marked,
        "refused": refused,
    }


def summarize_pairs(pairs: list[ValuePair]) -> dict[str, Any]:
    by_attr: dict[str, int] = defaultdict(int)
    gated = 0
    for p in pairs:
        by_attr[p.attribute] += 1
        if AUTHORITY_RANK.get(p.new_authority, 0) < AUTHORITY_RANK.get(p.old_authority, 0):
            gated += 1
    total_tokens = sum(p.est_tokens for p in pairs)
    return {
        "pairs": len(pairs),
        "by_attribute": dict(by_attr),
        "authority_capped_to_conflict": gated,
        "model_calls": len(pairs),
        "est_input_output_tokens": total_tokens,
        "attributes": list(ATTRIBUTE_SLOTS),
    }
