"""
LLM provider implementations.

This package contains concrete implementations of the LLMInterface for various providers.

Each class is imported on first use: ``litellm`` alone costs ~130 MB per process and ``google.genai`` ~22 MB,
and a deployment uses one or two providers (measured 2026-12-21).
"""

from importlib import import_module
from typing import Any

_LAZY = {
    "AnthropicLLM": "anthropic_llm",
    "ClaudeCodeLLM": "claude_code_llm",
    "CodexLLM": "codex_llm",
    "FireworksLLM": "fireworks_llm",
    "GeminiLLM": "gemini_llm",
    "GitHubCopilotLLM": "github_copilot_llm",
    "LiteLLMLLM": "litellm_llm",
    "LiteLLMRouterLLM": "litellm_router_llm",
    "LlamaCppLLM": "llamacpp_llm",
    "MockLLM": "mock_llm",
    "NoneLLM": "none_llm",
    "OpenAICompatibleLLM": "openai_compatible_llm",
    "OpenAIResponsesLLM": "openai_responses_llm",
}

__all__ = list(_LAZY)


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f".{module}", __name__), name)
    globals()[name] = value
    return value
