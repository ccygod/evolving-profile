"""各宿主钩子入口统一的宿主 / 模型标识解析。

不再把"没拿到标识"默认记成 codex 或 unknown：识别不出时记为 ``unidentified:<入口名>``，
这样事后能看出是哪个入口漏了。Codex 自己的钩子没有环境变量，靠 Codex 特有标记识别。
"""
from __future__ import annotations

import os

UNIDENTIFIED = "unidentified"
_HOST_ENV_KEYS = ("EVOLVING_PROFILE_HOST_ID", "HINDSIGHT_AGENT_NAME", "EVOLVING_PROFILE_AGENT_NAME")
_MODEL_ENV_KEYS = ("EVOLVING_PROFILE_MODEL_ID", "ANTHROPIC_MODEL")


def unidentified(entry: str) -> str:
    return f"{UNIDENTIFIED}:{str(entry or 'unknown_entry').strip() or 'unknown_entry'}"


def is_unidentified(value) -> bool:
    return str(value or "").startswith(UNIDENTIFIED + ":")


def _claude_host(env) -> str | None:
    cowork = str(env.get("CLAUDE_CODE_IS_COWORK") or "").strip().lower() in ("1", "true", "yes")
    entry = str(env.get("CLAUDE_CODE_ENTRYPOINT") or "").strip().lower()
    if cowork or entry in ("local-agent", "claude-desktop", "desktop"):
        return "claude-desktop"
    if entry == "cli":
        return "claude-cli"
    if entry or str(env.get("CLAUDECODE") or "").strip():
        return "claude-code"
    return None


def resolve_host_id(entry: str, hook_input: dict | None = None, env=None) -> str:
    """顺序：显式环境变量 > 钩子输入里的 host_id > Claude / Codex 特有标记 > unidentified:<entry>。"""
    env = os.environ if env is None else env
    for key in _HOST_ENV_KEYS:
        value = str(env.get(key) or "").strip()
        if value:
            return value
    hook_input = hook_input if isinstance(hook_input, dict) else {}
    explicit = str(hook_input.get("host_id") or "").strip()
    if explicit:
        return explicit
    claude = _claude_host(env)
    if claude:
        return claude
    transcript = str(hook_input.get("transcript_path") or "").replace("\\", "/")
    if "/.claude/" in transcript:
        return "claude-code"
    if any(str(env.get(key) or "").strip() for key in ("CODEX_HOME", "CODEX_THREAD_ID", "CODEX_SANDBOX", "CODEX_CI")) \
            or "/.codex/" in transcript:
        return "codex"
    return unidentified(entry)


def resolve_model_id(entry: str, hook_input: dict | None = None, env=None) -> str:
    """模型标识：钩子输入的 model > 环境变量 > unidentified:<entry>。"""
    env = os.environ if env is None else env
    hook_input = hook_input if isinstance(hook_input, dict) else {}
    value = str(hook_input.get("model") or "").strip()
    if value:
        return value
    for key in _MODEL_ENV_KEYS:
        value = str(env.get(key) or "").strip()
        if value:
            return value
    return unidentified(entry)
