"""压缩后重新注入交接卡（EP 7.0 PRD C5 读路径侧）。

宿主桥接在压缩后的首轮带 ``ep_post_compact``（并设环境变量 EVOLVING_PROFILE_POST_COMPACT=1）；
Codex 没有桥接，由 SessionStart 的 ``source=compact`` 判断。收到信号的那一轮：
1. 清掉本会话"已送达未变"的去重状态（压缩后模型已看不到之前送达的内容）；
2. 调 events/handoff.py 的 handoff_card(session_id) 生成交接卡，放进注入的锚点位置；
   events 在源码仓是 host-adapter 的同级目录，在运行侧是 ~/.evolving-profile/events（与 runtime/ 不并列），
   两处都找；导入失败或 found=false 时返回空，调用方沿用现有纪要/检查点路径，不报错。
开关：EVOLVING_PROFILE_POST_COMPACT_HANDOFF（默认 on；off 时不注入交接卡，去重清零照做）。

回执落盘：每次生成交接卡后向 <状态目录>/audit/handoff-card-receipts.jsonl 追加一行元数据（时间、会话 id 的哈希、宿主、来源、
各栏条数与字符数、卡片正文的哈希），状态服务的 /api/ep7/handoff 读它。落盘失败不影响交接卡本身。
开关：EVOLVING_PROFILE_HANDOFF_RECEIPT（默认 on，设 0 不落盘）；EVOLVING_PROFILE_HANDOFF_RECEIPT_BODY（默认 off，设 1 才把卡片正文也写进回执）。
"""
from __future__ import annotations

import datetime
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from .quiet_failures import note as _note_quiet

ENV_SWITCH = "EVOLVING_PROFILE_POST_COMPACT_HANDOFF"
ENV_SIGNAL = "EVOLVING_PROFILE_POST_COMPACT"
ENV_EVENTS_DIR = "EP_EVENTS_DIR"
ENV_RECEIPT = "EVOLVING_PROFILE_HANDOFF_RECEIPT"
ENV_RECEIPT_BODY = "EVOLVING_PROFILE_HANDOFF_RECEIPT_BODY"
RECEIPT_FILE = "handoff-card-receipts.jsonl"
CARD_COLUMNS = ("recent", "goal", "prohibitions", "constraints", "decisions", "progress", "next_steps", "rejected", "source_ids")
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


def receipts_enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get(ENV_RECEIPT) or "on").strip().casefold() not in ("0", "off", "false", "no")


def _receipt_path(env):
    """回执文件路径。env 不是进程环境时（测试、干跑传入的字典）只有字典里显式给了状态目录才写，
    避免单元测试把假回执写进真实审计目录；pytest 运行中同理，除非显式指定了状态目录。"""
    explicit = env.get("EVOLVING_PROFILE_STATE_ROOT")
    if not explicit and (env is not os.environ or os.environ.get("PYTEST_CURRENT_TEST")):
        return None
    from .ep_paths import audit_root
    return (Path(explicit) / "audit" if explicit else audit_root()) / RECEIPT_FILE


def _column_stats(card: dict) -> dict:
    stats = {}
    for key in CARD_COLUMNS:
        items = [str(x) for x in (card.get(key) or [])]
        stats[key] = {"count": len(items), "chars": sum(len(x) for x in items)}
    return stats


def write_receipt(session_id: str, receipt: dict, card: dict | None, text: str, env=None) -> bool:
    """追加一行回执；任何失败都吞掉并返回 False，不能影响交接卡。默认只存元数据，正文由 ENV_RECEIPT_BODY 控制。"""
    try:
        env = os.environ if env is None else env
        if not receipts_enabled(env) or not receipt.get("enabled"):
            return False
        path = _receipt_path(env)
        if path is None:
            return False
        card = card if isinstance(card, dict) else {}
        row = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
               "session_hash": hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()[:16],
               "host": env.get("EVOLVING_PROFILE_HOST_ID") or None,
               "found": bool(receipt.get("found")), "source": receipt.get("source"), "degraded": bool(receipt.get("degraded")),
               "truncated": bool(card.get("truncated")), "chars": len(text or ""),
               "columns": _column_stats(card) if receipt.get("found") else {},
               "body_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest() if text else None}
        if receipt.get("error"):
            row["error"] = str(receipt["error"])[:80]
        if text and str(env.get(ENV_RECEIPT_BODY) or "off").strip().casefold() in ("1", "on", "true", "yes"):
            row["body"] = text
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        from lib.mechanism_fires import fire
        fire("handoff_receipt", False)  # 只留档，不改输出
        if "body" in row:
            fire("handoff_receipt_body", False)
        return True
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("handoff_entry.write_receipt", quiet_exc)
        return False


def card_block(session_id: str, *, env=None, loader=None) -> tuple[str, dict]:
    """(注入块, 回执)。找不到纪要、导入失败或开关关时注入块为空。生成过卡片的（含没找到纪要、出错的）都落一行回执。"""
    env = os.environ if env is None else env
    card_ref: dict = {}
    block, receipt = _card_block(session_id, env, loader, card_ref)
    write_receipt(session_id, receipt, card_ref.get("card"), card_ref.get("text", ""), env)
    return block, receipt


def _card_block(session_id: str, env, loader, card_ref: dict) -> tuple[str, dict]:
    receipt = {"enabled": enabled(env), "found": False, "source": None}
    if not receipt["enabled"] or not session_id or session_id == "unknown":
        return "", receipt
    try:
        module = (loader or load_handoff)(env)
        if module is None:
            receipt["error"] = "events_handoff_unavailable"
            return "", receipt
        card = module.handoff_card(session_id)
        card_ref["card"] = card
        if not card.get("found"):
            return "", receipt
        text = module.render_card(card)
        card_ref["text"] = str(text)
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
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("handoff_entry.on_post_compact", quiet_exc)
    return card_block(session_id, env=env, loader=loader)
