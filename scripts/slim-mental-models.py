#!/usr/bin/env python3
"""One-time slimming of mental models that delta refreshes grew far past their budget.

    slim-mental-models.py                         preview every delta model over its ceiling; writes files only
    slim-mental-models.py --id ID [--id ID]       preview these
    slim-mental-models.py --apply [--id ID]       back each row up, then store the compacted document
    slim-mental-models.py --rollback FILE         put a backed-up document back

A preview leaves <out>/<id>.preview.md (read it) and .preview.json. --apply stores exactly that preview as
long as the document has not changed since, and compacts again when it has. The compaction and the write
are the engine's own (the ones a refresh uses), so content, structured_content and embedding stay one
document and the previous version also goes to the history table. Every run costs model calls, which
are recorded in llm_requests; nothing else is written without --apply.

Files hold private text: the output directory is created for the owner only, and must not be in a repository.
Run it with the runtime's Python. The backup keeps the whole row; a rollback restores the document, its
grounding and its watermark, so that later refreshes read again what arrived in between.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = Path.home() / ".evolving-profile"


class NoModel:
    """Stands in for the recall models the engine would load at start; nothing here recalls."""

    provider_name = "none"
    blocking_init = False

    async def initialize(self) -> None: ...

    def load(self) -> None: ...


def load_environment(env_file: Path) -> None:
    """The service's settings, read by a shell because the file is written for one."""
    if not env_file.is_file():
        raise SystemExit(f"no such settings file: {env_file}")
    out = subprocess.run(
        ["/bin/zsh", "-c", 'set -a; source "$1"; env -0', "-", str(env_file)], check=True, capture_output=True
    )
    for item in out.stdout.decode().split("\0"):
        name, _, value = item.partition("=")
        if name.startswith("EVOLVING_PROFILE_"):
            os.environ[name] = value
    # As the worker does: the running API computes the vectors, so no model is loaded here.
    os.environ.setdefault("EVOLVING_PROFILE_API_ENCODER_URL", "http://127.0.0.1:12088")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")


async def open_engine():
    from evolving_profile_api.engine.memory_engine import MemoryEngine
    from evolving_profile_api.engine.task_backend import WorkerTaskBackend

    engine = MemoryEngine(
        run_migrations=False,
        skip_llm_verification=True,
        cross_encoder=NoModel(),
        query_analyzer=NoModel(),
        task_backend=WorkerTaskBackend(),
        pool_min_size=1,
        pool_max_size=2,
    )
    await engine.initialize()
    await engine._maintenance_loop.stop()  # housekeeping belongs to the services
    return engine


def write_private(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def fingerprint(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


async def read_row(conn, bank: str, model_id: str) -> dict | None:
    """The whole row, as JSON. The vector is text in it, which is how PostgreSQL reads it back."""
    raw = await conn.fetchval("SELECT to_jsonb(m)::text FROM mental_models m WHERE bank_id = $1 AND id = $2", bank, model_id)
    return json.loads(raw) if raw else None


async def refresh_running(conn, bank: str, model_id: str) -> bool:
    return bool(
        await conn.fetchval(
            "SELECT count(*) FROM async_operations WHERE bank_id = $1 AND operation_type = 'refresh_mental_model'"
            " AND status = 'processing' AND task_payload->>'mental_model_id' = $2",
            bank,
            model_id,
        )
    )


async def targets(conn, ids: list[str]) -> list[dict]:
    rows = await conn.fetch(
        "SELECT id, bank_id, max_tokens, content FROM mental_models"
        " WHERE CASE WHEN $1::text[] = '{}' THEN trigger->>'mode' = 'delta' ELSE id = ANY($1::text[]) END ORDER BY id",
        ids,
    )
    missing = set(ids) - {r["id"] for r in rows}
    if missing:
        raise SystemExit(f"no such mental model: {', '.join(sorted(missing))}")
    return [dict(r) for r in rows]


async def preview(engine, context, row: dict, out: Path) -> dict | None:
    """Compact one stored document into files. None when the result was refused."""
    from evolving_profile_api.engine.reflect.compaction import CompactionError

    try:
        result = await engine.preview_mental_model_compaction(row["bank_id"], row["id"], request_context=context)
    except CompactionError as error:
        print(f"{row['id']}: refused, nothing kept: {error}")
        return None
    data = {
        "id": row["id"],
        "bank_id": row["bank_id"],
        "source_sha256": fingerprint(row["content"]),
        "markdown": result.markdown,
        "structure": result.document.model_dump(),
        "cited_ids": sorted(result.cited_ids),
        "receipt": result.receipt(),
    }
    write_private(out / f"{row['id']}.preview.md", result.markdown)
    write_private(out / f"{row['id']}.preview.json", json.dumps(data, ensure_ascii=False))
    print(
        f"{row['id']}: {len(row['content'])} -> {len(result.markdown)} characters,"
        f" {result.tokens_before} -> {result.tokens_after} tokens, {result.calls} calls"
    )
    return data


def saved_preview(row: dict, out: Path) -> dict | None:
    path = out / f"{row['id']}.preview.json"
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if data["bank_id"] != row["bank_id"] or data["source_sha256"] != fingerprint(row["content"]):
        print(f"{row['id']}: the document changed since the preview; compacting it again")
        return None
    return data


async def apply(engine, context, row: dict, out: Path) -> bool:
    from evolving_profile_api.engine.reflect.compaction import grounding_after_compaction

    data = saved_preview(row, out) or await preview(engine, context, row, out)
    if data is None:
        return False
    async with engine._pool.acquire() as conn:
        busy = await refresh_running(conn, row["bank_id"], row["id"])
        full = await read_row(conn, row["bank_id"], row["id"])
    if busy or full is None or fingerprint(full["content"]) != data["source_sha256"]:
        print(f"{row['id']}: skipped, a refresh is running or just finished; run again")
        return False
    backup = out / f"{row['id']}.backup-{datetime.now():%Y%m%d-%H%M%S}.json"
    write_private(backup, json.dumps(full, ensure_ascii=False))
    if json.loads(backup.read_text(encoding="utf-8")) != full:
        raise SystemExit(f"{row['id']}: the backup does not read back as written; nothing was changed")
    grounding = dict(full.get("reflect_response") or {})
    grounding["based_on"] = grounding_after_compaction(grounding.get("based_on"), set(data["cited_ids"]))
    grounding["compaction"] = data["receipt"]
    await engine.update_mental_model(
        row["bank_id"],
        row["id"],
        content=data["markdown"],
        structured_content=data["structure"],
        reflect_response=grounding,
        request_context=context,
    )
    print(f"{row['id']}: stored; backup {backup}")
    return await verify(engine, row["bank_id"], row["id"], data["markdown"])


async def rollback(engine, context, path: Path) -> bool:
    full = json.loads(path.read_text(encoding="utf-8"))
    seen = full.get("last_memory_seen_at")
    done = await engine.update_mental_model(
        full["bank_id"],
        full["id"],
        content=full["content"],
        structured_content=full["structured_content"],
        reflect_response=full["reflect_response"],
        refresh_watermark=datetime.fromisoformat(seen) if seen else None,
        request_context=context,
    )
    if done is None:
        print(f"{full['id']}: no such mental model any more")
        return False
    print(f"{full['id']}: put back ({len(full['content'])} characters)")
    return await verify(engine, full["bank_id"], full["id"], full["content"])


async def verify(engine, bank: str, model_id: str, expected: str) -> bool:
    """The stored columns are one document: the next delta edits the structure, not the markdown."""
    from evolving_profile_api.engine.reflect.structured_doc import StructuredDocument, render_document

    async with engine._pool.acquire() as conn:
        row = await read_row(conn, bank, model_id)
    rendered = render_document(StructuredDocument.model_validate(row["structured_content"])) if row["structured_content"] else expected
    good = row["content"] == expected and rendered.strip() == expected.strip() and row["embedding"] is not None
    print(f"{model_id}: {'verified' if good else 'MISMATCH between content, structured_content and embedding'}")
    return good


async def run(args: argparse.Namespace) -> int:
    from evolving_profile_api.engine.reflect.compaction import document_ceiling
    from evolving_profile_api.engine.reflect.tokenization import count_cl100k_tokens
    from evolving_profile_api.models import RequestContext

    engine = await open_engine()
    context = RequestContext(internal=True)
    try:
        async with engine._pool.acquire() as conn:
            database = await conn.fetchval("SELECT current_database()")
            if database != args.database:
                raise SystemExit(f"connected to {database!r}, expected {args.database!r}; nothing was done")
            rows = [] if args.rollback else await targets(conn, args.id)
        if args.rollback:
            return 0 if await rollback(engine, context, args.rollback) else 1
        args.out.mkdir(parents=True, exist_ok=True, mode=0o700)
        failed = 0
        for row in rows:
            tokens = count_cl100k_tokens(row["content"])
            ceiling = document_ceiling(row["max_tokens"]) or 2 * row["max_tokens"]
            if tokens <= ceiling:
                print(f"{row['id']}: {tokens} tokens, within its ceiling of {ceiling}; left alone")
                continue
            step = apply if args.apply else preview
            failed += not await step(engine, context, row, args.out)
        if not args.apply:
            print(f"preview only; read {args.out}/*.preview.md, then run again with --apply")
        return 1 if failed else 0
    finally:
        await engine.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--id", action="append", default=[], help="a mental model id; repeatable")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="store the result (default: preview)")
    mode.add_argument("--rollback", type=Path, metavar="FILE", help="put a backup back")
    parser.add_argument("--out", type=Path, default=STATE / "backups" / "mental-model-slim", help="previews and backups")
    parser.add_argument("--database", default="evolving_profile", help="refuse to run against any other database")
    parser.add_argument("--env-file", type=Path, default=STATE / "profiles" / "evolving-profile-api.env")
    args = parser.parse_args()
    load_environment(args.env_file)
    sys.path.insert(0, str(ROOT / "api"))
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
