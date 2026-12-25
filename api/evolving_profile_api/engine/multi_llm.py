"""Multi-LLM routing: failover and (weighted) round-robin across N providers.

``MultiLLMProvider`` wraps an ordered list of :class:`LLMProvider` members and a
:class:`~evolving_profile_api.config.LLMStrategyConfig`, exposing the same public surface
as a single ``LLMProvider`` so it drops into every existing call path (including
``with_config()`` / ``ConfiguredLLMProvider``).

Member 0 is the **primary** (the operation's unindexed/base LLM); members 1..N are
the indexed extras (``EVOLVING_PROFILE_API_<OP>LLM_<n>_*``). Each member keeps its own
internal retry budget, so we only advance to the next member after a member has
exhausted its retries and raised.

Strategies:
- ``failover``: try members in declared order ``[0..N]``.
- ``round-robin``: rotate the starting member per request (optionally weighted),
  then fall through the remaining members on error.

Batch retain runs on the **first batch-capable member** in declared order (see
``batch_provider_impl``), which need not be the primary; once selected, the whole
batch lifecycle stays on that member and does not fail over. Every other direct
``_provider_impl`` access still resolves to the primary via attribute passthrough
— failover/round-robin apply to the interactive ``call`` / ``call_with_tools``
paths.
"""

import asyncio
import atexit
import contextlib
import contextvars
import datetime
import json
import logging
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..config import LLM_STRATEGY_FAILOVER, LLMStrategyConfig
from ..file_lock import lock_exclusive
from .llm_interface import ProviderRateLimitResetError
from .llm_trace import reset_member_context, set_member_context
from .llm_wrapper import LLMProvider, OutputTooLongError

if TYPE_CHECKING:
    from .llm_interface import LLMInterface
    from .llm_wrapper import ConfiguredLLMProvider, LLMToolCallResult

logger = logging.getLogger(__name__)


# ── fallback guard rails ───────────────────────────────────────────────────────
#
# A fallback member exists to cover a primary that is *unavailable*. Two situations make
# it burn tokens without covering anything:
#
# 1. The primary timed out because the request is too big for it (a gateway cuts the
#    call at ~100 s). A smaller model with a smaller output cap fails the same request
#    too, and for operations that already halve the input on failure (consolidation)
#    the right response is to shrink and retry on the primary, not to re-send the same
#    oversized request elsewhere. ``..._NO_FAILOVER_ON_TIMEOUT_SCOPES`` lists the scope
#    prefixes for which a timeout is surfaced instead of failed over.
# 2. The fallback account has a quota of its own. ``..._FALLBACK_DAILY_TOKENS`` is the
#    most tokens (all uses, input + output) a member may have spent on the current local
#    day before it stops being used *as a fallback*. A member serving as an operation's
#    own primary is never gated, so a cap cannot take a primary offline. 0 / unset means
#    no cap.
ENV_NO_FAILOVER_TIMEOUT_SCOPES = "EVOLVING_PROFILE_API_LLM_NO_FAILOVER_ON_TIMEOUT_SCOPES"
DEFAULT_NO_FAILOVER_TIMEOUT_SCOPES = "consolidation"
ENV_FALLBACK_DAILY_TOKENS = "EVOLVING_PROFILE_API_LLM_FALLBACK_DAILY_TOKENS"
ENV_TOKEN_LEDGER_PATH = "EVOLVING_PROFILE_API_LLM_TOKEN_LEDGER_PATH"

_TIMEOUT_STATUS_CODES = frozenset({408, 504, 524})
_TIMEOUT_CLASS_NAMES = frozenset({"APITimeoutError", "ReadTimeout", "ConnectTimeout", "TimeoutException"})


def _is_timeout(exc: BaseException) -> bool:
    """Whether ``exc`` means the provider (or its gateway) ran out of time."""
    if isinstance(exc, TimeoutError | asyncio.TimeoutError):
        return True
    if getattr(exc, "status_code", None) in _TIMEOUT_STATUS_CODES:
        return True
    return type(exc).__name__ in _TIMEOUT_CLASS_NAMES


def _timeout_is_input_shaped(scope: str, exc: BaseException) -> bool:
    prefixes = tuple(
        part.strip()
        for part in os.environ.get(ENV_NO_FAILOVER_TIMEOUT_SCOPES, DEFAULT_NO_FAILOVER_TIMEOUT_SCOPES).split(",")
        if part.strip()
    )
    return bool(prefixes) and scope.startswith(prefixes) and _is_timeout(exc)


class TokenLedger:
    """Tokens spent per ``provider/model`` today (local date), optionally persisted.

    Registered as a span recorder, so every LLM call — success or failure, any member —
    lands here through the same chokepoint that feeds ``llm_requests``. With a path the
    count is shared by every process that points at the same file (the API server and the
    worker both call models): each process adds only its own delta under a file lock, so
    neither overwrites the other, and a flush also brings the other processes' spend back
    in. Without a path it is per-process.
    """

    FLUSH_SECONDS = 5.0

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        self._day = self._today()
        self._tokens: dict[str, int] = {}
        self._pending: dict[str, int] = {}
        self._last_flush = 0.0
        self.flush()  # pick up what other processes already spent today

    @staticmethod
    def _today() -> str:
        from .ep_time import today as _ep_today

        return _ep_today().isoformat()

    @staticmethod
    def key(provider: Any, model: Any) -> str:
        return f"{provider}/{model}"

    def _roll(self) -> None:
        today = self._today()
        if today != self._day:
            self._day, self._tokens, self._pending = today, {}, {}

    @staticmethod
    def _read(path: Path, day: str) -> dict[str, int]:
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved.get("day") == day and isinstance(saved.get("tokens"), dict):
                return {str(k): int(v) for k, v in saved["tokens"].items()}
        except (OSError, ValueError, TypeError):
            pass
        return {}

    def flush(self) -> None:
        if not self._path:
            return
        with self._lock:
            self._roll()
            day, deltas = self._day, dict(self._pending)
            self._pending.clear()
            self._last_flush = time.monotonic()
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(str(self._path) + ".lock", "a+") as lock_file:
                lock_exclusive(lock_file)
                merged = self._read(self._path, day)
                for k, v in deltas.items():
                    merged[k] = merged.get(k, 0) + v
                fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".ledger-")
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(json.dumps({"day": day, "tokens": merged}, sort_keys=True))
                os.replace(tmp, self._path)
        except OSError:  # accounting must never break an LLM call
            logger.debug("token ledger write failed", exc_info=True)
            with self._lock:
                for k, v in deltas.items():
                    self._pending[k] = self._pending.get(k, 0) + v
            return
        with self._lock:
            if self._day == day:
                self._tokens = {k: merged.get(k, 0) + self._pending.get(k, 0) for k in {*merged, *self._pending}}

    def add(self, provider: Any, model: Any, tokens: int) -> None:
        if tokens <= 0:
            return
        with self._lock:
            self._roll()
            k = self.key(provider, model)
            self._tokens[k] = self._tokens.get(k, 0) + tokens
            self._pending[k] = self._pending.get(k, 0) + tokens
            due = time.monotonic() - self._last_flush >= self.FLUSH_SECONDS
        if due:
            self.flush()

    def used(self, provider: Any, model: Any) -> int:
        with self._lock:
            self._roll()
            stale = time.monotonic() - self._last_flush >= self.FLUSH_SECONDS
        if stale:
            self.flush()  # also refreshes the other processes' share
        with self._lock:
            return self._tokens.get(self.key(provider, model), 0)

    def record_llm_call(self, provider: Any = None, model: Any = None, input_tokens: int = 0, output_tokens: int = 0, **_: Any) -> None:
        self.add(provider, model, int(input_tokens or 0) + int(output_tokens or 0))


_ledger: TokenLedger | None = None
_ledger_lock = threading.Lock()


def get_token_ledger() -> TokenLedger:
    """The process-wide ledger; created and registered as a span recorder on first use."""
    global _ledger
    from ..tracing import register_span_recorder

    with _ledger_lock:
        if _ledger is None:
            _ledger = TokenLedger(os.environ.get(ENV_TOKEN_LEDGER_PATH) or None)
            atexit.register(_ledger.flush)
        register_span_recorder(_ledger)  # idempotent; survives a test or reload that cleared the recorders
        return _ledger


# ── patient primary for background work ───────────────────────────────────────
#
# Scheduled work that nobody is waiting on (a mental-model refresh) should use the primary
# model whenever it can. When the primary is *unavailable* (timeout, 5xx, rate limit, quota,
# connection loss) the right first response is to wait and try the primary again later, not to
# spend the weaker members' tokens at once. Only when the primary has stayed unavailable for
# ``..._PATIENT_MAX_WAIT_SECONDS`` do the later members (auxiliary, then fallback) take over,
# and while they do, the primary is still probed every ``..._PATIENT_RETRY_SECONDS`` so work
# returns to it as soon as it recovers.
#
# This only applies inside ``patient_background_work()`` (the worker wraps tasks listed in
# ``..._PATIENT_TASKS``), so interactive calls such as recall or a manual refresh still fail
# over immediately. Waiting is signalled with :class:`PrimaryRetryLaterError`, a
# ``ProviderRateLimitResetError`` — the engine already turns that into "run this task again at
# <time>" without counting a failure.
ENV_PATIENT_TASKS = "EVOLVING_PROFILE_API_LLM_PATIENT_TASKS"
DEFAULT_PATIENT_TASKS = "refresh_mental_model"
ENV_PATIENT_RETRY_SECONDS = "EVOLVING_PROFILE_API_LLM_PATIENT_RETRY_SECONDS"
ENV_PATIENT_MAX_WAIT_SECONDS = "EVOLVING_PROFILE_API_LLM_PATIENT_MAX_WAIT_SECONDS"
ENV_PATIENT_STATE_PATH = "EVOLVING_PROFILE_API_LLM_PATIENT_STATE_PATH"

_patient_ctx: contextvars.ContextVar[bool] = contextvars.ContextVar("llm_patient_background_work", default=False)


def patient_task_types() -> frozenset[str]:
    return frozenset(
        part.strip() for part in os.environ.get(ENV_PATIENT_TASKS, DEFAULT_PATIENT_TASKS).split(",") if part.strip()
    )


@contextlib.contextmanager
def patient_background_work(active: bool = True):
    """Mark the enclosed LLM calls as non-urgent background work (see the section comment)."""
    token = _patient_ctx.set(bool(active))
    try:
        yield
    finally:
        _patient_ctx.reset(token)


def _env_seconds(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


class PrimaryRetryLaterError(ProviderRateLimitResetError):
    """The primary model is unavailable; retry this background task at ``retry_at``."""


class DailyBudgetPausedError(ProviderRateLimitResetError):
    """The global daily token guard has paused background LLM work; retry at ``retry_at``."""


_BUDGET_PAUSE_SECONDS = 1800


async def _raise_if_budget_pauses_background_work() -> None:
    """Circuit breaker inside a running task.

    The daily token guard is checked when a background task *starts*; a big consolidation or
    refresh would otherwise run on past the cap. Here every LLM call made by a queued background
    task consults the same guard: at the hard cap all such calls pause; at the downgrade line
    patient work (mental-model refresh, which the guard already defers at the start) pauses too.
    """
    from .daily_token_budget import current_budget_state, is_background_work

    if not is_background_work():
        return
    state = await current_budget_state()
    if not state or not state.get("enabled", True):
        return
    tier = state.get("effective_tier")
    if tier == "hard_cap" or (tier == "downgrade" and _patient_ctx.get()):
        raise DailyBudgetPausedError(
            datetime.datetime.fromtimestamp(time.time() + _BUDGET_PAUSE_SECONDS, datetime.timezone.utc),
            f"daily_token_budget_{tier}:{state.get('today_tokens')}/"
            f"{state.get('hard_cap_tokens') if tier == 'hard_cap' else state.get('downgrade_tokens')}",
        )


_OUTAGE_STATUS_CODES = frozenset({401, 402, 403, 408, 429})
_OUTAGE_CLASS_NAMES = frozenset({"APIConnectionError", "ConnectError", "ReadError", "RemoteProtocolError"})


def _is_outage(exc: BaseException) -> bool:
    """Whether ``exc`` says the primary is unavailable, as opposed to this request being bad.

    A 400/404/422 or a schema complaint is about the request and would fail the same way on a
    later try, so it fails over at once; waiting is only for conditions that can clear by themselves.
    """
    if _is_timeout(exc):
        return True
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and (status in _OUTAGE_STATUS_CODES or status >= 500):
        return True
    return isinstance(exc, ConnectionError) or type(exc).__name__ in _OUTAGE_CLASS_NAMES


class PrimaryOutageState:
    """When the primary first failed / was last tried for patient work; shared across processes."""

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self._path = Path(path) if path else None
        self._mem: dict[str, dict[str, float]] = {}
        self._lock = threading.Lock()

    def _update(self, mutate) -> dict[str, dict[str, float]]:
        if not self._path:
            with self._lock:
                mutate(self._mem)
                return {k: dict(v) for k, v in self._mem.items()}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(str(self._path) + ".lock", "a+") as lock_file:
                lock_exclusive(lock_file)
                try:
                    data = json.loads(self._path.read_text(encoding="utf-8"))
                    data = data if isinstance(data, dict) else {}
                except (OSError, ValueError):
                    data = {}
                mutate(data)
                fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".outage-")
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(json.dumps(data, sort_keys=True))
                os.replace(tmp, self._path)
                return data
        except OSError:  # state is a convenience; losing it only means the next call re-evaluates
            logger.debug("primary outage state unavailable", exc_info=True)
            with self._lock:
                mutate(self._mem)
                return {k: dict(v) for k, v in self._mem.items()}

    def get(self, key: str) -> dict[str, float] | None:
        return self._update(lambda d: None).get(key)

    def note_failure(self, key: str, now: float | None = None) -> dict[str, float]:
        now = time.time() if now is None else now

        def mutate(d: dict[str, Any]) -> None:
            row = d.get(key) or {}
            d[key] = {"first_at": float(row.get("first_at", now)), "last_at": now}

        return self._update(mutate)[key]

    def clear(self, key: str) -> None:
        self._update(lambda d: d.pop(key, None))


_outage_state: PrimaryOutageState | None = None


def get_outage_state() -> PrimaryOutageState:
    global _outage_state
    with _ledger_lock:
        if _outage_state is None:
            _outage_state = PrimaryOutageState(os.environ.get(ENV_PATIENT_STATE_PATH) or None)
        return _outage_state


def _fallback_budget_exhausted(member: Any) -> bool:
    try:
        from .daily_token_budget import fallback_daily_limit

        limit = fallback_daily_limit()
    except Exception:  # an unreadable budget must not take a fallback member offline
        return False
    if limit <= 0:
        return False
    return get_token_ledger().used(getattr(member, "provider", None), getattr(member, "model", None)) >= limit


def _should_failover(exc: BaseException) -> bool:
    """Whether ``exc`` from one member should trigger a try on the next member.

    Generic ``Exception`` instances (network errors, provider 5xx, timeouts after
    a member's own retries) fail over. ``OutputTooLongError`` is propagated — a
    different provider won't fit an over-length output either. ``CancelledError``,
    ``KeyboardInterrupt`` and ``SystemExit`` are ``BaseException`` (not
    ``Exception``) and therefore propagate unchanged.
    """
    if isinstance(exc, OutputTooLongError):
        return False
    return isinstance(exc, Exception)


# ── fallback circuit breaker ───────────────────────────────────────────────────
#
# A fallback member that cannot work (its address is a documentation page, its key was revoked, its
# account is out of credit) used to be tried first on every request that reached it, failed, and only
# then let the next member run: one wasted round trip per call, for ever, with only a warning line each
# time. The breaker removes that cost and says so loudly:
#
# * a fallback whose base URL is obviously not an API endpoint is never called (reported once at start-up);
# * a fallback that fails N times in a row is skipped for a cooling-off period, then probed with one call
#   (half-open); a success closes the breaker, another failure doubles the pause up to a ceiling.
#
# The primary (position 0) is never gated, the same rule the daily token cap follows. ``..._FAILURES=0``
# turns the breaker off.
ENV_BREAKER_FAILURES = "EVOLVING_PROFILE_API_LLM_FALLBACK_BREAKER_FAILURES"
ENV_BREAKER_COOLDOWN = "EVOLVING_PROFILE_API_LLM_FALLBACK_BREAKER_COOLDOWN_SECONDS"
BREAKER_COOLDOWN_CEILING_SECONDS = 6 * 3600

_DOC_HOST_PREFIXES = ("docs.", "doc.", "help.", "support.")
_DOC_PATH_HINTS = ("get-api-key", "/docs", "/doc/", "/help", "/guide", "/zh/", "/en/", "/model-studio")


def endpoint_problem(base_url: Any) -> str | None:
    """Why ``base_url`` cannot be a model API endpoint, or ``None`` when it looks usable.

    Deliberately conservative: only addresses that are plainly a web page (documentation or console host,
    an ``.html`` page, a documentation-style path, a missing scheme) are rejected. An empty value is fine
    (the provider has its own default).
    """
    from urllib.parse import urlparse

    text = str(base_url or "").strip()
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "not an http(s) address"
    host, path = parsed.hostname.lower(), (parsed.path or "").lower()
    if host.startswith(_DOC_HOST_PREFIXES):
        return f"host {host} is a documentation or website host"
    if path.endswith((".html", ".htm", ".php")):
        return "path is a web page"
    for hint in _DOC_PATH_HINTS:
        if hint in path:
            return f"path contains {hint!r}, which belongs to a documentation page"
    return None


class _FallbackBreaker:
    """Per-router, in-memory consecutive-failure breaker for fallback members."""

    def __init__(self) -> None:
        self._rows: dict[str, dict[str, float]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def threshold() -> int:
        try:
            return int(os.environ.get(ENV_BREAKER_FAILURES, "") or 3)
        except ValueError:
            return 3

    def allow(self, key: str, now: float | None = None) -> float | None:
        """None when a call may go ahead, else the number of seconds the member stays skipped."""
        if self.threshold() <= 0:
            return None
        now = time.time() if now is None else now
        with self._lock:
            row = self._rows.get(key)
            if row and row.get("open_until", 0.0) > now:
                return row["open_until"] - now
        return None

    def success(self, key: str) -> bool:
        """Close the breaker; True when it had been open."""
        with self._lock:
            row = self._rows.pop(key, None)
        return bool(row and row.get("opened", 0))

    def failure(self, key: str, now: float | None = None) -> float | None:
        """Record a failure; the new pause in seconds when this failure opened (or re-opened) the breaker."""
        limit = self.threshold()
        if limit <= 0:
            return None
        now = time.time() if now is None else now
        base = max(1, _env_seconds(ENV_BREAKER_COOLDOWN, 600))
        with self._lock:
            row = self._rows.setdefault(key, {"fails": 0.0, "opened": 0.0, "open_until": 0.0})
            row["fails"] += 1
            # Closed: needs `limit` failures in a row. Half-open (it has been open before): one failed probe re-opens it.
            if row["fails"] >= limit or row["opened"]:
                pause = min(base * (2 ** row["opened"]), BREAKER_COOLDOWN_CEILING_SECONDS)
                row["opened"] += 1
                row["open_until"] = now + pause
                row["fails"] = 0.0
                return pause
        return None


class _WeightedRoundRobin:
    """Smooth weighted round-robin scheduler (nginx SWRR).

    Produces a starting member index per request such that, over time, member
    ``i`` is chosen in proportion to ``weights[i]`` while keeping selections
    interleaved rather than bursty. Uniform weights degrade to plain round-robin.
    The tiny selection critical section is mutex-guarded so concurrent callers
    don't corrupt the running totals (they may still interleave, which only
    affects distribution, never correctness).
    """

    def __init__(self, weights: list[int]) -> None:
        self._weights = list(weights)
        self._current = [0] * len(weights)
        self._total = sum(weights)
        self._lock = threading.Lock()

    def next(self) -> int:
        with self._lock:
            best = 0
            for i, w in enumerate(self._weights):
                self._current[i] += w
                if self._current[i] > self._current[best]:
                    best = i
            self._current[best] -= self._total
            return best


class MultiLLMProvider:
    """Route LLM calls across multiple members per a failover / round-robin strategy."""

    def __init__(self, members: list[LLMProvider], strategy: LLMStrategyConfig) -> None:
        if not members:
            raise ValueError("MultiLLMProvider requires at least one member")
        self._members = members
        self._strategy = strategy
        get_token_ledger()  # count every member's spend from the start, including calls that bypass this router

        weights = strategy.weights or [1] * len(members)
        if len(weights) != len(members):
            raise ValueError(
                f"LLM strategy 'weights' has {len(weights)} entries but the chain has "
                f"{len(members)} members (primary + indexed); they must match."
            )
        self._scheduler = _WeightedRoundRobin(weights)
        self._breaker = _FallbackBreaker()
        self._unusable: dict[int, str] = {}
        for idx, member in enumerate(members):
            if idx == 0:
                continue
            problem = endpoint_problem(getattr(member, "base_url", ""))
            if problem:
                self._unusable[idx] = problem
                logger.error(
                    "LLM fallback member %d (%s/%s) is disabled: its base URL is not an API endpoint (%s: %s). "
                    "Fix or remove EVOLVING_PROFILE_API_LLM_%d_BASE_URL; until then it is never called.",
                    idx, getattr(member, "provider", "?"), getattr(member, "model", "?"),
                    getattr(member, "base_url", ""), problem, idx,
                )

    # ── routing ────────────────────────────────────────────────────────────────

    def _member_order(self) -> list[int]:
        """Indices to try, in order, for one request."""
        n = len(self._members)
        if self._strategy.mode == LLM_STRATEGY_FAILOVER:
            return list(range(n))
        start = self._scheduler.next()
        return [(start + i) % n for i in range(n)]

    async def _dispatch(self, method_name: str, **kwargs: Any) -> Any:
        last_exc: BaseException | None = None
        order = self._member_order()
        scope = str(kwargs.get("scope") or "")
        await _raise_if_budget_pauses_background_work()
        get_token_ledger()  # make sure spend is being counted before the first call
        patient = (
            _patient_ctx.get()
            and self._strategy.mode == LLM_STRATEGY_FAILOVER
            and len(order) > 1
            and order[0] == 0
        )
        patient_key = f"{self._members[0].provider}/{self._members[0].model}|patient" if patient else ""
        retry_s = _env_seconds(ENV_PATIENT_RETRY_SECONDS, 1800)
        max_wait_s = _env_seconds(ENV_PATIENT_MAX_WAIT_SECONDS, 10800)
        for position, idx in enumerate(order):
            member = self._members[idx]
            is_patient_primary = patient and position == 0
            if is_patient_primary:
                row = get_outage_state().get(patient_key)
                if row is not None:
                    now = time.time()
                    next_probe = row["last_at"] + retry_s
                    if now < next_probe:
                        if now - row["first_at"] < max_wait_s:
                            # Still inside the waiting period: do not even call the primary.
                            raise PrimaryRetryLaterError(
                                datetime.datetime.fromtimestamp(next_probe, datetime.timezone.utc),
                                f"primary {member.provider}/{member.model} unavailable since "
                                f"{int(now - row['first_at'])}s ago; retrying it at the next probe",
                            )
                        logger.info("Patient work: primary still down, using the next member (probe later)")
                        continue
                    # A probe is due: fall through and really try the primary.
            if position > 0 and idx in self._unusable:
                continue
            if position > 0:
                paused = self._breaker.allow(f"{idx}")
                if paused is not None:
                    logger.debug("LLM fallback member %d (%s/%s) skipped: breaker open for %ds more",
                                 idx, member.provider, member.model, int(paused))
                    continue
            if position > 0 and _fallback_budget_exhausted(member):
                logger.warning(
                    "LLM fallback member %d (%s/%s) skipped on %s: daily token budget used up",
                    idx,
                    member.provider,
                    member.model,
                    method_name,
                )
                continue
            member_token = set_member_context(idx, via_fallback=last_exc is not None)
            try:
                out = await getattr(member, method_name)(**kwargs)
                if position > 0 and self._breaker.success(f"{idx}"):
                    logger.warning("LLM fallback member %d (%s/%s) answered again; breaker closed",
                                   idx, member.provider, member.model)
                if is_patient_primary:
                    get_outage_state().clear(patient_key)
                return out
            except BaseException as e:  # noqa: BLE001 - re-raised unless it should fail over
                if not _should_failover(e):
                    raise
                if _timeout_is_input_shaped(scope, e):
                    # Too big for the primary: let the caller shrink the input rather than
                    # sending the same oversized request to a weaker member.
                    raise
                if is_patient_primary and _is_outage(e):
                    row = get_outage_state().note_failure(patient_key)
                    if time.time() - row["first_at"] < max_wait_s:
                        logger.warning(
                            "Patient work: primary %s/%s unavailable (%s); will retry it in %ds instead of "
                            "using a weaker model",
                            member.provider,
                            member.model,
                            type(e).__name__,
                            retry_s,
                        )
                        raise PrimaryRetryLaterError(
                            datetime.datetime.fromtimestamp(time.time() + retry_s, datetime.timezone.utc),
                            f"primary {member.provider}/{member.model} unavailable: {type(e).__name__}",
                        ) from e
                if position > 0:
                    pause = self._breaker.failure(f"{idx}")
                    if pause is not None:
                        logger.error(
                            "LLM fallback member %d (%s/%s) keeps failing (%s: %s); skipping it for %ds. "
                            "Check its address, key and account (EVOLVING_PROFILE_API_LLM_%d_*).",
                            idx, member.provider, member.model, type(e).__name__, str(e)[:200], int(pause), idx,
                        )
                last_exc = e
                remaining = len(order) - position - 1
                logger.warning(
                    "LLM member %d (%s/%s) failed on %s: %s%s",
                    idx,
                    member.provider,
                    member.model,
                    method_name,
                    e,
                    f"; trying next member ({remaining} left)" if remaining else "; no members left",
                )
            finally:
                reset_member_context(member_token)
        # All members failed; surface the last error. None means every member was skipped
        # (e.g. fallbacks over their daily budget behind a primary that is being waited on).
        if last_exc is None:
            raise RuntimeError("no LLM member was available for this call")
        raise last_exc

    async def call(self, messages: list[dict[str, Any]], **kwargs: Any) -> Any:
        return await self._dispatch("call", messages=messages, **kwargs)

    async def call_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        **kwargs: Any,
    ) -> "LLMToolCallResult":
        return await self._dispatch("call_with_tools", messages=messages, tools=tools, **kwargs)

    # ── lifecycle ────────────────────────────────────────────────────────────────

    async def verify_connection(self) -> None:
        """Strictly verify the primary; soft-verify the rest (warn, don't fail).

        A failover member being unreachable at startup must not block the server —
        it may come back before it's needed. The primary is the steady-state path,
        so its failure is still surfaced (the caller already wraps this in a
        warn-only try/except at startup).
        """
        await self._members[0].verify_connection()
        for member in self._members[1:]:
            try:
                await member.verify_connection()
            except Exception as e:  # noqa: BLE001 - soft verification
                logger.warning(
                    "Failover LLM member %s/%s failed connection verification: %s. "
                    "It will be tried at request time if the primary fails.",
                    member.provider,
                    member.model,
                    e,
                )

    # ── batch routing ───────────────────────────────────────────────────────────

    async def supports_batch_api(self) -> bool:
        """Whether ANY member supports the batch API.

        The single-provider path delegates to the primary, but in a multi-LLM
        chain batch capacity may live on a secondary member (e.g. an ``openai`` /
        ``groq`` fallback behind a non-batch primary). Mirroring the failover
        semantics, the batch path can proceed as long as one member can serve it.
        """
        return (await self.batch_provider_impl()) is not None

    async def batch_provider_impl(self, account_key: str | None = None) -> "LLMInterface | None":
        """The implementation serving batch, or ``None`` when no member can.

        Selection is deterministic by declared member order (primary first), so a
        fresh batch goes to the first batch-capable member — the whole batch
        lifecycle (submit → poll → retrieve) must target a single provider
        account, and it does not fail over: a batch already submitted to one
        account cannot be polled from another.

        Declared order is *not* enough to resume one, though. The chain can be
        reordered or extended across a restart, and two members of the same
        provider on different accounts look identical by provider name, so
        "first capable member" can resolve to an account that never saw the
        batch (#3671). A resume therefore passes the ``account_key`` recorded at
        submit time and gets back the member that owns the batch, or ``None`` —
        never a lookalike.
        """
        for member in self._members:
            impl = await member.batch_provider_impl(account_key)
            if impl is not None:
                return impl
        return None

    async def cleanup(self) -> None:
        for member in self._members:
            await member.cleanup()

    def with_config(
        self,
        config: Any,
        *,
        bank_id: str | None = None,
        operation: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> "ConfiguredLLMProvider":
        """Mirror ``LLMProvider.with_config`` so the strategy runs inside the
        per-operation configured wrapper (gemini-safety + trace contextvars wrap
        every member call)."""
        from .llm_trace import LLMTraceContext
        from .llm_wrapper import ConfiguredLLMProvider

        trace_ctx = None
        if bank_id is not None or operation is not None or metadata:
            trace_ctx = LLMTraceContext(
                bank_id=bank_id,
                operation=operation,
                metadata=dict(metadata or {}),
                trace_id=str(uuid.uuid4()),
                operation_span_id=str(uuid.uuid4()),
            )
        return ConfiguredLLMProvider(self, config.llm_gemini_safety_settings, trace_ctx)

    # ── attribute passthrough ────────────────────────────────────────────────────

    @property
    def members(self) -> list[LLMProvider]:
        return self._members

    def __getattr__(self, name: str) -> Any:
        # Anything not defined here (provider, model, api_key, base_url,
        # _provider_impl, mock helpers, ...) delegates to the primary member so
        # existing call sites keep working unchanged. The batch helpers above are
        # defined precisely because the primary is the wrong answer for them.
        return getattr(object.__getattribute__(self, "_members")[0], name)
