"""压缩后重新注入交接卡（EP 7.0 PRD C5 读路径侧）。

宿主桥接在压缩后的首轮带 ``ep_post_compact``（并设环境变量 EVOLVING_PROFILE_POST_COMPACT=1）；
Codex 没有桥接，由 SessionStart 的 ``source=compact`` 判断。收到信号的那一轮：
1. 清掉本会话"已送达未变"的去重状态（压缩后模型已看不到之前送达的内容）；
2. 调 events/handoff.py 的 handoff_card(session_id) 生成交接卡，放进注入的锚点位置；
   events 在源码仓是 host-adapter 的同级目录，在运行侧是 ~/.evolving-profile/events（与 runtime/ 不并列），
   两处都找；导入失败或 found=false 时返回空，调用方沿用现有纪要/检查点路径，不报错。
开关：EVOLVING_PROFILE_POST_COMPACT_HANDOFF（默认 on；off 时不注入交接卡，去重清零照做）。
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

ENV_SWITCH = "EVOLVING_PROFILE_POST_COMPACT_HANDOFF"
ENV_SIGNAL = "EVOLVING_PROFILE_POST_COMPACT"
ENV_EVENTS_DIR = "EP_EVENTS_DIR"
TAG = "evolving_profile_handoff_card"
_MODULE = None


def enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get(ENV_SWITCH) or "on").strip().casefold() not in ("0", "off", "false", "no")


def post_compact_signal(hook_input: dict | None, env=None, *, source: str | None = None) -> bool:
    env = os.environ if env is None else env
    hook_input = hook_input if isinstance(hook_input, dict) else {}
    flag = hook_input.get("ep_post_compact")
    if isinstance(flag, dict):
        flag = flag.get("post_compact", True)
    if flag:
        return True
    if str(env.get(ENV_SIGNAL) or "").strip() in ("1", "true", "on"):
        return True
    return str(source or hook_input.get("source") or "").strip().casefold() == "compact"


def _candidate_dirs(env) -> list[Path]:
    dirs = []
    if env.get(ENV_EVENTS_DIR):
        dirs.append(Path(env[ENV_EVENTS_DIR]))
    here = Path(__file__).resolve()
    dirs.append(here.parents[2] / "events")              # 源码仓：<repo>/events
    dirs.append(here.parents[3] / "events")              # 运行侧：~/.evolving-profile/runtime/host-adapter -> ~/.evolving-profile/events
    dirs.append(Path.home() / ".evolving-profile" / "events")
    return dirs


def load_handoff(env=None):
    """按文件路径加载 events/handoff.py（它自己会把所在目录放进 sys.path 以导入 episode_schema）。"""
    global _MODULE
    if _MODULE is not None:
        return _MODULE
    env = os.environ if env is None else env
    for directory in _candidate_dirs(env):
        path = directory / "handoff.py"
        if not path.is_file():
            continue
        try:
            spec = importlib.util.spec_from_file_location("ep_events_handoff", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)  # type: ignore[union-attr]
            _MODULE = module
            return module
        except Exception:  # noqa: BLE001 — 换下一个候选目录
            sys.modules.pop("ep_events_handoff", None)
            continue
    return None


def card_block(session_id: str, *, env=None, loader=None) -> tuple[str, dict]:
    """(注入块, 回执)。找不到纪要、导入失败或开关关时注入块为空。"""
    env = os.environ if env is None else env
    receipt = {"enabled": enabled(env), "found": False, "source": None}
    if not receipt["enabled"] or not session_id or session_id == "unknown":
        return "", receipt
    try:
        module = (loader or load_handoff)(env)
        if module is None:
            receipt["error"] = "events_handoff_unavailable"
            return "", receipt
        card = module.handoff_card(session_id)
        if not card.get("found"):
            return "", receipt
        text = module.render_card(card)
    except Exception as error:  # noqa: BLE001 — 回退到现有路径，不报错
        receipt["error"] = type(error).__name__
        return "", receipt
    receipt.update(found=True, source=card.get("source"), degraded=bool(card.get("degraded")),
                   prohibitions=len(card.get("prohibitions") or []), chars=len(text))
    body = str(text).replace("</" + TAG + ">", "")
    if card.get("source") == "raw_events":
        # 没有纪要时的卡是从用户原话里规则匹配出来的，不是经过整理的结论：不能说"仍然有效"
        header = "上下文刚被压缩。下面是从最近的用户原话里规则匹配出的线索，可能有误：以下可能是用户提过的约束，请以用户原话为准（当前用户要求优先）："
    else:
        header = "上下文刚被压缩，以下是压缩前的交接卡（不许做的事仍然有效；当前用户要求优先）："
    return (f'<{TAG} source="{card.get("source") or "unknown"}" reason="post_compact">\n'
            + header + "\n" + body + f"\n</{TAG}>"), receipt


def on_post_compact(session_id: str, hook_input: dict | None = None, *, env=None, reset=None, loader=None) -> tuple[str, dict]:
    """压缩后首轮：清去重状态并返回交接卡注入块。"""
    try:
        if reset is None:
            from guidance_entry import reset_session_delivery as reset
        reset(session_id)
    except Exception:  # noqa: BLE001
        pass
    return card_block(session_id, env=env, loader=loader)
