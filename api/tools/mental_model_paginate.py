#!/usr/bin/env python3
"""Mental models -> entry-level, paged structure (EP 7.0 M2, E4). Dry-run by default; no model.

For every mental model: load its structure (``structured_content``, or a lossless split of the
stored markdown on headings and blank lines), cut it into pages of at most 10 000 characters
and count entries. The dry run reports, per model, the pages, entries, the largest page, and
whether the stored structure still renders to the stored markdown.

``--apply`` writes the structure back with entry metadata initialised (``confirmed_at`` = the
model's last refresh; ``sources`` stay empty — the stored grounding is per document, not per
entry, and is attributed entry by entry from the next refresh on). The rendered markdown is not
touched. Every row is first written whole (content, structured_content, reflect_response) to
``--backup``; ``--restore BACKUP`` puts those values back.

    python tools/mental_model_paginate.py --bank-id BANK                       # dry run
    python tools/mental_model_paginate.py --bank-id BANK --apply --backup mm-backup.json
    python tools/mental_model_paginate.py --bank-id BANK --restore mm-backup.json
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

import asyncpg

from evolving_profile_api.engine.reflect.mm_pages import PAGE_MAX_CHARS, count_entries, paginate
from evolving_profile_api.engine.reflect.structured_doc import render_document, structured_document_from_stored


def _json(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def plan_model(row: dict) -> dict:
    """Pure: the pages and entries one mental model would have."""
    stored = _json(row.get("structured_content"))
    content = row.get("content") or ""
    doc = structured_document_from_stored(stored if isinstance(stored, dict) else None, content)
    pages = paginate(doc)
    rendered = render_document(doc)
    return {
        "id_hash": hashlib.md5(str(row["id"]).encode()).hexdigest()[:8],
        "chars": len(content),
        "pages": len(pages),
        "max_page_chars": max((p.chars for p in pages), default=0),
        "over_limit_pages": sum(1 for p in pages if p.chars > PAGE_MAX_CHARS),
        "continued_pages": sum(1 for p in pages if p.continued),
        "structure_source": "structured_content" if isinstance(stored, dict) and stored.get("version") == doc.version else "markdown_split",
        "renders_to_stored_markdown": rendered.strip() == content.strip(),
        **count_entries(doc),
        "_doc": doc,
    }


async def run(args) -> dict:
    if (args.apply or args.restore) and not args.expect_db:
        raise SystemExit("--expect-db is required with --apply / --restore (name the database you mean to write)")
    conn = await asyncpg.connect(args.dsn)
    try:
        db = await conn.fetchval("select current_database()")
        if args.expect_db and db != args.expect_db:
            raise SystemExit(f"current_database() is {db!r}, expected {args.expect_db!r}")
        if args.restore:
            saved = json.loads(Path(args.restore).read_text(encoding="utf-8"))
            async with conn.transaction():
                for r in saved["rows"]:
                    await conn.execute(
                        "UPDATE mental_models SET content = $3, structured_content = $4::jsonb, reflect_response = $5::jsonb "
                        "WHERE bank_id = $1 AND id = $2",
                        r["bank_id"], r["id"], r["content"],
                        json.dumps(r["structured_content"]) if r["structured_content"] is not None else None,
                        json.dumps(r["reflect_response"]) if r["reflect_response"] is not None else None,
                    )
            return {"database": db, "restored": len(saved["rows"])}
        if not args.apply:
            await conn.execute("SET default_transaction_read_only = on")
        rows = [
            dict(r)
            for r in await conn.fetch(
                "SELECT id, bank_id, content, structured_content, reflect_response, last_refreshed_at "
                "FROM mental_models WHERE bank_id = $1 ORDER BY length(content) DESC",
                args.bank_id,
            )
        ]
        plans = [plan_model(r) for r in rows]
        report = {
            "database": db,
            "mode": "apply" if args.apply else "dry-run",
            "models": [{k: v for k, v in p.items() if k != "_doc"} for p in plans],
            "totals": {
                "models": len(plans),
                "pages": sum(p["pages"] for p in plans),
                "entries": sum(p["entries"] for p in plans),
                "models_over_10k_chars": sum(1 for p in plans if p["chars"] > PAGE_MAX_CHARS),
                "pages_over_limit": sum(p["over_limit_pages"] for p in plans),
            },
        }
        if args.apply:
            if not args.backup:
                raise SystemExit("--apply needs --backup FILE")
            Path(args.backup).write_text(
                json.dumps(
                    {
                        "rows": [
                            {
                                "id": r["id"],
                                "bank_id": r["bank_id"],
                                "content": r["content"],
                                "structured_content": _json(r["structured_content"]),
                                "reflect_response": _json(r["reflect_response"]),
                            }
                            for r in rows
                        ]
                    },
                    ensure_ascii=False,
                    default=str,
                ),
                encoding="utf-8",
            )
            async with conn.transaction():
                for r, p in zip(rows, plans):
                    doc = p["_doc"]
                    when = r["last_refreshed_at"].isoformat() if r["last_refreshed_at"] else None
                    for section in doc.sections:
                        for block in section.blocks:
                            block.confirmed_at = block.confirmed_at or when
                    await conn.execute(
                        "UPDATE mental_models SET structured_content = $3::jsonb WHERE bank_id = $1 AND id = $2",
                        r["bank_id"], r["id"], doc.model_dump_json(),
                    )
            report["backup"] = str(args.backup)
        return report
    finally:
        await conn.close()


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dsn", default=os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL"))
    p.add_argument("--expect-db", default=None)
    p.add_argument("--bank-id", required=True)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--restore", default=None, metavar="BACKUP")
    p.add_argument("--backup", default=None)
    return p.parse_args(argv)


def main(argv=None) -> None:
    print(json.dumps(asyncio.run(run(parse_args(argv))), ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    sys.exit(main())
