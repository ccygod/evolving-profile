"""Token usage reported by processes that call the model endpoint outside the API.

Guidance scripts append one JSON line per call to a local log (see ``guidance/llm_budget_guard.py``).
The daily budget adds today's lines to what ``llm_requests`` holds, so every consumer shares one
budget. Reading never raises: a damaged or missing log counts as zero rather than blocking the guard.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def usage_log_path() -> Path:
    configured = os.environ.get("EVOLVING_PROFILE_OFFLEDGER_LLM_USAGE")
    if configured:
        return Path(configured).expanduser()
    root = os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or str(Path.home() / ".evolving-profile")
    return Path(root) / "state" / "offledger-llm-usage.jsonl"


def usage_since(day_start_utc: datetime, path: Path | None = None) -> dict[str, Any]:
    """Calls and tokens logged at or after ``day_start_utc`` (timezone-aware)."""
    target = path or usage_log_path()
    calls = tokens = error_tokens = 0
    try:
        with target.open("r", encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                try:
                    row = json.loads(raw)
                    at = datetime.fromisoformat(row["at"])
                except Exception:
                    continue
                if at.tzinfo is None:
                    at = at.replace(tzinfo=timezone.utc)
                if at < day_start_utc:
                    continue
                total = int(row.get("total_tokens") or 0)
                calls += 1
                tokens += total
                if row.get("status") == "error":
                    error_tokens += total
    except OSError:
        pass
    return {"calls": calls, "total_tokens": tokens, "error_tokens": error_tokens}
