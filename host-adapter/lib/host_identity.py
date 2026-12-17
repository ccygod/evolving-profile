"""各宿主钩子入口统一的宿主 / 模型标识解析。

不再把"没拿到标识"默认记成 codex 或 unknown：识别不出时记为 ``unidentified:<入口名>``，
这样事后能看出是哪个入口漏了。Codex 自己的钩子没有环境变量，靠 Codex 特有标记识别。
"""
from __future__ import annotations

import json
import os
import re

UNIDENTIFIED = "unidentified"
_HOST_ENV_KEYS = ("EVOLVING_PROFILE_HOST_ID", "HINDSIGHT_AGENT_NAME", "EVOLVING_PROFILE_AGENT_NAME")
_MODEL_ENV_KEYS = ("EVOLVING_PROFILE_MODEL_ID", "ANTHROPIC_MODEL")
_MODEL_INPUT_KEYS = ("model", "model_id", "modelName", "model_name")
_MODEL_DICT_KEYS = ("id", "model_id", "name", "display_name")
# 7.0 A6：调 API 的请求统一带的两个头（名字由本文件定，调用点引用常量，不各写各的）。
HEADER_HOST = "X-EP-Host"
HEADER_HOST_MODEL = "X-EP-Host-Model"

# 注册表（config/host-integrations.v1.json）与历史写法 -> 库内标签用的规范名。
# 只映射确知的别名；其余原样返回，不替人猜。
HOST_ALIASES = {
    "claude_code_cli": "claude-cli",
    "claude_code_desktop_local": "claude-desktop",
    "claude_desktop_chat": "claude-desktop",
    "doubao_work": "doubao",
    "workbuddy-desktop": "workbuddy",
    "trae-cn": "trae",
    "trae_cn": "trae",
    "antigravity-cli": "antigravity",
    "agy": "antigravity",
}
KNOWN_HOSTS = frozenset(HOST_ALIASES.values()) | {"codex", "claude-code", "claude-cli", "claude-desktop", "antigravity",
                                                  "trae", "workbuddy", "doubao", "wps"}
# MCP initialize 的 clientInfo.name 子串 -> 宿主。只在环境变量拿不到宿主时兜底，且取不准 Claude 的三种形态，
# 统一给 claude-code（桌面与命令行的区分只能靠钩子环境变量）。子串名需要探针核实，见 docs 报告。
CLIENT_INFO_HOSTS = (
    ("codex", "codex"), ("antigravity", "antigravity"), ("agy", "antigravity"), ("trae", "trae"),
    ("workbuddy", "workbuddy"), ("codebuddy", "workbuddy"), ("doubao", "doubao"), ("wps", "wps"),
    ("claude", "claude-code"),
)
# 宿主自己把思考档位拼进模型名（"gemini-4-hydrogen-high"）；归一前先拆出来，否则同一模型被当成多个。
EFFORT_SUFFIX = re.compile(r"-(?:tiered-)?(?:minimal|low|medium|high|xhigh|max)$")
EFFORT_SUFFIX_HOSTS = frozenset({"antigravity"})
# 不是真实模型的占位值
PLACEHOLDER_MODELS = frozenset({"<synthetic>", "synthetic", "none", "null", "unknown", "default"})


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


def canonical_host_id(raw) -> str:
    """规范化宿主名：去空白与大小写，已知别名映射到库内标签用的名字；未知名字原样（小写）返回。"""
    value = str(raw or "").strip()
    if not value or is_unidentified(value):
        return value
    lowered = value.lower()
    return HOST_ALIASES.get(lowered, lowered if lowered in KNOWN_HOSTS else value)


def host_from_client_info(client_info) -> str | None:
    """MCP initialize 的 clientInfo.name -> 宿主；认不出返回 None（调用方继续记 unidentified:<入口>）。"""
    name = str((client_info or {}).get("name") if isinstance(client_info, dict) else client_info or "").strip().lower()
    if not name:
        return None
    for needle, host in CLIENT_INFO_HOSTS:
        if needle in name:
            return host
    return None


def resolve_host_id(entry: str, hook_input: dict | None = None, env=None) -> str:
    """顺序：显式环境变量 > 钩子输入里的 host_id > Claude / Codex 特有标记 > unidentified:<entry>。"""
    env = os.environ if env is None else env
    for key in _HOST_ENV_KEYS:
        value = str(env.get(key) or "").strip()
        if value:
            return canonical_host_id(value)
    hook_input = hook_input if isinstance(hook_input, dict) else {}
    explicit = str(hook_input.get("host_id") or "").strip()
    if explicit:
        return canonical_host_id(explicit)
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


def _model_text(value) -> str:
    """钩子输入里的模型字段可能是字符串，也可能是 {id, display_name} 这样的对象。"""
    if isinstance(value, dict):
        for key in _MODEL_DICT_KEYS:
            text = str(value.get(key) or "").strip()
            if text:
                return text
        return ""
    return str(value or "").strip()


def _usable_model(text: str) -> str:
    text = str(text or "").strip()
    return "" if not text or text.lower() in PLACEHOLDER_MODELS else text


def model_from_transcript(path, max_lines: int = 400, max_bytes: int = 400_000) -> str:
    """从转录尾部找最近一次的模型标识：Claude 的 message.model、Codex 的 turn_context.payload.model。读不到返回空串。"""
    try:
        file_path = str(path or "")
        if not file_path or not os.path.isfile(file_path):
            return ""
        size = os.path.getsize(file_path)
        with open(file_path, "rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
                handle.readline()
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for raw in reversed(lines[-max_lines:]):
        if '"model"' not in raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        message = row.get("message") if isinstance(row.get("message"), dict) else {}
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        for candidate in (message.get("model"), payload.get("model"), row.get("model")):
            text = _usable_model(_model_text(candidate))
            if text:
                return text
    return ""


def resolve_model_id(entry: str, hook_input: dict | None = None, env=None) -> str:
    """模型标识：钩子输入的 model（字符串或对象）> 环境变量 > 转录尾部 > unidentified:<entry>。

    Claude Code 的 UserPromptSubmit 不带 model，由桥接缓存的会话模型补进 hook_input["model"]；
    这里的转录回退是桥接之外（Codex 等）的兜底。"""
    env = os.environ if env is None else env
    hook_input = hook_input if isinstance(hook_input, dict) else {}
    for key in _MODEL_INPUT_KEYS:
        value = _usable_model(_model_text(hook_input.get(key)))
        if value:
            return value
    for key in _MODEL_ENV_KEYS:
        value = _usable_model(env.get(key) or "")
        if value:
            return value
    value = model_from_transcript(hook_input.get("transcript_path"))
    if value:
        return value
    return unidentified(entry)


def normalize_host_model(raw, host: str = "") -> dict:
    """宿主模型原始标识 -> {normalized, effort, raw}。归一规则只引用 lib/model_tiers.normalize_model_id。
    antigravity 把思考档位拼在模型名后，先拆出来；拆不出或归一模块不可用时，原样小写返回，不抛异常。"""
    text = str(raw or "").strip()
    effort = None
    if text and not is_unidentified(text) and canonical_host_id(host) in EFFORT_SUFFIX_HOSTS:
        match = EFFORT_SUFFIX.search(text.lower())
        if match:
            effort = match.group(0).lstrip("-")
            text = text[:match.start()]
    try:
        from .model_tiers import normalize_model_id
        normalized = normalize_model_id(text)
    except Exception:  # noqa: BLE001
        normalized = text.lower() or f"{UNIDENTIFIED}:empty"
    return {"normalized": normalized, "effort": effort, "raw": str(raw or "")}


def _header_safe(value: str, limit: int = 120) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._:@+\-/<>]", "_", str(value or "").strip())
    return cleaned[:limit]


def attribution_headers(entry: str, hook_input: dict | None = None, env=None) -> dict:
    """调 API / 控制器的请求上统一加的两个头：宿主与（归一后的）宿主模型。永不抛异常，识别不出记 unidentified:<入口>。"""
    try:
        host = resolve_host_id(entry, hook_input, env)
        raw_model = resolve_model_id(entry, hook_input, env)
        model = raw_model if is_unidentified(raw_model) else normalize_host_model(raw_model, host)["normalized"]
        return {HEADER_HOST: _header_safe(host), HEADER_HOST_MODEL: _header_safe(model)}
    except Exception:  # noqa: BLE001
        value = _header_safe(unidentified(entry))
        return {HEADER_HOST: value, HEADER_HOST_MODEL: value}
