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
  ep_host_generated_kind   = "compact_summary"
  ep_host_generated_basis  = "list" | "quote_trace" | "list+quote_trace"
  ep_source_authority      = "assistant_unconfirmed"  written when the unit's current level has that
                             rank or a higher one and the stored value is not already it
  ep_source_authority_basis= "host_generated_source"  (a unit ranked LOWER, e.g. system_inferred, is never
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

Usage::

    # report only (read-only session): what would change, authority migration counts
    python tools/mark_host_generated_sources.py --list units.json [--selection trace --session-root DIR]

    # write (single transaction per batch, resumable by re-running the same command)
    python tools/mark_host_generated_sources.py --list units.json --apply --expect-db NAME --manifest m.jsonl

    # undo, field by field, from the manifest (add --apply to write; without it, a dry check)
    python tools/mark_host_generated_sources.py --rollback m.jsonl --expect-db NAME [--apply]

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
    classify_source_authority,
)

COMPACT_SUMMARY_PREFIX = "This session is being continued from a previous conversation"
META_MARK = "ep_host_generated_source"
META_BATCH = "ep_host_generated_batch"
META_KIND = "ep_host_generated_kind"
META_BASIS = "ep_host_generated_basis"
META_PRIOR = "ep_host_generated_prior"
KIND = "compact_summary"
AUTHORITY_BASIS_VALUE = "host_generated_source"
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


def default_batch_id(unit_ids: list[str], selection: str) -> str:
    digest = hashlib.sha256(("\n".join(sorted(unit_ids)) + "|" + selection).encode()).hexdigest()[:10]
    return f"hgs-{selection}-{digest}"


def plan_patch(row: dict, batch_id: str, basis: str) -> tuple[dict, dict]:
    """``(patch, prior)`` for one row. ``prior`` maps each written key to ``{present, value}``.

    The authority is set to ``assistant_unconfirmed`` when the row's *current* level (stored, else
    derived from its role fields) ranks the same or higher; a strictly lower level is never raised.
    Readers only look at the stored key, so a derived-only level is written down too.
    """
    meta = meta_dict(row["metadata"])
    level, _ = classify_source_authority(row.get("text"), meta, row.get("fact_type"))
    patch: dict[str, Any] = {META_MARK: "true", META_BATCH: batch_id, META_KIND: KIND, META_BASIS: basis}
    lowered = AUTHORITY_RANK.get(level, 0) >= AUTHORITY_RANK[ASSISTANT_UNCONFIRMED] and meta.get(META_SOURCE_AUTHORITY) != ASSISTANT_UNCONFIRMED
    if lowered:
        patch[META_SOURCE_AUTHORITY] = ASSISTANT_UNCONFIRMED
        patch[META_SOURCE_AUTHORITY_BASIS] = AUTHORITY_BASIS_VALUE
        patch[META_PRIOR] = {
            k: meta.get(k) for k in (META_SOURCE_AUTHORITY, META_SOURCE_AUTHORITY_BASIS)
        }
    prior = {k: {"present": k in meta, "value": meta.get(k)} for k in WRITTEN_KEYS}
    return patch, prior


def migration_label(row: dict) -> tuple[str, str]:
    """(current level, level after marking) — the current level is the stored one, else the derived one."""
    level, _ = classify_source_authority(row.get("text"), meta_dict(row["metadata"]), row.get("fact_type"))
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


def summary_texts(converter, path: Path) -> list[str]:
    """Raw compaction-summary messages of a session file (what the repaired converter drops)."""
    out = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else None
        role = entry.get("role") or (msg or {}).get("role") or entry.get("type")
        if role != "user" or entry.get("isSidechain"):
            continue
        text = converter._text((msg or {}).get("content") if msg is not None else entry.get("content"))
        if not text:
            continue
        text = converter._strip_leading_host_blocks(text)
        if entry.get("isCompactSummary") is True or text.startswith(COMPACT_SUMMARY_PREFIX):
            out.append(text)
    return out


async def trace_candidates(conn, converter, roots: list[Path], bank_id: str | None) -> dict:
    """Quote-trace attribution over every document that carries a compaction summary."""
    code = getattr(converter.read_messages, "__code__", None)
    if code is None or "compact_summaries_skipped" not in code.co_names:
        raise SystemExit("the converter in use does not skip compaction summaries; point --converter-dir at the repaired one")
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
    for doc, sids in sessions_of.items():
        paths = [p for sid in sorted(sids) for p in files.get(sid, [])]
        if not paths:
            continue
        conv, summ = [], []
        for p in paths:
            conv.extend(text for _role, text, _ts in converter.read_messages(str(p)))
            summ.extend(summary_texts(converter, p))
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


def triage(selected: list[dict], current: dict[str, dict], batch_id: str, bank_id: str | None) -> tuple[list[dict], Counter]:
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
        ok.append(cand)
    return ok, skips


async def select_candidates(conn, args) -> tuple[list[dict], dict]:
    """The candidate list for the chosen selection plus a report fragment."""
    report: dict[str, Any] = {"selection": args.selection}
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
    return out, report


async def dry_run(conn, args, candidates: list[dict], report: dict, batch_id: str) -> dict:
    current = await fetch_current(conn, [c["unit_id"] for c in candidates])
    ok, skips = triage(candidates, current, batch_id, args.bank_id)
    migration: Counter = Counter()
    kinds: Counter = Counter()
    superseded = stored_writes = lowered_rank = 0
    for cand in ok:
        row = current[cand["unit_id"]]
        before, after = migration_label(row)
        migration[f"{before} -> {after}"] += 1
        stored_writes += META_SOURCE_AUTHORITY in plan_patch(row, batch_id, cand["basis"])[0]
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
        _append_manifest(manifest, [{"type": "header", "batch_id": batch_id, "database": db, "selection": args.selection, "tool": "mark_host_generated_sources"}])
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
            ok, skips = triage(chunk, current, batch_id, args.bank_id)
            total_skips.update(skips)
            lines, updates = [], []
            for cand in ok:
                row = current[cand["unit_id"]]
                patch, prior = plan_patch(row, batch_id, cand["basis"])
                before, after = migration_label(row)
                migration[f"{before} -> {after}"] += 1
                lines.append({"type": "unit", "unit_id": cand["unit_id"], "bank_id": row["bank_id"], "document_id": row["document_id"],
                              "batch_id": batch_id, "basis": cand["basis"], "prior": prior})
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


async def rollback(conn, args, db: str) -> dict:
    batch_id, units = read_manifest(args.rollback)
    if not batch_id:
        raise SystemExit("manifest has no header; cannot tell which batch to undo")
    ids = sorted(units)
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
                if meta.get(META_BATCH) != batch_id:
                    stats["not_marked_by_this_batch"] += 1
                    continue
                prior = units[uid]["prior"]
                restore = {k: v["value"] for k, v in prior.items() if v["present"]}
                stats["would_restore" if not args.apply else "restored"] += 1
                if args.apply:
                    await conn.execute(
                        "UPDATE memory_units SET metadata = (metadata - $2::text[]) || $3::jsonb WHERE id = $1::uuid",
                        uid,
                        list(WRITTEN_KEYS),
                        json.dumps(restore, ensure_ascii=False),
                    )
    return {"database": db, "mode": "rollback" if args.apply else "rollback-dry-run", "batch_id": batch_id,
            "units_in_manifest": len(ids), **dict(stats)}


# ------------------------------------------------------------------ entry point

def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dsn", default=os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL"))
    p.add_argument("--expect-db", default=None, help="Refuse to write unless current_database() equals this.")
    p.add_argument("--bank-id", default=None, help="Only touch units of this bank.")
    p.add_argument("--list", type=Path, default=None, help="Unit list JSON (unit_id, document_id; no text).")
    p.add_argument("--selection", choices=("list", "trace", "union"), default="list")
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
    return p.parse_args(argv)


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
        candidates, report = await select_candidates(conn, args)
        report["database"] = db
        batch_id = args.batch_id or default_batch_id([c["unit_id"] for c in candidates], args.selection)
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
