"""Daily token budget evaluator and 3-tier backpressure guard."""

from __future__ import annotations

import json
import logging
import os
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo  # noqa: F401

from .ep_time import tz as _ep_tz

from .db_utils import acquire_with_retry
from .memory_engine import fq_table

logger = logging.getLogger(__name__)

DEFAULT_WARN_TOKENS = 8_000_000
DEFAULT_DOWNGRADE_TOKENS = 15_000_000
DEFAULT_HARD_CAP_TOKENS = 25_000_000
_CACHE_TTL_SECONDS = 30.0
_TZ_SHANGHAI = _ep_tz()  # 默认 Asia/Shanghai，可由 EVOLVING_PROFILE_TZ 覆盖

_downgrade_llm_ctx: ContextVar[Any | None] = ContextVar("ep_daily_budget_downgrade_llm", default=None)
_eco_mode_ctx: ContextVar[bool] = ContextVar("ep_daily_budget_eco_mode", default=False)
_cache: dict[str, Any] = {"ts": 0.0, "mtime": None, "result": None}
# The backend of the last evaluation, so code that only sees an LLM call (the model router) can
# consult the same budget without being handed a database handle.
_backend_ref: dict[str, Any] = {"backend": None}
_background_ctx: ContextVar[bool] = ContextVar("ep_daily_budget_background", default=False)
# Share of the *downgrade* line that models acting as fallbacks may spend per day (see multi_llm).
FALLBACK_SHARE_OF_DOWNGRADE = 1 / 3
# eco_same_model: keep the primary, cheaper settings.  local_4b: a local (Ollama/localhost) member only;
# with none configured it behaves as eco_same_model, never as "the last member" (that was a paid fallback).
VALID_DOWNGRADE_MODES = ("eco_same_model", "local_4b")


def get_downgrade_llm_override() -> Any | None:
    return _downgrade_llm_ctx.get()


def set_downgrade_llm_override(llm: Any | None):
    return _downgrade_llm_ctx.set(llm)


def reset_downgrade_llm_override(token: Any) -> None:
    _downgrade_llm_ctx.reset(token)


def is_eco_mode_active() -> bool:
    return bool(_eco_mode_ctx.get())


def set_eco_mode_active(enabled: bool):
    return _eco_mode_ctx.set(bool(enabled))


def reset_eco_mode_active(token: Any) -> None:
    _eco_mode_ctx.reset(token)


def is_background_work() -> bool:
    """Whether the current LLM calls belong to a queued background task (covered by this guard)."""
    return bool(_background_ctx.get())


def set_background_work(enabled: bool):
    return _background_ctx.set(bool(enabled))


def reset_background_work(token: Any) -> None:
    _background_ctx.reset(token)


def fallback_daily_limit() -> int:
    """Most tokens a model may have spent today before it stops serving as a *fallback*.

    Derived from the same settings as the rest of this guard so there is one place to change
    numbers: a share of the downgrade line (a third by default). ``0`` means no cap — when the
    guard is disabled, or when no explicit override and no settings are available. An explicit
    ``EVOLVING_PROFILE_API_LLM_FALLBACK_DAILY_TOKENS`` still wins (``0`` there turns it off).
    """
    raw = os.environ.get("EVOLVING_PROFILE_API_LLM_FALLBACK_DAILY_TOKENS")
    if raw not in (None, ""):
        try:
            return max(0, int(raw))
        except ValueError:
            return 0
    settings, _ = load_daily_budget_settings()
    if not settings.get("enabled", True):
        return 0
    return int(settings["downgrade_tokens"] * FALLBACK_SHARE_OF_DOWNGRADE)


def _runtime_settings_path() -> Path:
    explicit = os.environ.get("EVOLVING_PROFILE_RUNTIME_SETTINGS")
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".evolving-profile/config/runtime-settings.json"


# The limits read last, kept for the time the settings file cannot be read.
_last_settings: dict[str, Any] = {}
_DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "warn_tokens": DEFAULT_WARN_TOKENS,
    "downgrade_tokens": DEFAULT_DOWNGRADE_TOKENS,
    "hard_cap_tokens": DEFAULT_HARD_CAP_TOKENS,
    "downgrade_mode": "eco_same_model",
    "bypass_date": "",
}


def load_daily_budget_settings(path: Path | None = None) -> tuple[dict[str, Any], float | None]:
    target = path or _runtime_settings_path()
    try:
        st = target.stat()
        mtime = st.st_mtime
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        if not isinstance(exc, FileNotFoundError):  # a missing file means defaults; an unreadable one must not reset the limits
            logger.error("daily token limits unreadable (%s: %s); keeping the last ones read", type(exc).__name__, exc)
            return {**(_last_settings or _DEFAULT_SETTINGS), "unreadable": True}, None
        return dict(_DEFAULT_SETTINGS), None
    cfg = raw.get("daily_token_budget") if isinstance(raw, dict) else None
    if not isinstance(cfg, dict):
        cfg = {}
    warn = max(100_000, int(cfg.get("warn_tokens") or DEFAULT_WARN_TOKENS))
    downgrade = max(warn, int(cfg.get("downgrade_tokens") or DEFAULT_DOWNGRADE_TOKENS))
    hard_cap = max(downgrade, int(cfg.get("hard_cap_tokens") or DEFAULT_HARD_CAP_TOKENS))
    mode = str(cfg.get("downgrade_mode") or "eco_same_model").strip()
    if mode not in VALID_DOWNGRADE_MODES:
        mode = "eco_same_model"
    settings = {
        "enabled": bool(cfg.get("enabled", True)),
        "warn_tokens": warn,
        "downgrade_tokens": downgrade,
        "hard_cap_tokens": hard_cap,
        "downgrade_mode": mode,
        "bypass_date": str(cfg.get("bypass_date") or "").strip(),
    }
    _last_settings.clear()
    _last_settings.update(settings)
    return settings, mtime


def evaluate_budget_state(
    today_tokens: int,
    settings: dict[str, Any],
    *,
    today_str: str | None = None,
    today_calls: int = 0,
    today_error_tokens: int = 0,
) -> dict[str, Any]:
    """Evaluate 3-tier budget status purely from today's token count and settings."""
    local_date = today_str or datetime.now(_TZ_SHANGHAI).strftime("%Y-%m-%d")
    enabled = bool(settings.get("enabled", True))
    warn_tokens = max(100_000, int(settings.get("warn_tokens") or DEFAULT_WARN_TOKENS))
    downgrade_tokens = max(warn_tokens, int(settings.get("downgrade_tokens") or DEFAULT_DOWNGRADE_TOKENS))
    hard_cap_tokens = max(downgrade_tokens, int(settings.get("hard_cap_tokens") or DEFAULT_HARD_CAP_TOKENS))
    bypass_date = str(settings.get("bypass_date") or "").strip()
    downgrade_mode = str(settings.get("downgrade_mode") or "eco_same_model").strip()
    if downgrade_mode not in VALID_DOWNGRADE_MODES:
        downgrade_mode = "eco_same_model"
    bypass_active = bool(bypass_date and bypass_date == local_date)

    tokens = max(0, int(today_tokens))
    if tokens >= hard_cap_tokens:
        raw_tier = "hard_cap"
    elif tokens >= downgrade_tokens:
        raw_tier = "downgrade"
    elif tokens >= warn_tokens:
        raw_tier = "warn"
    else:
        raw_tier = "ok"

    if not enabled:
        effective_tier = "ok"
    elif bypass_active and raw_tier in ("downgrade", "hard_cap"):
        effective_tier = "warn"
    else:
        effective_tier = raw_tier

    return {
        "enabled": enabled,
        "local_date": local_date,
        "today_tokens": tokens,
        "today_calls": max(0, int(today_calls)),
        "today_error_tokens": max(0, int(today_error_tokens)),
        "warn_tokens": warn_tokens,
        "downgrade_tokens": downgrade_tokens,
        "hard_cap_tokens": hard_cap_tokens,
        "downgrade_mode": downgrade_mode,
        "bypass_date": bypass_date,
        "bypass_active": bypass_active,
        "raw_tier": raw_tier,
        "effective_tier": effective_tier,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


async def get_daily_token_budget(backend: Any, *, force_refresh: bool = False) -> dict[str, Any]:
    """Query today's token usage from llm_requests and evaluate the 3-tier budget."""
    settings, mtime = load_daily_budget_settings()
    if backend is not None:
        _backend_ref["backend"] = backend
    now_mono = time.monotonic()
    if (
        not force_refresh
        and _cache["result"] is not None
        and _cache["mtime"] == mtime
        and (now_mono - float(_cache["ts"])) < _CACHE_TTL_SECONDS
    ):
        return _cache["result"]

    local_now = datetime.now(_TZ_SHANGHAI)
    day_start_utc = local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    today_tokens = 0
    today_calls = 0
    today_error_tokens = 0
    # What could not be counted. Calls still go through (the guard must not stop work by itself), but the
    # answer says so and scripts/ep-health-watch.py reports it.
    incomplete = ["limits"] if settings.get("unreadable") else []
    if backend is not None:
        try:
            table = fq_table("llm_requests")
            async with acquire_with_retry(backend) as conn:
                row = await conn.fetchrow(
                    f"""
                    SELECT COUNT(*) AS calls,
                           COALESCE(SUM(total_tokens), 0) AS total_tokens,
                           COALESCE(SUM(total_tokens) FILTER (WHERE status = 'error'), 0) AS error_tokens
                    FROM {table}
                    WHERE started_at >= $1
                    """,
                    day_start_utc,
                )
            if row is not None:
                today_calls = int(row["calls"] or 0)
                today_tokens = int(row["total_tokens"] or 0)
                today_error_tokens = int(row["error_tokens"] or 0)
        except Exception:
            logger.warning("daily token budget: today's calls could not be counted", exc_info=True)
            incomplete.append("model calls of the API")
            if _cache["result"] is not None:
                return {**_cache["result"], "incomplete": incomplete}

    # Scripts outside this process (guidance rebuilds and the like) report their own usage; they
    # share the same daily budget instead of running beside it unmetered.
    try:
        from .offledger_usage import usage_since

        outside = usage_since(day_start_utc)
        today_tokens += outside["total_tokens"]
        today_calls += outside["calls"]
        today_error_tokens += outside["error_tokens"]
    except Exception:
        logger.warning("daily token budget: calls made outside the API could not be counted", exc_info=True)
        incomplete.append("model calls made outside the API")

    result = evaluate_budget_state(
        today_tokens,
        settings,
        today_str=local_now.strftime("%Y-%m-%d"),
        today_calls=today_calls,
        today_error_tokens=today_error_tokens,
    )
    if incomplete:
        result["incomplete"] = incomplete
    _cache["ts"] = now_mono
    _cache["mtime"] = mtime
    _cache["result"] = result
    return result


async def current_budget_state() -> dict[str, Any] | None:
    """Today's budget state for code that has no backend handle; ``None`` when not yet known.

    Served from the 30 s cache, so consulting it before every LLM call costs at most one query
    per half minute. It never raises: an unreadable budget must not stop a call by itself.
    """
    backend = _backend_ref["backend"]
    if backend is None:
        return None
    try:
        return await get_daily_token_budget(backend)
    except Exception:
        logger.warning("daily token budget unknown; the call goes ahead", exc_info=True)
        return None
