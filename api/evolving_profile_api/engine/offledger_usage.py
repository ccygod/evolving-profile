"""Token usage reported by processes that call the model endpoint outside the API.

Guidance scripts append one JSON line per call to a local log (see ``guidance/llm_budget_guard.py``).
The daily budget adds today's lines to what ``llm_requests`` holds, so every consumer shares one
budget. A missing log or a damaged line counts as zero; a log that cannot be opened raises, and the budget
then says that its count is incomplete.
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
                except (ValueError, KeyError, TypeError):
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
    except FileNotFoundError:
        pass
    return {"calls": calls, "total_tokens": tokens, "error_tokens": error_tokens}


def append_usage(
    scope: str,
    model: str | None,
    input_tokens: int,
    output_tokens: int,
    *,
    status: str = "ok",
    caller: str | None = None,
    path: Path | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Append one call in the same line format as ``guidance/llm_budget_guard.record_usage``
    (``extra`` carries the chain-member fields: slot, role, via_fallback).

    For tools that run the API's model wrapper in their own process (their calls never reach
    ``llm_requests``). Never raises.
    """
    row = {
        "at": datetime.now(timezone.utc).isoformat(),
        "scope": scope,
        "caller": caller or scope,
        "priority": "background",
        "model": model,
        "status": status,
        "prompt_tokens": int(input_tokens or 0),
        "completion_tokens": int(output_tokens or 0),
        "total_tokens": int(input_tokens or 0) + int(output_tokens or 0),
    }
    if extra:
        row.update(extra)
    line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
    target = path or usage_log_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        pass


class OffLedgerRecorder:
    """Span recorder that reports every model call of this process to the off-ledger log, so
    the API's daily budget counts it. Register it with ``tracing.register_span_recorder``."""

    def __init__(self, caller: str, path: Path | None = None) -> None:
        self.caller = caller
        self.path = path
        self.calls = 0
        self.tokens = 0

    def record_llm_call(
        self, model: Any = None, scope: Any = None, input_tokens: int = 0, output_tokens: int = 0, error: Any = None, **_: Any
    ) -> None:
        extra: dict[str, Any] = {}
        try:
            from .llm_trace import current_member_context

            member = current_member_context()
            if member:
                extra = {"slot": member["slot"], "role": member["role"], "via_fallback": member["via_fallback"]}
        except Exception:
            pass
        self.calls += 1
        self.tokens += int(input_tokens or 0) + int(output_tokens or 0)
        append_usage(
            str(scope or self.caller),
            str(model) if model else None,
            int(input_tokens or 0),
            int(output_tokens or 0),
            status="error" if error is not None else "ok",
            caller=self.caller,
            path=self.path,
            extra=extra or None,
        )
