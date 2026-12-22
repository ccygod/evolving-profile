#!/usr/bin/env python3
"""Mark memories whose source is a host-generated compaction summary (EP 7.0). Dry-run by default.

Background: after a context compaction the desktop host writes a "This session is being continued
from a previous conversation ..." recap. The old converter stored it as a user message, so memories
extracted from it are second-hand recaps written by a model, filed as first-hand session facts. The
converter is fixed (new retains no longer carry the block); this tool marks the memories already in
the bank. It never deletes, supersedes, rewrites ``text`` or touches vectors. What it writes, on
``memory_units.metadata`` only (``updated_at`` is left alone):

  ep_host_generated_source = "true"            the mark
  ep_host_generated_batch  = <batch id>        which run wrote it (rollback is keyed on this)
  ep_host_generated_kind   = --kind: "compact_summary" (default) | "host_envelope" | "bridge_assistant"
  ep_host_generated_basis  = "list" | "quote_trace" | "list+quote_trace"
  ep_source_authority      = "assistant_unconfirmed"  written when the unit's current level has that
                             rank or a higher one and the stored value is not already it
  ep_source_authority_basis= "host_generated_source" (bridge tiers: "bridge_no_user_block" / "text_prefix")  (a unit ranked LOWER, e.g. system_inferred, is never
                                                       raised; it only gets the mark. Equal-rank levels such
                                                       as a derived external_text are stored as
                                                       assistant_unconfirmed so the read path can show the label:
                                                       readers look at the STORED key only)
  ep_host_generated_prior  = the previous values of the two authority keys (copy of the manifest)

Selections (--selection):
  list   (default) the unit list produced by the quantification (ids only, no text)
  trace  re-convert the original sessions with the repaired converter; a unit counts when its evidence
         quote (metadata.source_quote) is found in the compaction-summary text of its session and NOT in
         the conversation text left after the summaries are removed. Deterministic, read-only.
         Documents whose session file is not on disk are counted and skipped.
  union  both (--drop-contradicted additionally removes listed units whose quote the trace found in the
         conversation: the list's heuristic guess is then contradicted by direct evidence)

  bridge_role  units that a ledger bridge (antigravity, doubao) filed without a role. Tier a: the document has
         assistant blocks and no user block (always selected). Tier b (--include-voice-prefix): the document has a
         user block but the unit's text opens "助手 / 智能体 / Assistant". Tier c: the rest of mixed documents,
         never touched. The report gives each tier's count, how many the read path already judges as an assistant's
         own statement (so marking only stores the value), and sample unit ids (no text).

         --bridge-source NAME (repeatable) looks at documents of exactly these sources instead of every "*-ledger-bridge",
         e.g. workbuddy-session-bridge, whose units also carry no role. --include-user-only additionally files the units
         of documents that hold user blocks and no assistant block as the user's (ep_source_authority "user_confirmed",
         the level the reader gives a bare source_role=user); they get no ep_host_generated_source mark. Left alone there:
         documents where a user block opens with host text, and units that open in an assistant's voice.

The summary rule mirrors the converter (``claude-code/desktop_rollout.py``): a message is a compaction summary
when it carries ``isCompactSummary: true``; an explicit false denies it; without the field the usual opening
sentence counts only right after a ``compact_boundary`` record. ``check_converter`` refuses a converter that has
drifted from that, and the trace reports ``summary_rule.parity_mismatch_files`` (files where the mirrored rule and
the converter's own count disagree).

Usage::

    # report only (read-only session): what would change, authority migration counts
    python tools/mark_host_generated_sources.py --list units.json [--selection trace --session-root DIR]

    # write (single transaction per batch, resumable by re-running the same command)
    python tools/mark_host_generated_sources.py --list units.json --apply --expect-db NAME --manifest m.jsonl

    # undo, field by field, from the manifest (add --apply to write; without it, a dry check)
    python tools/mark_host_generated_sources.py --rollback m.jsonl --expect-db NAME [--apply]

    # which units of an earlier batch would today's rule not pick? (read-only) -> ids file -> partial undo
    python tools/mark_host_generated_sources.py --list units.json --selection union --drop-contradicted \\
        --compare-manifest m.jsonl --revoke-out revoke.txt
    python tools/mark_host_generated_sources.py --rollback m.jsonl --only-units revoke.txt --expect-db NAME [--apply]

    # bridge units without a role
    python tools/mark_host_generated_sources.py --selection bridge_role [--include-voice-prefix]
    python tools/mark_host_generated_sources.py --selection bridge_role --bridge-source workbuddy-session-bridge \\
        --include-voice-prefix --include-user-only

The database URL comes from ``--dsn`` or ``EVOLVING_PROFILE_API_DATABASE_URL``. Every unit is
re-checked right before it is written: it must still exist and still belong to the listed document.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncpg  # noqa: E402

from evolving_profile_api.engine.memories.source_authority import (  # noqa: E402
    ASSISTANT_UNCONFIRMED,
    AUTHORITY_RANK,
    META_SOURCE_AUTHORITY,
    META_SOURCE_AUTHORITY_BASIS,
    USER_CONFIRMED,
    classify_source_authority,
)

COMPACT_SUMMARY_PREFIX = "This session is being continued from a previous conversation"
META_MARK = "ep_host_generated_source"
META_BATCH = "ep_host_generated_batch"
META_KIND = "ep_host_generated_kind"
META_BASIS = "ep_host_generated_basis"
META_PRIOR = "ep_host_generated_prior"
KIND = "compact_summary"  # default kind; see KINDS
AUTHORITY_BASIS_VALUE = "host_generated_source"  # default authority basis; see KIND_AUTHORITY_BASIS
#: What a mark means. The kind is written to ``ep_host_generated_kind`` so a reader can tell the sources apart.
KINDS = ("compact_summary", "host_envelope", "bridge_assistant")
#: ``ep_source_authority_basis`` written with the kind (a candidate may carry its own, e.g. a bridge tier).
KIND_AUTHORITY_BASIS = {
    "compact_summary": "host_generated_source",
    "host_envelope": "host_generated_source",
    "bridge_assistant": "bridge_assistant",
}
SELECTIONS = ("list", "trace", "union", "bridge_role")
BRIDGE_SOURCE_LIKE = "%-ledger-bridge"
BRIDGE_USER_BLOCK = re.compile(r"^\[role:\s*user", re.M)
BRIDGE_ASSISTANT_BLOCK = re.compile(r"^\[role:\s*assistant", re.M)
#: A "user" block that opens with text the host wrote (recaps, notices, injected context): not evidence of the user.
BRIDGE_HOST_TEXT = re.compile(
    r"^\[role:\s*user[^\]\n]*\]\s*(?:<(?:cb_summary|conversation_history_summary|task-notification|teammate-message|agent-message|"
    r"system-reminder|relevant_memories|ep_|evolving_profile)|This session is being continued from a previous conversation)", re.M | re.I)
#: Text opens in an assistant's voice (tier b of the bridge selection). Same words as the estimate behind the
#: tier; ``source_authority`` reads only the first two at read time (not the agent word).
BRIDGE_VOICE_PREFIX = re.compile(r"^\s*(?:助手|智能体|assistant\b)", re.I)
WRITTEN_KEYS = (META_MARK, META_BATCH, META_KIND, META_BASIS, META_PRIOR, META_SOURCE_AUTHORITY, META_SOURCE_AUTHORITY_BASIS)
REPO_ROOT = Path(__file__).resolve().parents[2]
STATE = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")


# ------------------------------------------------------------------ pure helpers

def meta_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value:
        try:
            loaded = json.loads(value)
        except ValueError:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def norm(text: Any) -> str:
    """Whitespace-free form used to compare quotes with message text."""
    return re.sub(r"\s+", "", str(text or ""))


def default_batch_id(unit_ids: list[str], selection: str, kind: str = KIND) -> str:
    # the kind joins the hash only when it is not the default, so batch ids of earlier runs stay reproducible
    tail = "" if kind == KIND else "|" + kind
    digest = hashlib.sha256(("\n".join(sorted(unit_ids)) + "|" + selection + tail).encode()).hexdigest()[:10]
    return f"hgs-{selection}-{digest}"


def plan_user_patch(row: dict, batch_id: str, basis: str) -> tuple[dict, dict]:
    """``(patch, prior)`` for a unit whose document holds only the user's words. Not a host-generated mark."""
    meta = meta_dict(row["metadata"])
    patch = {META_BATCH: batch_id, META_KIND: "bridge_user", META_BASIS: basis, META_SOURCE_AUTHORITY: USER_CONFIRMED,
             META_SOURCE_AUTHORITY_BASIS: "bridge_user_only_document",
             META_PRIOR: {k: meta.get(k) for k in (META_SOURCE_AUTHORITY, META_SOURCE_AUTHORITY_BASIS)}}
    return patch, {k: {"present": k in meta, "value": meta.get(k)} for k in WRITTEN_KEYS}


def plan_candidate(row: dict, batch_id: str, cand: dict, kind: str) -> tuple[dict, dict]:
    if cand.get("kind") == "bridge_user":
        return plan_user_patch(row, batch_id, cand["basis"])
    return plan_patch(row, batch_id, cand["basis"], kind, cand.get("authority_basis"))


def plan_patch(row: dict, batch_id: str, basis: str, kind: str = KIND, authority_basis: str | None = None) -> tuple[dict, dict]:
    """``(patch, prior)`` for one row. ``prior`` maps each written key to ``{present, value}``.

    The authority is set to ``assistant_unconfirmed`` when the row's *current* level (stored, else
    derived from its role fields) ranks the same or higher; a strictly lower level is never raised.
    Readers only look at the stored key, so a derived-only level is written down too.
    """
    meta = meta_dict(row["metadata"])
    level, _ = classify_source_authority(row.get("text"), meta, row.get("fact_type"))
    patch: dict[str, Any] = {META_MARK: "true", META_BATCH: batch_id, META_KIND: kind, META_BASIS: basis}
    lowered = AUTHORITY_RANK.get(level, 0) >= AUTHORITY_RANK[ASSISTANT_UNCONFIRMED] and meta.get(META_SOURCE_AUTHORITY) != ASSISTANT_UNCONFIRMED
    if lowered:
        patch[META_SOURCE_AUTHORITY] = ASSISTANT_UNCONFIRMED
        patch[META_SOURCE_AUTHORITY_BASIS] = authority_basis or KIND_AUTHORITY_BASIS.get(kind, AUTHORITY_BASIS_VALUE)
        patch[META_PRIOR] = {
            k: meta.get(k) for k in (META_SOURCE_AUTHORITY, META_SOURCE_AUTHORITY_BASIS)
        }
    prior = {k: {"present": k in meta, "value": meta.get(k)} for k in WRITTEN_KEYS}
    return patch, prior


def migration_label(row: dict, cand: dict | None = None) -> tuple[str, str]:
    """(current level, level after marking) — the current level is the stored one, else the derived one."""
    level, _ = classify_source_authority(row.get("text"), meta_dict(row["metadata"]), row.get("fact_type"))
    if (cand or {}).get("kind") == "bridge_user":
        return level, USER_CONFIRMED
    target = ASSISTANT_UNCONFIRMED if AUTHORITY_RANK.get(level, 0) >= AUTHORITY_RANK[ASSISTANT_UNCONFIRMED] else level
    return level, target


# ------------------------------------------------------------------ list / trace selections

def load_list(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    units = data["units"] if isinstance(data, dict) else data
    seen, out = set(), []
    for u in units:
        uid = str(u["unit_id"])
        if uid not in seen:
            seen.add(uid)
            out.append({"unit_id": uid, "document_id": u.get("document_id")})
    return out


def load_converter(converter_dir: Path | None):
    candidates = [converter_dir] if converter_dir else [REPO_ROOT / "claude-code", STATE / "claude-code"]
    for root in candidates:
        if root and (root / "desktop_rollout.py").is_file():
            spec = importlib.util.spec_from_file_location("ep_desktop_rollout_for_trace", root / "desktop_rollout.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise SystemExit("desktop_rollout.py not found (use --converter-dir)")


def index_sessions(roots: list[Path], wanted: set[str]) -> dict[str, list[Path]]:
    found: dict[str, list[Path]] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                if name.endswith(".jsonl") and name[:-6] in wanted:
                    found.setdefault(name[:-6], []).append(Path(dirpath) / name)
    return found


def check_converter(converter) -> None:
    """The tool re-implements the converter's summary rule (it needs the dropped text, which the converter
    does not return). Refuse a converter whose rule may have drifted from what is mirrored here."""
    code = getattr(getattr(converter, "read_messages", None), "__code__", None)
    needed_names = ("compact_summaries_skipped", "_is_compact_boundary")
    if code is None or any(n not in code.co_names for n in needed_names) or "isCompactSummary" not in code.co_consts:
        raise SystemExit(
            "the converter in use does not carry the summary rule this tool mirrors (isCompactSummary flag, "
            "compact_boundary adjacency, compact_summaries_skipped); point --converter-dir at the repaired one "
            "or update summary_texts() together with the converter"
        )
    if getattr(converter, "COMPACT_SUMMARY_PREFIX", COMPACT_SUMMARY_PREFIX) != COMPACT_SUMMARY_PREFIX:
        raise SystemExit("the converter's COMPACT_SUMMARY_PREFIX differs from this tool's; update both together")


def summary_texts(converter, path: Path, stats: Counter | None = None) -> list[str]:
    """Raw compaction-summary messages of a session file: exactly what the converter drops.

    Same decision as ``read_messages``: an entry that carries ``isCompactSummary`` is a summary only when
    it is true (an explicit false denies it even if the text starts with the usual sentence); an entry
    without the field counts only when the text starts with the sentence AND the entry directly follows a
    ``compact_boundary`` record. Otherwise the text is kept as the person's own (``stats`` counts
    ``prefix_without_flag_kept`` and ``prefix_denied_by_flag``).
    """
    stats = stats if stats is not None else Counter()
    is_boundary = getattr(converter, "_is_compact_boundary", None) or (
        lambda e: (e.get("type") == "system" and e.get("subtype") == "compact_boundary") or isinstance(e.get("compactMetadata"), dict)
    )
    entries = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    out = []
    boundary_pending = False
    for entry in entries:
        if is_boundary(entry):
            boundary_pending = True
            continue
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else None
        role = entry.get("role") or (msg or {}).get("role") or entry.get("type")
        if role not in ("user", "assistant") or entry.get("isSidechain") or entry.get("isMeta") or entry.get("type") == "api-request-blob":
            continue
        adjacent, boundary_pending = boundary_pending, False  # reset on every message entry, as the converter does
        if role != "user":
            continue
        text = converter._text((msg or {}).get("content") if msg is not None else entry.get("content"))
        if not text:
            continue
        text = converter._strip_leading_host_blocks(text)
        if not text:
            continue
        flag = entry.get("isCompactSummary")
        has_prefix = text.startswith(COMPACT_SUMMARY_PREFIX)
        if flag is not None:
            is_summary = flag is True
            if has_prefix and not is_summary:
                stats["prefix_denied_by_flag"] += 1
        elif has_prefix:
            is_summary = adjacent
            if not is_summary:
                stats["prefix_without_flag_kept"] += 1
        else:
            is_summary = False
        if is_summary:
            out.append(text)
    return out


async def trace_candidates(conn, converter, roots: list[Path], bank_id: str | None) -> dict:
    """Quote-trace attribution over every document that carries a compaction summary."""
    check_converter(converter)
    docs = await conn.fetch(
        "SELECT id, bank_id FROM documents WHERE original_text LIKE $1 AND ($2::text IS NULL OR bank_id = $2)",
        f"%{COMPACT_SUMMARY_PREFIX}%",
        bank_id,
    )
    doc_ids = [d["id"] for d in docs]
    rows = await conn.fetch(
        "SELECT id, bank_id, document_id, metadata->>'session_ids' AS sessions, metadata->>'source_quote' AS quote "
        "FROM memory_units WHERE document_id = ANY($1::text[]) AND ($2::text IS NULL OR bank_id = $2)",
        doc_ids,
        bank_id,
    )
    sessions_of: dict[str, set[str]] = {}
    for r in rows:
        sessions_of.setdefault(r["document_id"], set()).update(s for s in (r["sessions"] or "").split(",") if s)
    wanted = set().union(*sessions_of.values()) if sessions_of else set()
    files = index_sessions(roots, wanted)
    conv_norm: dict[str, str] = {}
    summ_norm: dict[str, str] = {}
    summary_stats: Counter = Counter()
    for doc, sids in sessions_of.items():
        paths = [p for sid in sorted(sids) for p in files.get(sid, [])]
        if not paths:
            continue
        conv, summ = [], []
        for p in paths:
            conv.extend(text for _role, text, _ts in converter.read_messages(str(p)))
            dropped = converter.read_messages.compact_summaries_skipped
            found = summary_texts(converter, p, summary_stats)
            summ.extend(found)
            if len(found) != dropped:  # the mirrored rule and the converter disagree on this file
                summary_stats["parity_mismatch_files"] += 1
        conv_norm[doc] = norm("\n".join(conv))
        summ_norm[doc] = norm("\n".join(summ))
    classes: Counter = Counter()
    summary_only: list[dict] = []
    unit_class: dict[str, str] = {}
    for r in rows:
        doc = r["document_id"]
        uid = str(r["id"])
        if doc not in conv_norm:
            cls = "no_session_on_disk"
        else:
            quote = norm(r["quote"])
            if not quote:
                cls = "no_evidence_quote"
            elif quote in conv_norm[doc]:
                cls = "found_in_conversation"
            elif quote in summ_norm[doc]:
                cls = "summary_only"
                summary_only.append({"unit_id": uid, "document_id": doc})
            else:
                cls = "found_nowhere"
        classes[cls] += 1
        unit_class[uid] = cls
    return {
        "documents_with_summary": len(doc_ids),
        "documents_session_found": len(conv_norm),
        "documents_session_missing": len(doc_ids) - len(conv_norm),
        "summary_rule": dict(summary_stats),
        "units_in_scope": len(rows),
        "classes": dict(classes),
        "summary_only": summary_only,
        "unit_class": unit_class,
    }


# ------------------------------------------------------------------ database work

async def fetch_current(conn, unit_ids: list[str], *, lock: bool = False) -> dict[str, dict]:
    sql = (
        "SELECT id::text AS id, bank_id, document_id, text, fact_type, metadata, superseded_by_id IS NOT NULL AS superseded "
        "FROM memory_units WHERE id = ANY($1::uuid[])" + (" ORDER BY id FOR UPDATE" if lock else "")
    )
    rows = await conn.fetch(sql, unit_ids)
    return {r["id"]: dict(r) for r in rows}


def triage(selected: list[dict], current: dict[str, dict], batch_id: str, bank_id: str | None, kind: str = KIND) -> tuple[list[dict], Counter]:
    """Revalidate the selection against the database; returns (writable candidates, skip counts)."""
    skips: Counter = Counter()
    ok = []
    for cand in selected:
        row = current.get(cand["unit_id"])
        if row is None:
            skips["missing"] += 1
            continue
        if bank_id and row["bank_id"] != bank_id:
            skips["other_bank"] += 1
            continue
        if cand.get("document_id") and row["document_id"] != cand["document_id"]:
            skips["document_changed"] += 1
            continue
        meta = meta_dict(row["metadata"])
        if meta.get(META_BATCH) == batch_id:
            skips["already_marked_this_batch"] += 1
            continue
        if meta.get(META_MARK) == "true":
            skips["already_marked_other_batch"] += 1
            continue
        if kind == "bridge_assistant" and (meta.get("source_role") or META_SOURCE_AUTHORITY in meta):
            skips["role_or_authority_appeared"] += 1  # the unit gained a stored role since it was selected
            continue
        ok.append(cand)
    return ok, skips


def _sample(ids: list[str], n: int) -> list[str]:
    """A stable pseudo-random sample of unit ids (no text)."""
    return sorted(ids, key=lambda u: hashlib.sha256(u.encode()).hexdigest())[: max(n, 0)]


async def bridge_candidates(conn, args) -> tuple[list[dict], dict]:
    """Units that a ledger bridge filed without a role (EP 7.0 role-attribution gap), in three tiers.

    a  the document holds assistant blocks and no user block: every unit in it can only come from the assistant
    b  the document has a user block, but the unit's text opens in an assistant's voice (needs --include-voice-prefix)
    c  everything else in mixed documents: the stored data cannot tell who spoke; never touched

    Units that already store a role or an authority, or carry a mark, are left out of all tiers.
    """
    docs = await conn.fetch(
        "SELECT id, original_text FROM documents WHERE CASE WHEN $1::text[] IS NULL THEN retain_params->'metadata'->>'source' LIKE $3 "
        "ELSE retain_params->'metadata'->>'source' = ANY($1::text[]) END AND ($2::text IS NULL OR bank_id = $2)",
        args.bridge_source,
        args.bank_id,
        BRIDGE_SOURCE_LIKE,
    )
    doc_shape: dict[str, str] = {}
    for d in docs:
        text = d["original_text"] or ""
        has_user, has_assistant = bool(BRIDGE_USER_BLOCK.search(text)), bool(BRIDGE_ASSISTANT_BLOCK.search(text))
        if has_user and not has_assistant and args.include_user_only:
            doc_shape[d["id"]] = "user_block_with_host_text" if BRIDGE_HOST_TEXT.search(text) else "user_blocks_only"
            continue
        doc_shape[d["id"]] = "has_user_block" if has_user else ("no_user_block" if has_assistant else "no_role_blocks")
    rows = await conn.fetch(
        "SELECT id::text AS id, document_id, text, fact_type, metadata FROM memory_units "
        "WHERE document_id = ANY($1::text[]) AND ($2::text IS NULL OR bank_id = $2) ORDER BY id",
        list(doc_shape),
        args.bank_id,
    )
    skipped: Counter = Counter()
    tiers: dict[str, dict[str, Any]] = {t: {"ids": [], "read_time": Counter()} for t in ("a_no_user_block", "b_voice_prefix", "c_mixed_untouched", "d_document_without_role_blocks",
                                                                                                   "u_user_only", "u_conflict_untouched")}
    for r in rows:
        meta = meta_dict(r["metadata"])
        if meta.get(META_MARK) == "true":
            skipped["already_marked"] += 1
            continue
        if meta.get("source_role"):
            skipped["has_source_role"] += 1
            continue
        if META_SOURCE_AUTHORITY in meta:
            skipped["has_stored_authority"] += 1
            continue
        shape = doc_shape[r["document_id"]]
        if shape == "no_user_block":
            tier = "a_no_user_block"
        elif shape == "no_role_blocks":
            tier = "d_document_without_role_blocks"
        elif shape == "user_blocks_only":
            tier = "u_conflict_untouched" if BRIDGE_VOICE_PREFIX.match(r["text"] or "") or r["fact_type"] == "observation" else "u_user_only"
        elif shape == "user_block_with_host_text":
            tier = "u_conflict_untouched"
        elif BRIDGE_VOICE_PREFIX.match(r["text"] or ""):
            tier = "b_voice_prefix"
        else:
            tier = "c_mixed_untouched"
        level, basis = classify_source_authority(r["text"], meta, r["fact_type"])
        tiers[tier]["ids"].append((str(r["id"]), r["document_id"]))
        tiers[tier]["read_time"][f"{level} ({basis})"] += 1
    if not args.include_user_only:
        tiers = {t: info for t, info in tiers.items() if not t.startswith("u_")}
    selected_tiers = {"a_no_user_block": ("no_user_block", "bridge_no_user_block")}
    if args.include_voice_prefix:
        selected_tiers["b_voice_prefix"] = ("text_prefix", "text_prefix")
    if args.include_user_only:
        selected_tiers["u_user_only"] = ("user_blocks_only", "bridge_user_only_document")
    candidates: list[dict] = []
    tier_report: dict[str, Any] = {}
    for tier, info in tiers.items():
        ids = [uid for uid, _doc in info["ids"]]
        already = sum(n for k, n in info["read_time"].items() if k.startswith(ASSISTANT_UNCONFIRMED + " "))
        tier_report[tier] = {
            "units": len(ids),
            "selected": tier in selected_tiers,
            "read_time_assistant_unconfirmed": already,
            "read_time_other": len(ids) - already,
            "read_time_by_level_and_basis": dict(sorted(info["read_time"].items())),
            "sample_unit_ids": _sample(ids, args.sample),
        }
        if tier in selected_tiers:
            basis, auth_basis = selected_tiers[tier]
            candidates.extend({"unit_id": uid, "document_id": doc, "basis": basis, "authority_basis": auth_basis,
                               **({"kind": "bridge_user"} if tier == "u_user_only" else {})} for uid, doc in info["ids"])
    candidates.sort(key=lambda c: c["unit_id"])
    report = {
        "selection": "bridge_role",
        "include_voice_prefix": bool(args.include_voice_prefix),
        **({"include_user_only": True} if args.include_user_only else {}),
        **({"bridge_sources": args.bridge_source} if args.bridge_source else {}),
        "bridge": {
            "documents": len(doc_shape),
            "documents_by_shape": dict(Counter(doc_shape.values())),
            "units_in_bridge_documents": len(rows),
            "units_skipped": dict(skipped),
            "tiers": tier_report,
        },
        "selected_units": len(candidates),
    }
    return candidates, report


async def select_candidates(conn, args) -> tuple[list[dict], dict, dict[str, str]]:
    """The candidate list for the chosen selection, a report fragment and the per-unit trace class."""
    report: dict[str, Any] = {"selection": args.selection}
    if args.selection == "bridge_role":
        candidates, report = await bridge_candidates(conn, args)
        return candidates, report, {}
    list_units = load_list(args.list) if args.list else []
    traced: list[dict] = []
    unit_class: dict[str, str] = {}
    if args.selection in ("trace", "union"):
        roots = args.session_root or [Path.home() / ".claude" / "projects", Path.home() / "Library" / "Application Support" / "Claude" / "local-agent-mode-sessions"]
        converter = load_converter(args.converter_dir)
        trace = await trace_candidates(conn, converter, roots, args.bank_id)
        traced = trace.pop("summary_only")
        unit_class = trace.pop("unit_class")
        report["trace"] = {**trace, "summary_only_units": len(traced)}
        if list_units:
            lset, tset = {u["unit_id"] for u in list_units}, {u["unit_id"] for u in traced}
            report["trace"]["overlap_with_list"] = len(lset & tset)
            report["trace"]["trace_only"] = len(tset - lset)
            report["trace"]["list_only"] = len(lset - tset)
            # why a listed unit is not traced: its evidence is in the conversation, absent, or its session is gone
            report["trace"]["list_units_by_trace_class"] = dict(Counter(unit_class.get(u["unit_id"], "outside_summary_documents") for u in list_units))
    by_id: dict[str, dict] = {}
    bases: dict[str, set[str]] = {}
    if args.selection in ("list", "union"):
        if args.drop_contradicted and args.selection == "union":
            # the trace found the unit's evidence quote in the real conversation: the list's guess is contradicted
            contradicted = {uid for uid, cls in unit_class.items() if cls == "found_in_conversation"}
            report["dropped_contradicted_list_units"] = sum(1 for u in list_units if u["unit_id"] in contradicted)
            list_units = [u for u in list_units if u["unit_id"] not in contradicted]
        for u in list_units:
            by_id[u["unit_id"]] = u
            bases.setdefault(u["unit_id"], set()).add("list")
    for u in traced:
        by_id.setdefault(u["unit_id"], u)
        bases.setdefault(u["unit_id"], set()).add("quote_trace")
    out = []
    for uid, u in by_id.items():
        if not u.get("document_id") and uid in {t["unit_id"] for t in traced}:
            u = {**u, "document_id": None}
        out.append({**u, "basis": "+".join(sorted(bases[uid]))})
    out.sort(key=lambda c: c["unit_id"])
    report["selected_units"] = len(out)
    return out, report, unit_class


async def dry_run(conn, args, candidates: list[dict], report: dict, batch_id: str) -> dict:
    current = await fetch_current(conn, [c["unit_id"] for c in candidates])
    ok, skips = triage(candidates, current, batch_id, args.bank_id, args.kind)
    migration: Counter = Counter()
    kinds: Counter = Counter()
    superseded = stored_writes = lowered_rank = 0
    for cand in ok:
        row = current[cand["unit_id"]]
        before, after = migration_label(row, cand)
        migration[f"{before} -> {after}"] += 1
        stored_writes += META_SOURCE_AUTHORITY in plan_candidate(row, batch_id, cand, args.kind)[0]
        lowered_rank += AUTHORITY_RANK.get(after, 0) < AUTHORITY_RANK.get(before, 0)
        kinds[row["fact_type"]] += 1
        superseded += bool(row["superseded"])
    return {
        **report,
        "mode": "dry-run",
        "batch_id": batch_id,
        "units_selected": len(candidates),
        "units_would_mark": len(ok),
        "skipped": dict(skips),
        "authority_migration": dict(sorted(migration.items())),
        "would_write_stored_authority": stored_writes,
        "would_lower_authority_rank": lowered_rank,
        "by_fact_type": dict(kinds),
        "already_superseded_among_marked": superseded,
        "banks": sorted({current[c["unit_id"]]["bank_id"] for c in ok}),
    }


def _append_manifest(path: Path, lines: list[dict]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for line in lines:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


async def apply_marks(conn, args, candidates: list[dict], report: dict, batch_id: str, db: str) -> dict:
    manifest: Path = args.manifest
    if not manifest.exists():
        _append_manifest(manifest, [{"type": "header", "batch_id": batch_id, "database": db, "selection": args.selection, "kind": args.kind, "tool": "mark_host_generated_sources"}])
    else:
        _append_manifest(manifest, [{"type": "resume", "batch_id": batch_id, "database": db}])
    total_skips: Counter = Counter()
    marked = changed_authority = batches = processed = 0
    migration: Counter = Counter()
    for start in range(0, len(candidates), args.batch_size):
        if args.max_batches is not None and batches >= args.max_batches:
            break
        chunk = candidates[start : start + args.batch_size]
        async with conn.transaction():
            current = await fetch_current(conn, [c["unit_id"] for c in chunk], lock=True)
            ok, skips = triage(chunk, current, batch_id, args.bank_id, args.kind)
            total_skips.update(skips)
            lines, updates = [], []
            for cand in ok:
                row = current[cand["unit_id"]]
                patch, prior = plan_candidate(row, batch_id, cand, args.kind)
                before, after = migration_label(row, cand)
                migration[f"{before} -> {after}"] += 1
                lines.append({"type": "unit", "unit_id": cand["unit_id"], "bank_id": row["bank_id"], "document_id": row["document_id"],
                              "batch_id": batch_id, "basis": cand["basis"], "kind": cand.get("kind") or args.kind, "prior": prior})
                updates.append((cand["unit_id"], json.dumps(patch, ensure_ascii=False)))
            _append_manifest(manifest, lines)  # priors reach disk before the commit
            if updates:
                await conn.executemany("UPDATE memory_units SET metadata = metadata || $2::jsonb WHERE id = $1::uuid", updates)
            marked += len(updates)
            changed_authority += sum(1 for _u, p in updates if META_SOURCE_AUTHORITY in json.loads(p))
        batches += 1
        processed = start + len(chunk)
    return {
        **report,
        "mode": "apply",
        "batch_id": batch_id,
        "units_selected": len(candidates),
        "units_marked_this_run": marked,
        "authority_written_this_run": changed_authority,
        "authority_migration": dict(sorted(migration.items())),
        "skipped": dict(total_skips),
        "batches_run": batches,
        "complete": processed >= len(candidates),
        "manifest": str(manifest),
    }


def read_manifest(path: Path) -> tuple[str, dict[str, dict]]:
    batch_id, units = "", {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("type") == "header":
            batch_id = rec["batch_id"]
        elif rec.get("type") == "unit":
            units[rec["unit_id"]] = rec  # the last record of a unit holds the prior taken at the successful attempt
    return batch_id, units


def read_unit_ids(path: Path) -> list[str]:
    """Unit ids from a text file (one per line) or a JSON list."""
    raw = path.read_text(encoding="utf-8").strip()
    if raw.startswith("["):
        return [str(u) for u in json.loads(raw)]
    return [ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.startswith("#")]


def recheck_manifest(args, candidates: list[dict], unit_class: dict[str, str]) -> dict:
    """Which units of an earlier batch would NOT be selected today (read-only comparison)."""
    batch_id, units = read_manifest(args.compare_manifest)
    selected = {c["unit_id"] for c in candidates}
    gone = sorted(uid for uid in units if uid not in selected)
    if args.revoke_out:
        args.revoke_out.write_text("\n".join(gone) + ("\n" if gone else ""), encoding="utf-8")
    return {
        "manifest_batch_id": batch_id,
        "manifest_units": len(units),
        "still_selected": len(units) - len(gone),
        "no_longer_selected": len(gone),
        "no_longer_selected_by_trace_class": dict(Counter(unit_class.get(u, "not_in_trace_scope") for u in gone)),
        "newly_selected_not_in_manifest": len(selected - set(units)),
        "revoke_list_written_to": str(args.revoke_out) if args.revoke_out else None,
        "sample_no_longer_selected": _sample(gone, args.sample),
    }


async def rollback(conn, args, db: str) -> dict:
    batch_id, units = read_manifest(args.rollback)
    if not batch_id:
        raise SystemExit("manifest has no header; cannot tell which batch to undo")
    ids = sorted(units)
    extra: dict[str, Any] = {}
    log_path = args.rollback_log or Path(str(args.rollback) + ".rolledback.jsonl")
    if args.only_units:
        wanted = list(dict.fromkeys(read_unit_ids(args.only_units)))
        ids = sorted(u for u in wanted if u in units)
        extra = {"only_units_requested": len(wanted), "only_units_not_in_manifest": len(wanted) - len(ids)}
    stats: Counter = Counter()
    for start in range(0, len(ids), args.batch_size):
        chunk = ids[start : start + args.batch_size]
        async with conn.transaction():
            current = await fetch_current(conn, chunk, lock=args.apply)
            for uid in chunk:
                row = current.get(uid)
                if row is None:
                    stats["missing"] += 1
                    continue
                meta = meta_dict(row["metadata"])
                # each unit line carries the batch id it was written under (a resume may run under a new one);
                # compare against that, not only the header batch (review B5)
                row_batch = units[uid].get("batch_id") or batch_id
                if meta.get(META_BATCH) != row_batch:
                    stats["not_marked_by_this_batch"] += 1
                    continue
                prior = units[uid]["prior"]
                restore = {k: v["value"] for k, v in prior.items() if v["present"]}
                stats["would_restore" if not args.apply else "restored"] += 1
                if args.apply:
                    # what the row holds right now goes to the log first, so the undo itself can be traced
                    _append_manifest(log_path, [{"type": "rolled_back", "unit_id": uid, "batch_id": row_batch, "kind": units[uid].get("kind"),
                                                 "was": {k: {"present": k in meta, "value": meta.get(k)} for k in WRITTEN_KEYS}}])
                    await conn.execute(
                        "UPDATE memory_units SET metadata = (metadata - $2::text[]) || $3::jsonb WHERE id = $1::uuid",
                        uid,
                        list(WRITTEN_KEYS),
                        json.dumps(restore, ensure_ascii=False),
                    )
    return {"database": db, "mode": "rollback" if args.apply else "rollback-dry-run", "batch_id": batch_id,
            "units_in_manifest": len(units), "units_in_scope": len(ids), **extra, **dict(stats),
            **({"rollback_log": str(log_path)} if args.apply else {})}


# ------------------------------------------------------------------ entry point

def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dsn", default=os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL"))
    p.add_argument("--expect-db", default=None, help="Refuse to write unless current_database() equals this.")
    p.add_argument("--bank-id", default=None, help="Only touch units of this bank.")
    p.add_argument("--list", type=Path, default=None, help="Unit list JSON (unit_id, document_id; no text).")
    p.add_argument("--selection", choices=SELECTIONS, default="list",
                   help="bridge_role: units a ledger bridge filed without a role (see bridge_candidates).")
    p.add_argument("--kind", choices=KINDS, default=None,
                   help="What the mark means (written to ep_host_generated_kind). Default: compact_summary; bridge_assistant for bridge_role.")
    p.add_argument("--include-voice-prefix", action="store_true",
                   help="bridge_role: also select tier b, units in mixed documents whose text opens in an assistant's voice.")
    p.add_argument("--bridge-source", action="append", metavar="NAME",
                   help="bridge_role: documents of exactly this source (repeatable) instead of every *-ledger-bridge.")
    p.add_argument("--include-user-only", action="store_true",
                   help="bridge_role: also file units of documents that hold only user blocks as the user's.")
    p.add_argument("--sample", type=int, default=5, help="Sample unit ids shown per group in the report (ids only).")
    p.add_argument("--compare-manifest", type=Path, default=None, metavar="MANIFEST",
                   help="dry-run: list the units of an earlier batch that today's selection would not pick.")
    p.add_argument("--revoke-out", type=Path, default=None, help="With --compare-manifest: write those unit ids here (one per line).")
    p.add_argument("--only-units", type=Path, default=None, help="--rollback: restore only the unit ids listed in this file.")
    p.add_argument("--rollback-log", type=Path, default=None, help="--rollback --apply: where the undo record goes (default MANIFEST.rolledback.jsonl).")
    p.add_argument("--session-root", type=Path, action="append", help="Where original session .jsonl files live (repeatable).")
    p.add_argument("--converter-dir", type=Path, default=None, help="Directory holding the repaired desktop_rollout.py.")
    p.add_argument("--drop-contradicted", action="store_true",
                   help="union only: leave out listed units whose evidence quote the trace found in the real conversation.")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--manifest", type=Path, default=None, help="--apply: JSONL record of every unit's prior values (rollback input).")
    p.add_argument("--rollback", type=Path, default=None, metavar="MANIFEST")
    p.add_argument("--batch-id", default=None)
    p.add_argument("--batch-size", type=int, default=200)
    p.add_argument("--max-batches", type=int, default=None, help="Stop after this many batches (re-run to continue).")
    p.add_argument("--out", type=Path, default=None, help="Also write the JSON report here.")
    args = p.parse_args(argv)
    if args.kind is None:
        args.kind = "bridge_assistant" if args.selection == "bridge_role" else KIND
    if args.selection == "bridge_role" and args.kind != "bridge_assistant":
        p.error("--selection bridge_role writes --kind bridge_assistant")
    if args.selection in ("trace", "union") and args.kind != KIND:
        p.error("--selection trace|union only finds compaction summaries (--kind compact_summary)")
    if args.include_voice_prefix and args.selection != "bridge_role":
        p.error("--include-voice-prefix is a bridge_role option")
    if (args.include_user_only or args.bridge_source) and args.selection != "bridge_role":
        p.error("--bridge-source and --include-user-only are bridge_role options")
    if args.only_units and not args.rollback:
        p.error("--only-units goes with --rollback")
    return args


async def run(args: argparse.Namespace) -> dict:
    if not args.dsn:
        raise SystemExit("database URL missing (--dsn or EVOLVING_PROFILE_API_DATABASE_URL)")
    if not args.rollback and args.selection in ("list", "union") and not args.list:
        raise SystemExit("--list is required for --selection list|union")
    conn = await asyncpg.connect(args.dsn.replace("postgresql+asyncpg", "postgresql"), statement_cache_size=0)
    try:
        db = await conn.fetchval("select current_database()")
        writing = bool(args.apply)
        if writing:
            if args.expect_db != db:
                raise SystemExit(f"current_database() is {db!r}; --apply/--rollback needs --expect-db equal to it")
            if not args.rollback and not args.manifest:
                raise SystemExit("--apply needs --manifest FILE")
        else:
            await conn.execute("SET default_transaction_read_only = on")
        if args.rollback:
            return await rollback(conn, args, db)
        candidates, report, unit_class = await select_candidates(conn, args)
        report["database"] = db
        report["kind"] = args.kind
        if args.compare_manifest:
            if writing:
                raise SystemExit("--compare-manifest is a read-only comparison; leave out --apply")
            report["recheck"] = recheck_manifest(args, candidates, unit_class)
        batch_id = args.batch_id or default_batch_id([c["unit_id"] for c in candidates], args.selection, args.kind)
        if writing:
            return await apply_marks(conn, args, candidates, report, batch_id, db)
        return await dry_run(conn, args, candidates, report, batch_id)
    finally:
        await conn.close()


def main(argv=None) -> int:
    args = parse_args(argv)
    result = asyncio.run(run(args))
    text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    print(text)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
