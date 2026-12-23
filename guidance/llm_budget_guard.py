"""Single entry point for every model call made outside the API process.

The API process meters every call it makes (``llm_requests``) and pauses background work when the
daily budget is spent. Guidance scripts, host-adapter workers, the controller and the event
summarisers run as separate processes and used to call ``/chat/completions`` themselves, so none of
that applied to them: one rebuild loop sent about 15,000 requests a day without being counted or
ever paused. Every such call now goes through :func:`call_model`, which in this fixed order

1. checks today's budget (background only; foreground is never refused),
2. refuses a background call with ``BudgetPaused`` when the budget is at ``downgrade``/``hard_cap``
   (fail open: if the API cannot be reached the call goes ahead, a monitoring fault must not stop work),
3. lets a background call give way while a foreground call is in flight or was just rate limited,
4. sends the request, retrying 429 / 5xx / timeouts with ``Retry-After`` or exponential backoff
   plus jitter (background only, see ``backoff_delay``),
5. records caller, priority, token usage and which configured provider (primary / which fallback) the call went to in a local log that the API adds to the same daily total.

``caller`` (who is calling) and ``priority`` ("foreground" or "background") are required.
``chat_completions_url`` builds the endpoint address so that no other file has to spell it out;
the guard test in ``test_llm_single_entry.py`` fails when one does.
``guarded_urlopen`` is the older spelling of the same entry and is kept for existing callers.
"""
from __future__ import annotations

import email.utils
import hashlib
import importlib.util
import json
import os
import random
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

STATE_ROOT = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT", str(Path.home() / ".evolving-profile")))
USAGE_LOG = Path(os.environ.get("EVOLVING_PROFILE_OFFLEDGER_LLM_USAGE", str(STATE_ROOT / "state" / "offledger-llm-usage.jsonl")))
_DEFAULT_USAGE_LOG = Path.home() / ".evolving-profile" / "state" / "offledger-llm-usage.jsonl"
BUDGET_URL = os.environ.get("EVOLVING_PROFILE_SOURCE_API_URL", "http://127.0.0.1:12088").rstrip("/") + "/v1/default/daily-token-budget"
# Background work stops at the "downgrade" tier or above; the API's own patient work does the same.
PAUSE_TIERS = tuple(t for t in os.environ.get("EVOLVING_PROFILE_OFFLEDGER_PAUSE_TIERS", "downgrade,hard_cap").split(",") if t)
EX_TEMPFAIL = 75  # exit status a script uses to say "paused, try again later"
_TIER_CACHE_SECONDS = 30.0
_MAX_LOG_BYTES = 4 * 1024 * 1024
_lock = threading.Lock()
_tier_cache: dict = {"at": 0.0, "tier": None}


FOREGROUND, BACKGROUND = "foreground", "background"
PRIORITIES = (FOREGROUND, BACKGROUND)
# Backoff for a background call that was rate limited (429), timed out or got a 5xx.
BACKOFF_BASE_SECONDS = 5.0
BACKOFF_CAP_SECONDS = 300.0
MAX_ATTEMPTS = 5  # total tries including the first one
RETRY_AFTER_CEILING_SECONDS = 600.0  # a server asking for longer than this is still honoured only up to here
# A background call gives way to a foreground one for at most this long, then goes ahead (no starvation).
YIELD_POLL_SECONDS = 0.5
YIELD_MAX_SECONDS = 60.0
FOREGROUND_COOLDOWN_SECONDS = 30.0  # "just rate limited": background stays out of the way this long
FOREGROUND_STALE_SECONDS = 120.0  # an in-flight marker older than this belongs to a crashed process


class BudgetPaused(RuntimeError):
    """Today's token budget is spent far enough that background model calls must wait."""

    def __init__(self, tier: str, caller: str | None = None):
        who = f" (caller {caller})" if caller else ""
        super().__init__(f"daily token budget is at '{tier}': background model calls are paused until it resets{who}")
        self.tier = tier
        self.caller = caller


def _note_quiet(where: str, exc: BaseException) -> None:
    """The shared record of survived failures (host-adapter/lib/quiet_failures.py), found by path like _platform_lock."""
    try:
        if "ep_quiet_failures" not in sys.modules:
            path = Path(__file__).resolve().parents[1] / "host-adapter" / "lib" / "quiet_failures.py"
            spec = importlib.util.spec_from_file_location("ep_quiet_failures", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules["ep_quiet_failures"] = module
        sys.modules["ep_quiet_failures"].note(where, exc)
    except Exception:  # ratchet: the recorder is missing or broken; the model call must still go through
        return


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
    except Exception as exc:
        _note_quiet("llm_budget_guard.budget_tier", exc)
        tier = None
    with _lock:
        _tier_cache.update(at=now, tier=tier)
    return tier


def ensure_background_allowed(*, fetch=None, caller: str | None = None) -> None:
    tier = budget_tier(fetch=fetch)
    if tier in PAUSE_TIERS:
        raise BudgetPaused(tier, caller)


_CHARS_PER_TOKEN = 3  # rough: mixed Chinese/English text; only used when the endpoint reports no usage at all


def _count(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def normalize_usage(usage: dict | None, *, prompt_chars: int = 0, completion_chars: int = 0) -> dict:
    """Map an endpoint's usage block to ``prompt_tokens`` / ``completion_tokens`` / ``total_tokens``.

    Both naming families are understood: ``prompt_tokens`` / ``completion_tokens`` (chat-completions style)
    and ``input_tokens`` / ``output_tokens`` (messages / review-endpoint style). A reported ``total_tokens``
    wins when it is larger than the sum. With no usable counts at all the tokens are estimated from the
    character counts and the result carries ``estimated: True``.
    """
    usage = usage if isinstance(usage, dict) else {}
    prompt = _count(usage.get("prompt_tokens")) or _count(usage.get("input_tokens"))
    completion = _count(usage.get("completion_tokens")) or _count(usage.get("output_tokens"))
    total = max(_count(usage.get("total_tokens")), prompt + completion)
    if total > 0:
        return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total, "estimated": False}
    if prompt_chars > 0 or completion_chars > 0:
        prompt = -(-int(prompt_chars) // _CHARS_PER_TOKEN)
        completion = -(-int(completion_chars) // _CHARS_PER_TOKEN)
        return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion, "estimated": True}
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "estimated": False}


# ---------------------------------------------------------------- which configured member answered
# Each usage row says which entry of the provider chain (settings ``providers``: primary, then the
# fallbacks in order) the request was addressed to. The match is on endpoint address and model; a call
# to something outside the chain (a scenario-specific model, a review endpoint) is role "other".
ROLE_PRIMARY, ROLE_FALLBACK, ROLE_OTHER = "primary", "fallback", "other"
_providers_cache: dict = {"path": None, "mtime": None, "chain": []}


def _norm_base(url) -> str:
    text = str(url or "").strip().split("?", 1)[0].rstrip("/")
    for tail in ("/chat/completions", "/completions"):
        if text.endswith(tail):
            text = text[: -len(tail)].rstrip("/")
    return text.lower()


def provider_chain(path: Path | None = None) -> list[dict]:
    """The configured chain as ``[{slot, name, base_url, model}]`` (slot 0 = primary). Never raises.

    Secrets are not kept: only name, address and model leave the settings file."""
    target = path or (STATE_ROOT / "config" / "runtime-settings.json")
    try:
        mtime = target.stat().st_mtime
    except OSError:
        return []
    with _lock:
        if _providers_cache["path"] == str(target) and _providers_cache["mtime"] == mtime:
            return list(_providers_cache["chain"])
    chain: list[dict] = []
    try:
        providers = (json.loads(target.read_text(encoding="utf-8")) or {}).get("providers") or {}
        entries = [providers.get("primary")] + list(providers.get("fallbacks") or [])
        for slot, entry in enumerate(entries):
            if isinstance(entry, dict) and entry.get("model") and entry.get("base_url"):
                chain.append({"slot": slot, "name": str(entry.get("name") or "").strip() or None,
                              "base_url": str(entry["base_url"]), "model": str(entry["model"])})
    except Exception as exc:
        _note_quiet("llm_budget_guard.provider_chain", exc)
        chain = []
    with _lock:
        _providers_cache.update(path=str(target), mtime=mtime, chain=chain)
    return list(chain)


def identify_member(url, model, *, chain: list[dict] | None = None) -> dict:
    """``{provider, slot, role, via_fallback}`` for a request addressed to ``url`` with ``model``."""
    base = _norm_base(url)
    model = str(model or "")
    members = provider_chain() if chain is None else chain
    for member in members:
        if _norm_base(member["base_url"]) == base and member["model"] == model:
            slot = member["slot"]
            return {"provider": member["name"] or f"slot-{slot}", "slot": slot,
                    "role": ROLE_PRIMARY if slot == 0 else ROLE_FALLBACK, "via_fallback": slot > 0}
    host = ""
    try:
        host = urllib.parse.urlsplit(str(url or "")).hostname or ""
    except ValueError:
        pass
    return {"provider": host or None, "slot": None, "role": ROLE_OTHER, "via_fallback": False}


def _request_identity(request) -> tuple[str, str]:
    """(address, requested model) of an outgoing request; empty strings when it cannot be read."""
    url = str(getattr(request, "full_url", "") or "")
    model = ""
    body = getattr(request, "data", None)
    if isinstance(body, (bytes, bytearray, str)):
        try:
            value = json.loads(body)
            if isinstance(value, dict):
                model = str(value.get("model") or "")
        except ValueError:
            pass
    return url, model


PREFIX_KEY_CHARS = 4000  # same opening length as the API's engine/cache_affinity.py


def add_prompt_cache_key(request) -> bool:
    """Name the shared prompt opening, so the primary endpoint routes look-alike requests to one cache.

    Without it the endpoint answered 0 of 5 repeats from cache, with it 5 of 5 (2026-12-22). Only for GPT models on
    the primary member: other endpoints may refuse the field. Returns whether the field was added."""
    url, model = _request_identity(request)
    if not model.lower().startswith("gpt-") or identify_member(url, model)["slot"] != 0:
        return False
    body = json.loads(request.data)
    messages = body.get("messages")
    if "prompt_cache_key" in body or not isinstance(messages, list) or not messages or not isinstance(messages[0], dict):
        return False
    content = messages[0].get("content")
    if not isinstance(content, str):
        return False
    opening = f"{model}\n{messages[0].get('role')}\n{content[:PREFIX_KEY_CHARS]}"
    body["prompt_cache_key"] = hashlib.sha256(opening.encode("utf-8", "surrogatepass")).hexdigest()[:32]
    request.data = json.dumps(body, ensure_ascii=False).encode("utf-8", "surrogatepass")
    return True


def _cached_tokens(usage) -> int:
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details")
    return _count(details.get("cached_tokens")) if isinstance(details, dict) else 0


def record_usage(scope: str, model: str | None, usage: dict | None, *, status: str = "ok", path: Path | None = None,
                 priority: str | None = None, prompt_chars: int = 0, completion_chars: int = 0,
                 request_url: str | None = None, requested_model: str | None = None,
                 via_fallback: bool | None = None) -> None:
    """Append one call to the usage log. Never raises: accounting must not break the work it measures.

    Failed calls (``status != "ok"``) are never estimated: nothing was returned to count.

    Besides tokens the row says which chain member the call was addressed to (``provider``, ``slot``,
    ``role`` primary / fallback / other, ``via_fallback``). ``model`` is the model that answered; when
    the answer carries none (failed calls, endpoints that leave it out) it is the model that was asked for."""
    if path is None and USAGE_LOG == _DEFAULT_USAGE_LOG and "pytest" in sys.modules:
        return  # a test's made-up call must not count towards the real day
    counts = normalize_usage(usage, prompt_chars=prompt_chars if status == "ok" else 0,
                             completion_chars=completion_chars if status == "ok" else 0)
    row = {
        "at": datetime.now(timezone.utc).isoformat(), "scope": scope, "caller": scope, "priority": priority,
        "model": model, "status": status,
        "prompt_tokens": counts["prompt_tokens"], "completion_tokens": counts["completion_tokens"],
        "total_tokens": counts["total_tokens"],
    }
    if counts["estimated"]:
        row["estimated"] = True
    if _cached_tokens(usage):
        row["cached_tokens"] = _cached_tokens(usage)
    if not row["model"] and requested_model:
        row["model"] = requested_model
    elif requested_model and row["model"] != requested_model:
        row["requested_model"] = requested_model
    if request_url or requested_model:
        member = identify_member(request_url, requested_model or row["model"])
        if via_fallback is not None:
            member["via_fallback"] = bool(via_fallback)
        row.update(provider=member["provider"], slot=member["slot"], role=member["role"],
                   via_fallback=member["via_fallback"])
    line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
    target = path or USAGE_LOG
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with _lock:
            try:
                if target.exists() and target.stat().st_size > _MAX_LOG_BYTES:
                    _trim(target)
            except (OSError, TimeoutError):
                pass  # another process is trimming, or the disk is full: this call still gets its line
            fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
    except OSError as exc:
        _note_quiet("llm_budget_guard.record_usage", exc)  # this call is missing from today's total


def _trim(path: Path) -> None:
    """Keep only the last two days; the API reads today's lines only.

    Appenders take no lock. Whatever they add to the old file while it is being rewritten is copied over
    afterwards, so other processes' calls stay counted. One process rewrites at a time."""
    with _platform_lock().file_lock(path.with_name(path.name + ".lock"), timeout_seconds=0):
        if path.stat().st_size > _MAX_LOG_BYTES:  # another process may just have done it
            _rewrite(path)


def _platform_lock():
    """Loaded by path: this module is itself loaded by path from other folders."""
    if "ep_platform_lock" not in sys.modules:
        spec = importlib.util.spec_from_file_location("ep_platform_lock", Path(__file__).resolve().with_name("ep_platform_lock.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules["ep_platform_lock"] = module
    return sys.modules["ep_platform_lock"]


def _rewrite(path: Path) -> None:
    cutoff = time.time() - 2 * 86400
    kept = []
    with path.open("rb") as old:
        seen = old.read()
        for raw in seen.decode("utf-8", errors="replace").splitlines():
            try:
                if datetime.fromisoformat(json.loads(raw)["at"]).timestamp() >= cutoff:
                    kept.append(raw)
            except (ValueError, KeyError, TypeError):
                continue
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("\n".join(kept) + ("\n" if kept else ""))
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        time.sleep(0.05)  # let a writer that opened the old file just before the swap finish its line
        old.seek(len(seen))
        late = old.read()
    if late:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, late)
        finally:
            os.close(fd)


def _request_chars(request) -> int:
    """Size of the request payload in characters (0 when it is not a plain urllib request)."""
    body = getattr(request, "data", None)
    return len(body) if isinstance(body, (bytes, bytearray, str)) else 0


class _MeteredResponse:
    """Wraps an HTTP response so the first read of its JSON body is recorded as usage."""

    def __init__(self, response, scope: str, path: Path | None, priority: str | None = None, prompt_chars: int = 0,
                 identity: tuple[str, str] = ("", "")):
        self._response, self._scope, self._path, self._recorded = response, scope, path, False
        self._priority = priority
        self._prompt_chars = prompt_chars
        self._identity = identity

    def read(self, *args):
        data = self._response.read(*args)
        if not self._recorded:
            self._recorded = True
            usage, model = None, None
            try:
                body = json.loads(data)
                usage, model = body.get("usage"), body.get("model")
            except (ValueError, TypeError, AttributeError):
                pass  # not a JSON object: the size is estimated
            record_usage(self._scope, model, usage, path=self._path, priority=self._priority,
                         prompt_chars=self._prompt_chars, completion_chars=len(data) if isinstance(data, (bytes, str)) else 0,
                         request_url=self._identity[0], requested_model=self._identity[1])
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        inner_exit = getattr(self._response, "__exit__", None)
        if inner_exit is not None:
            return bool(inner_exit(*exc))
        close = getattr(self._response, "close", None)
        if close is not None:
            close()
        return False

    def __getattr__(self, name):
        return getattr(self._response, name)


def chat_completions_url(base_url: str) -> str:
    """Address of the chat endpoint for ``base_url``; the only place that spells the path out."""
    return str(base_url).rstrip("/") + "/chat/completions"


# ---------------------------------------------------------------- foreground priority (file based, single machine)
def _priority_dir() -> Path:
    configured = os.environ.get("EVOLVING_PROFILE_LLM_PRIORITY_DIR")
    return Path(configured) if configured else STATE_ROOT / "state" / "llm-priority"


def _mark_foreground(kind: str, clock) -> Path | None:
    """Write a marker: ``fg-<pid>-<thread>`` while a foreground call is in flight, ``fg-limited`` when one was rate limited."""
    name = "fg-limited" if kind == "limited" else f"fg-{os.getpid()}-{threading.get_ident()}"
    target = _priority_dir() / name
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(repr(float(clock())), encoding="utf-8")
        return target
    except OSError:
        return None


def _foreground_busy(clock) -> bool:
    now = float(clock())
    try:
        entries = list(_priority_dir().iterdir())
    except OSError:
        return False
    for entry in entries:
        if not entry.name.startswith("fg-"):
            continue
        try:
            stamp = float(entry.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        window = FOREGROUND_COOLDOWN_SECONDS if entry.name == "fg-limited" else FOREGROUND_STALE_SECONDS
        if 0 <= now - stamp < window:
            return True
    return False


def _yield_to_foreground(sleep, clock) -> float:
    """Let a foreground call go first. Returns the seconds waited (bounded by YIELD_MAX_SECONDS)."""
    waited = 0.0
    while waited < YIELD_MAX_SECONDS and _foreground_busy(clock):
        sleep(YIELD_POLL_SECONDS)
        waited += YIELD_POLL_SECONDS
    return waited


# ---------------------------------------------------------------- retry policy
def _retry_after_seconds(error: BaseException) -> float | None:
    headers = getattr(error, "headers", None)
    value = headers.get("Retry-After") if headers is not None and hasattr(headers, "get") else None
    if not value:
        return None
    value = str(value).strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
        return max(0.0, when.timestamp() - time.time())
    except (TypeError, ValueError):
        return None


def is_retriable(error: BaseException, *, retry_timeouts: bool = True) -> bool:
    """429, 5xx and timeouts retry; every other 4xx and every other failure does not."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code == 429 or error.code >= 500
    if isinstance(error, (TimeoutError, socket.timeout)):
        return retry_timeouts
    if isinstance(error, urllib.error.URLError):
        return retry_timeouts and isinstance(error.reason, (TimeoutError, socket.timeout))
    return False


def backoff_delay(attempt: int, error: BaseException | None = None, *, rng=random.random) -> float:
    """Seconds to wait before retry number ``attempt`` (1 = first retry).

    A server-given ``Retry-After`` is followed (up to RETRY_AFTER_CEILING_SECONDS). Otherwise the wait is
    5 s * 2^(attempt-1), capped at 300 s, with "equal jitter": between half and all of that value.
    """
    given = _retry_after_seconds(error) if error is not None else None
    if given is not None:
        return min(given, RETRY_AFTER_CEILING_SECONDS)
    ceiling = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * (2 ** max(0, attempt - 1)))
    return ceiling / 2 + (ceiling / 2) * float(rng())


def call_model(request, timeout=None, *, caller: str, priority: str, path: Path | None = None, opener=None,
               max_attempts: int | None = None, retry_timeouts: bool = True,
               sleep=time.sleep, clock=time.time, rng=random.random):
    """The one way to send a model request. Returns a response usable as a context manager.

    ``caller`` names the calling code (for the usage log); ``priority`` is "foreground" (a person is waiting,
    never refused, never delayed, not retried by default) or "background" (refused when the daily budget is
    at ``downgrade``/``hard_cap``, gives way to foreground calls, retries 429/5xx/timeouts with backoff).
    ``max_attempts`` overrides the default (1 for foreground, MAX_ATTEMPTS for background).
    ``retry_timeouts=False`` is for callers whose own recovery already handles a timeout (the request may have been
    billed, so it must not be silently sent twice); 429 and 5xx still retry.
    """
    if not caller or not isinstance(caller, str):
        raise ValueError("call_model needs a non-empty caller")
    if priority not in PRIORITIES:
        raise ValueError(f"call_model priority must be one of {PRIORITIES}, got {priority!r}")
    background = priority == BACKGROUND
    attempts = max(1, int(max_attempts if max_attempts is not None else (MAX_ATTEMPTS if background else 1)))
    send = opener or urllib.request.urlopen
    identity = _request_identity(request)
    plain_body = getattr(request, "data", None)
    keyed = add_prompt_cache_key(request)
    attempt = 0
    while True:
        attempt += 1
        if background:
            ensure_background_allowed(caller=caller)  # 1+2: budget first, refuse before anything else happens
            _yield_to_foreground(sleep, clock)  # 3: give way to a person who is waiting
        marker = _mark_foreground("inflight", clock) if not background else None
        try:
            response = send(request, timeout=timeout)
        except Exception as error:
            record_usage(caller, None, None, status="error", path=path, priority=priority,
                         request_url=identity[0], requested_model=identity[1])
            if keyed and getattr(error, "code", None) in (400, 422):
                request.data, keyed = plain_body, False  # the field may be what was refused: ask once without it
                attempt -= 1
                continue
            retriable = is_retriable(error, retry_timeouts=retry_timeouts)
            if not background and is_retriable(error):
                _mark_foreground("limited", clock)
            if not retriable or attempt >= attempts:
                raise
            sleep(backoff_delay(attempt, error, rng=rng))
            continue
        finally:
            if marker is not None:
                try:
                    marker.unlink()
                except OSError:
                    pass
        return _MeteredResponse(response, caller, path, priority, _request_chars(request), identity)


def guarded_urlopen(request, timeout=None, *, scope: str = "direct", background: bool = True,
                    path: Path | None = None, opener=None, **options):
    """Older spelling of :func:`call_model` (``scope`` is the caller, ``background`` the priority)."""
    return call_model(request, timeout, caller=scope, priority=BACKGROUND if background else FOREGROUND,
                      path=path, opener=opener, **options)
