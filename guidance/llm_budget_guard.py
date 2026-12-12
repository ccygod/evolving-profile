"""Daily-token-budget guard for scripts that call the model endpoint directly.

The API process meters every call it makes (``llm_requests``) and pauses background work when the
daily budget is spent. Guidance scripts run as separate processes and call ``/chat/completions``
themselves, so none of that applied to them: one rebuild loop sent about 15,000 requests a day
without being counted or ever paused. Use ``guarded_urlopen`` in place of ``urllib.request.urlopen``
for a model call and it will

* ask the API for today's budget first and raise ``BudgetPaused`` when background work must wait
  (fail open: if the API cannot be reached the call goes ahead, a monitoring fault must not stop work);
* write the response's token usage to a local usage log that the API adds to the same daily total,
  so every consumer shares one budget.

Interactive callers pass ``background=False``: they are counted but never paused.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

STATE_ROOT = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT", str(Path.home() / ".evolving-profile")))
USAGE_LOG = Path(os.environ.get("EVOLVING_PROFILE_OFFLEDGER_LLM_USAGE", str(STATE_ROOT / "state" / "offledger-llm-usage.jsonl")))
BUDGET_URL = os.environ.get("EVOLVING_PROFILE_SOURCE_API_URL", "http://127.0.0.1:12088").rstrip("/") + "/v1/default/daily-token-budget"
# Background work stops at the "downgrade" tier or above; the API's own patient work does the same.
PAUSE_TIERS = tuple(t for t in os.environ.get("EVOLVING_PROFILE_OFFLEDGER_PAUSE_TIERS", "downgrade,hard_cap").split(",") if t)
EX_TEMPFAIL = 75  # exit status a script uses to say "paused, try again later"
_TIER_CACHE_SECONDS = 30.0
_MAX_LOG_BYTES = 4 * 1024 * 1024
_lock = threading.Lock()
_tier_cache: dict = {"at": 0.0, "tier": None}


class BudgetPaused(RuntimeError):
    """Today's token budget is spent far enough that background model calls must wait."""

    def __init__(self, tier: str):
        super().__init__(f"daily token budget is at '{tier}': background model calls are paused until it resets")
        self.tier = tier


def budget_tier(*, force: bool = False, fetch=None) -> str | None:
    """Current effective tier ("ok", "warn", "downgrade", "hard_cap"), or None if unknown."""
    now = time.monotonic()
    with _lock:
        if not force and now - _tier_cache["at"] < _TIER_CACHE_SECONDS:
            return _tier_cache["tier"]
    try:
        if fetch is not None:
            body = fetch()
        else:
            with urllib.request.urlopen(BUDGET_URL, timeout=3) as response:
                body = json.loads(response.read())
        tier = str(body.get("effective_tier") or "") or None if body.get("enabled", True) else None
    except Exception:
        tier = None
    with _lock:
        _tier_cache.update(at=now, tier=tier)
    return tier


def ensure_background_allowed(*, fetch=None) -> None:
    tier = budget_tier(fetch=fetch)
    if tier in PAUSE_TIERS:
        raise BudgetPaused(tier)


def record_usage(scope: str, model: str | None, usage: dict | None, *, status: str = "ok", path: Path | None = None) -> None:
    """Append one call to the usage log. Never raises: accounting must not break the work it measures."""
    usage = usage or {}
    line = json.dumps({
        "at": datetime.now(timezone.utc).isoformat(), "scope": scope, "model": model, "status": status,
        "prompt_tokens": int(usage.get("prompt_tokens") or 0), "completion_tokens": int(usage.get("completion_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens") or (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)),
    }, ensure_ascii=False, separators=(",", ":")) + "\n"
    target = path or USAGE_LOG
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with _lock:
            if target.exists() and target.stat().st_size > _MAX_LOG_BYTES:
                _trim(target)
            fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
    except OSError:
        pass


def _trim(path: Path) -> None:
    """Keep only the last two days; the API reads today's lines only."""
    cutoff = time.time() - 2 * 86400
    kept = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            if datetime.fromisoformat(json.loads(raw)["at"]).timestamp() >= cutoff:
                kept.append(raw)
        except Exception:
            continue
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    os.replace(tmp, path)


class _MeteredResponse:
    """Wraps an HTTP response so the first read of its JSON body is recorded as usage."""

    def __init__(self, response, scope: str, path: Path | None):
        self._response, self._scope, self._path, self._recorded = response, scope, path, False

    def read(self, *args):
        data = self._response.read(*args)
        if not self._recorded:
            self._recorded = True
            usage, model = None, None
            try:
                body = json.loads(data)
                usage, model = body.get("usage"), body.get("model")
            except Exception:
                pass
            record_usage(self._scope, model, usage, path=self._path)
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._response.close()
        return False

    def __getattr__(self, name):
        return getattr(self._response, name)


def guarded_urlopen(request, timeout=None, *, scope: str = "direct", background: bool = True,
                    path: Path | None = None, opener=None):
    """``urllib.request.urlopen`` for a model call, with budget check and usage accounting."""
    if background:
        ensure_background_allowed()
    try:
        response = (opener or urllib.request.urlopen)(request, timeout=timeout)
    except Exception:
        record_usage(scope, None, None, status="error", path=path)
        raise
    return _MeteredResponse(response, scope, path)
