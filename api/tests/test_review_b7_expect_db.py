"""B7: write modes of the three DB tools require --expect-db.

Review / acceptance fixes, 2026-12-17. Fictional data; test pg0 instance.
"""

import pytest


from .review_fix_helpers import load_tool


# --------------------------------------------------------------------------- B7


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,argv",
    [
        ("supersession_backfill", ["--bank-id", "x", "--apply", "duplicates"]),
        ("supersession_backfill", ["--bank-id", "x", "--rollback", "B"]),
        ("failure_ledger", ["--apply"]),
        ("failure_ledger", ["--undo"]),
        ("mental_model_paginate", ["--bank-id", "x", "--apply"]),
        ("mental_model_paginate", ["--bank-id", "x", "--restore", "f.json"]),
    ],
)
async def test_b7_write_modes_require_expect_db(name, argv):
    tool = load_tool(name)
    # an unreachable DSN: the refusal must come before any connection attempt
    args = tool.parse_args(["--dsn", "postgresql://u:p@127.0.0.1:1/none", *argv])
    with pytest.raises(SystemExit) as exc:
        await tool.run(args)
    assert "--expect-db is required" in str(exc.value)
