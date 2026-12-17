"""Shared helpers for the review-fix tests of the supersession chain (2026-12-17). Fictional data."""

import importlib.util
import json
import sys
import uuid
from pathlib import Path

from evolving_profile_api.engine.memories.supersession_store import apply_supersession
from evolving_profile_api.engine.task_backend import fq_table


async def sup(conn, uid):
    v = await conn.fetchval(f"SELECT superseded_by_id FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(uid))
    return str(v) if v else None


async def meta(conn, uid):
    v = await conn.fetchval(f"SELECT metadata FROM {fq_table('memory_units')} WHERE id = $1", uuid.UUID(uid))
    return json.loads(v) if isinstance(v, str) else dict(v or {})


async def sup_write(conn, bank, old, new, batch, when=None):
    async with conn.transaction():
        return await apply_supersession(
            conn, fq_table, bank_id=bank, old_id=old, new_id=new, new_known_at=when,
            reason="r", basis="b", decided_by="test", batch_id=batch,
        )


def load_tool(name):
    path = Path(__file__).resolve().parent.parent / "tools" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_tool_review", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses in the tool look their module up
    spec.loader.exec_module(module)
    return module
