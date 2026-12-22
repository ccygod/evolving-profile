"""Per-call Gemini safety settings, apart from ``gemini_llm`` so that other providers need not import google.genai."""

from contextvars import ContextVar

_safety_settings_ctx: ContextVar[list | None] = ContextVar("gemini_safety_settings", default=None)
