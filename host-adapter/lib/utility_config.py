"""效用闭环（工作流 K）配置读取：config/utility.json 深合并覆盖，路径都落在状态目录下。"""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

_LIB = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = _LIB.parents[1] / "config" / "utility.json"

_FALLBACK = {
    "paths": {"credits_db": "eval/utility/credits.sqlite", "replay_dir": "eval/utility/replay",
              "shadow_log": "eval/utility/router-shadow.jsonl", "arbiter_export": "eval/utility/arbiter-labels.jsonl"},
    "host_family": {"claude-code": "claude", "claude-desktop": "claude", "codex": "codex", "antigravity": "antigravity"},
    "data": {"window_days": 30, "prompt_origins": ["user_direct"]},
    "replay": {"nightly_max_turns": 12, "nightly_max_tokens": 400000, "high_leverage_fraction": 0.12,
               "control_fraction": 0.05, "runs_initial": 1, "runs_escalated": 3, "max_single_drops": 4,
               "chars_per_token": 2.0, "assumed_output_tokens": 1200, "overhead_tokens": 300,
               "leverage_signal_types": ["correction", "explicit_negative", "reask", "test_failed", "build_failed",
                                         "commit_reverted", "change_discarded", "silent_failure"],
               "min_signal_confidence": 0.6, "first_delivery_leverage": False, "request_timeout_s": 180,
               "model_env": {"base_url": "EP_UTILITY_REPLAY_BASE_URL", "api_key": "EP_UTILITY_REPLAY_API_KEY",
                             "model": "EP_UTILITY_REPLAY_MODEL"},
               "judge_env": {"base_url": "EP_UTILITY_JUDGE_BASE_URL", "api_key": "EP_UTILITY_JUDGE_API_KEY",
                             "model": "EP_UTILITY_JUDGE_MODEL"}},
    "judge": {"require_different_family": True, "swap_positions": True},
    "credits": {"min_samples": 3, "strong_mean": 1.2, "weak_mean": 0.4},
    "demotion": {"suggest_enabled": True, "apply_enabled": False, "min_samples": 5, "cumulative_score_at_or_below": -4,
                 "fallback_enabled": True, "fallback_primary_confidence_below": 0.2, "fallback_limit": 3},
    "correction_ranking": {"enabled": False, "penalty": 0.08, "half_life_days": 30, "max_penalty": 0.15},
    "report": {"min_samples_per_host": 30, "top_harmful": 10, "passive_min_turns_per_arm": 30},
    "thompson_ranking": {"enabled": False, "exploration_slots": 1, "explore_below_samples": 2, "prior_alpha": 2.0,
                         "prior_beta": 2.0, "requires_net_gate": True, "gate_open": False},
    "policy_router": {"enabled": False, "shadow_only": True,
                      "strategies": ["zero_inject", "preference_only", "minimal_top3", "standard", "wide_top20"],
                      "min_shadow_decisions_to_enable": 200},
    "arbiter": {"enabled": False, "min_labels_to_train": 500},
    "judge_scale_v2": {"enabled": False, "tie_band": 0.25, "judge_output_tokens": 400, "template_tokens": 600,
                       "background_tokens": 800},
    "sampling_split": {"enabled": False, "debug_share": 0.4},
}

# 新机制开关：配置里的 enabled 为默认，同名环境变量（可经 EP 开关文件设置）设了就以它为准。
FEATURE_ENV = {"judge_scale_v2": "EP_UTILITY_JUDGE_SCALE_V2", "sampling_split": "EP_UTILITY_SAMPLING_SPLIT"}


def feature_enabled(cfg: dict, name: str, environ=None) -> bool:
    """judge_scale_v2 / sampling_split 是否打开。环境变量取 1/true/on/yes 为开、0/false/off/no 为关，其余值忽略。"""
    environ = os.environ if environ is None else environ
    raw = str(environ.get(FEATURE_ENV[name], "")).strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    return bool((cfg.get(name) or {}).get("enabled"))


def _merge(base: dict, extra: dict) -> dict:
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value
    return base


def state_root() -> Path:
    return Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or (Path.home() / ".evolving-profile"))


# 开关已在配置里，但读路径（recall_delivery 等）还没有调用对应模块：翻了没有效果。启动时提示一次，免得无声无息。
UNWIRED_SWITCHES = {
    ("thompson_ranking", "enabled"): "K5 后验采样排序只在 utility_policies 里实现，召回排序没有调用它",
    ("policy_router", "enabled"): "K7 策略路由只在 utility_policies 里实现，注入路径没有调用它",
    ("arbiter", "enabled"): "K8 本地仲裁器没有训练实现（只有标签导出）",
}
_NOTICED: set = set()


def notice_unwired(cfg: dict, *, stream=None) -> list[str]:
    """打开了未接线的开关就往 stderr 提示一次（每进程每开关一次），返回本次新提示的开关名。"""
    shown = []
    for (section, key), why in UNWIRED_SWITCHES.items():
        name = f"utility.{section}.{key}"
        if (cfg.get(section) or {}).get(key) and name not in _NOTICED:
            _NOTICED.add(name)
            shown.append(name)
            print(f"[EP] {name} 已打开，但它没有读取方：{why}；翻了不会改变任何行为。", file=stream or sys.stderr)
    return shown


def load_config(path: str | Path | None = None, overrides: dict | None = None) -> dict:
    """内置默认 → config/utility.json（或 path）→ overrides。文件缺失或损坏时退回内置默认。"""
    cfg = copy.deepcopy(_FALLBACK)
    target = Path(path) if path else DEFAULT_CONFIG_PATH
    try:
        _merge(cfg, json.loads(target.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    _merge(cfg, overrides or {})
    notice_unwired(cfg)
    return cfg


def resolve_path(cfg: dict, key: str) -> Path:
    raw = Path(os.path.expanduser(str(cfg["paths"][key])))
    return raw if raw.is_absolute() else state_root() / raw


def family_of_host(cfg: dict, host: str | None) -> str:
    host = str(host or "unknown")
    return str((cfg.get("host_family") or {}).get(host) or host)


_MODEL_FAMILIES = (("claude", ("claude", "fable", "opus", "sonnet", "haiku")), ("openai", ("gpt", "o1", "o3", "o4", "codex")),
                   ("gemini", ("gemini", "gemma")), ("qwen", ("qwen",)), ("deepseek", ("deepseek",)),
                   ("doubao", ("doubao", "seed")), ("glm", ("glm", "zhipu")), ("kimi", ("kimi", "moonshot")))


def family_of_model(model: str | None) -> str:
    text = str(model or "").lower()
    for family, needles in _MODEL_FAMILIES:
        if any(n in text for n in needles):
            return family
    return "unknown"
