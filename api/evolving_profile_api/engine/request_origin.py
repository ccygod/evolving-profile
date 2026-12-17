"""Request origin: which host / model / synthetic source triggered this work (EP 7.0).

Three request headers, all optional (a missing header never raises):

* ``X-EP-Host`` — host id (claude-code, codex, ...);
* ``X-EP-Host-Model`` — the model the host itself is running (not the upstream model EP calls);
* ``X-EP-Synthetic`` — ``eval`` or ``hook_probe`` for evaluation / probe traffic.

They are bound to ContextVars by :class:`RequestOriginMiddleware` (pure ASGI) and read where an LLM
call is recorded (``llm_requests.metadata.host_id`` / ``host_model_id``) and where the audit row is
written (``audit_log`` request metadata ``synthetic``). Background operations carry the origin of the
inbound request that submitted them in the task payload under :data:`PAYLOAD_KEY`; a task with no
origin is labelled ``background:<task type>``.

Switch: ``EVOLVING_PROFILE_API_HOST_ATTRIBUTION`` (default on; purely additive metadata keys).
"""

from __future__ import annotations

import os
import re
from collections.abc import Awaitable, Callable, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any

ENV_FLAG = "EVOLVING_PROFILE_API_HOST_ATTRIBUTION"
HEADER_HOST = b"x-ep-host"
HEADER_HOST_MODEL = b"x-ep-host-model"
HEADER_SYNTHETIC = b"x-ep-synthetic"
PAYLOAD_KEY = "_origin"
SYNTHETIC_VALUES = ("eval", "hook_probe")

_MAX_LEN = 120
_SAFE = re.compile(r"[^A-Za-z0-9._:/@+\- ]")

_origin_ctx: ContextVar[dict[str, str] | None] = ContextVar("ep_request_origin", default=None)
_synthetic_ctx: ContextVar[str | None] = ContextVar("ep_request_synthetic", default=None)


def attribution_enabled() -> bool:
    return os.environ.get(ENV_FLAG, "1").strip().lower() not in ("0", "false", "no", "off")


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("latin-1", "replace")
    text = _SAFE.sub("", str(value)).strip()[:_MAX_LEN]
    return text or None


def normalize_synthetic(value: Any) -> str | None:
    text = _clean(value)
    if text is None:
        return None
    text = text.lower()
    return text if text in SYNTHETIC_VALUES else None


def set_origin(host_id: Any = None, host_model_id: Any = None) -> Token:
    origin: dict[str, str] = {}
    host = _clean(host_id)
    model = _clean(host_model_id)
    if host:
        origin["host_id"] = host
    if model:
        origin["host_model_id"] = model
    return _origin_ctx.set(origin or None)


def reset_origin(token: Token) -> None:
    _origin_ctx.reset(token)


def current_origin() -> dict[str, str] | None:
    return _origin_ctx.get()


def set_synthetic(value: Any) -> Token:
    return _synthetic_ctx.set(normalize_synthetic(value))


def reset_synthetic(token: Token) -> None:
    _synthetic_ctx.reset(token)


def current_synthetic() -> str | None:
    return _synthetic_ctx.get()


def metadata_patch() -> dict[str, str]:
    """Keys merged into ``llm_requests.metadata``; empty when the switch is off or nothing is known."""
    patch: dict[str, str] = {}
    if attribution_enabled():
        origin = current_origin()
        if origin:
            patch.update(origin)
    synthetic = current_synthetic()
    if synthetic:
        patch["synthetic"] = synthetic
    return patch


def stamp_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Add the current origin to a task payload (in place); no-op without origin or when off."""
    if PAYLOAD_KEY in payload:
        return payload
    origin = current_origin() if attribution_enabled() else None
    synthetic = current_synthetic()
    if origin or synthetic:
        carried: dict[str, str] = dict(origin or {})
        if synthetic:
            carried["synthetic"] = synthetic
        payload[PAYLOAD_KEY] = carried
    return payload


@contextmanager
def bind_for_task(task_dict: dict[str, Any], task_type: str | None):
    """Bind the origin of a background task from its payload.

    The payload key is removed (like ``_schema``) so it does not leak into audit rows. Without a
    carried origin the work is labelled ``background:<task type>``.
    """
    carried = task_dict.pop(PAYLOAD_KEY, None)
    host_id = model_id = synthetic = None
    if isinstance(carried, dict):
        host_id = carried.get("host_id")
        model_id = carried.get("host_model_id")
        synthetic = carried.get("synthetic")
    if attribution_enabled():
        if not _clean(host_id):
            host_id = f"background:{task_type or 'unknown'}"
    else:
        host_id = model_id = None
    tok_o = set_origin(host_id, model_id)
    tok_s = set_synthetic(synthetic)
    try:
        yield
    finally:
        _synthetic_ctx.reset(tok_s)
        _origin_ctx.reset(tok_o)


Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


class RequestOriginMiddleware:
    """Bind the three origin headers for the duration of an HTTP request."""

    def __init__(self, app: Callable) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        host = model = synthetic = None
        for name, value in scope.get("headers") or ():
            if name == HEADER_HOST:
                host = value
            elif name == HEADER_HOST_MODEL:
                model = value
            elif name == HEADER_SYNTHETIC:
                synthetic = value
        if host is None and model is None and synthetic is None:
            await self.app(scope, receive, send)
            return
        tok_o = set_origin(host, model)
        tok_s = set_synthetic(synthetic)
        try:
            await self.app(scope, receive, send)
        finally:
            _synthetic_ctx.reset(tok_s)
            _origin_ctx.reset(tok_o)
