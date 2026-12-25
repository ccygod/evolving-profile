"""EP 状态目录与审计目录的统一取法。

环境变量 EVOLVING_PROFILE_STATE_ROOT 在**调用时**读取，不在导入时固定成常量：
测试与干跑常常先导入模块、再设置环境变量，导入时固定会让重定向失效，真实状态目录被写脏。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

ENV_STATE_ROOT = "EVOLVING_PROFILE_STATE_ROOT"
_LEGACY_PREFIXES = ("~/.evolving-profile", "$HOME/.evolving-profile")


def state_root() -> Path:
    return Path(os.environ.get(ENV_STATE_ROOT) or Path.home() / ".evolving-profile")


def bank_id() -> str:
    """The memory bank of this installation: the environment first, then codex.json."""
    if os.environ.get("EVOLVING_PROFILE_BANK_ID"):
        return os.environ["EVOLVING_PROFILE_BANK_ID"]
    try:
        return json.loads((state_root() / "codex.json").read_text(encoding="utf-8")).get("bankId") or "personal-memory"
    except (OSError, ValueError, AttributeError):
        return "personal-memory"


def audit_root() -> Path:
    return state_root() / "audit"


def resolve(value) -> Path:
    """配置里的路径值。显式绝对路径以配置为准；写成 ~/.evolving-profile/... 的视同默认值，
    随 EVOLVING_PROFILE_STATE_ROOT 改到新的状态目录（环境变量没设时与 expanduser 完全一致）。"""
    text = str(value)
    if os.environ.get(ENV_STATE_ROOT):
        for prefix in _LEGACY_PREFIXES:
            if text == prefix or text.startswith(prefix + "/"):
                return state_root() / text[len(prefix):].lstrip("/")
    return Path(os.path.expanduser(text))
