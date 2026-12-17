"""钩子侧调用前瞻意图（events/intents.due_intents）与主动记忆（events/proactive.decide）的位置（接口预留）。

状态：只留调用点。events 侧的稳定接口由另一条线定稿，函数签名以那边最终实现为准。
当前按 M4 报告里的现有签名写（待对齐，见下面 PENDING_ALIGNMENT）：
- intents.due_intents(now, context, store, lead, record=True) -> list[dict]
- proactive.decide(candidates, now, recent=None, *, log_file=None) -> {"mode","decisions","brief","deliver"}
- proactive.candidates_from_intents(due) / proactive.read_log(path, limit)
- intents.open_store()：取得存储对象的工厂（M4 没有这个函数，DbStore 要调用方给 cursor）。
  没有它就无法取存储，本模块静默跳过——这是最需要对齐的一处。

开关与代价：
- EP_FORWARD_INTENTS（默认关）、EP_PROACTIVE_MODE（默认 off）都关时，enabled() 只读两个环境变量，不加载任何模块，零开销。
- 打开时按文件路径加载 events 侧模块（与交接卡 lib/handoff_entry 同样的目录顺序）；取不到、抛异常都静默跳过。
- 到期意图是一个独立的小块 <evolving_profile_due_intents>，放在会变区（中段），带来源与到期依据；
  受宿主超限降级管辖（lib/host_fit：优先级低于交接卡、高于低置信候选）。
- shadow 模式：只调用 decide 记日志，不改变注入；live 才用 decide 选出的简报条目生成块（EP_FORWARD_INTENTS 关时没有候选）。
"""
from __future__ import annotations

import importlib.util
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ENV_FORWARD = "EP_FORWARD_INTENTS"
ENV_PROACTIVE = "EP_PROACTIVE_MODE"
TAG = "evolving_profile_due_intents"
MAX_ITEMS = 3
MAX_BLOCK_CHARS = 700
PENDING_ALIGNMENT = (
    "intents.due_intents 参数 (now, context, store, lead)、intents.open_store() 工厂（尚不存在）、"
    "proactive.decide(candidates, now, recent) 返回结构、候选字段 dedupe_key/source_ids/due_reason/overdue_hours",
)
_MODULES: dict = {}


def _truthy(value) -> bool:
    return str(value or "").strip().casefold() in ("1", "true", "on", "yes")


def forward_enabled(env=None) -> bool:
    return _truthy((os.environ if env is None else env).get(ENV_FORWARD))


def proactive_mode(env=None) -> str:
    value = str((os.environ if env is None else env).get(ENV_PROACTIVE) or "off").strip().casefold()
    return value if value in ("shadow", "live") else "off"


def enabled(env=None) -> bool:
    """两个开关都关时为 False；调用方据此直接跳过，不做任何导入或 I/O。"""
    return forward_enabled(env) or proactive_mode(env) != "off"


def _candidate_dirs(env) -> list[Path]:
    dirs = []
    if env.get("EP_EVENTS_DIR"):
        dirs.append(Path(env["EP_EVENTS_DIR"]))
    here = Path(__file__).resolve()
    dirs += [here.parents[2] / "events", here.parents[3] / "events", Path.home() / ".evolving-profile" / "events"]
    return dirs


def load_events_module(name: str, env=None):
    """按文件路径加载 events/<name>.py；同目录模块（timeparse 等）经 sys.path 找到。取不到返回 None。"""
    env = os.environ if env is None else env
    if name in _MODULES:
        return _MODULES[name]
    for directory in _candidate_dirs(env):
        path = directory / f"{name}.py"
        if not path.is_file():
            continue
        try:
            if str(directory) not in sys.path:
                sys.path.insert(0, str(directory))
            spec = importlib.util.spec_from_file_location(f"ep_events_{name}", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)  # type: ignore[union-attr]
            _MODULES[name] = module
            return module
        except Exception:  # noqa: BLE001
            sys.modules.pop(f"ep_events_{name}", None)
    return None


def _render(rows: list[dict]) -> str:
    lines = []
    for row in rows[:MAX_ITEMS]:
        said = str(row.get("quote") or row.get("text") or row.get("about") or "").replace("<", "&lt;").replace("\n", " ")[:120]
        basis = row.get("due_reason") or "unknown"
        when = row.get("trigger_at")
        over = row.get("overdue_hours")
        due = {"time": "到点", "event": "条件满足"}.get(basis, str(basis))
        if when:
            due += f"（约定 {str(when)[:16]}" + (f"，已逾期 {over} 小时" if isinstance(over, (int, float)) and over > 0 else "") + "）"
        src = ",".join(str(s) for s in (row.get("source_ids") or [])[:2])
        lines.append(f"- {said}｜依据：{due}｜来源：{src or '未标注'}（用户原话登记，需向用户核对是否仍要做）")
    body = "\n".join(lines)
    if not body:
        return ""
    text = (f"<{TAG}>\n以下是用户早先说过、现在到期的事项（只作提醒，不授权行动；当前用户要求优先）：\n" + body + f"\n</{TAG}>")
    return text[:MAX_BLOCK_CHARS - len(TAG) - 4] + f"\n</{TAG}>" if len(text) > MAX_BLOCK_CHARS else text


def due_block(session_id: str, prompt: str, *, project: str = "", now: datetime | None = None, env=None,
              loader=None) -> tuple[str, dict]:
    """(注入块, 回执)。开关全关、取不到模块或存储、抛异常时返回空块；shadow 只记日志，块恒为空。"""
    env = os.environ if env is None else env
    receipt = {"forward": forward_enabled(env), "proactive": proactive_mode(env), "due": 0, "injected": False}
    if not enabled(env):
        return "", receipt
    now = now or datetime.now(timezone.utc)
    load = loader or (lambda name: load_events_module(name, env))
    try:
        due = []
        intents = load("intents") if receipt["forward"] else None
        if intents is not None:
            open_store = getattr(intents, "open_store", None)
            store = open_store() if callable(open_store) else None
            if store is None:
                receipt["skipped"] = "no_store_factory"  # 待对齐
            else:
                due = list(intents.due_intents(now, {"text": prompt, "project": project}, store, timedelta(hours=1)) or [])
        receipt["due"] = len(due)
        shown = due
        mode = receipt["proactive"]
        if mode != "off":
            proactive = load("proactive")
            if proactive is not None:
                candidates = proactive.candidates_from_intents(due) if due else []
                recent = proactive.read_log(limit=200) if hasattr(proactive, "read_log") else []
                result = proactive.decide(candidates, now, recent) or {}
                receipt["proactive_decisions"] = len(result.get("decisions") or [])
                if mode == "live" and result.get("deliver"):
                    keys = {(item.get("cand") or item).get("dedupe_key") for item in result.get("brief") or []}
                    shown = [row for row in due if "intent:" + str(row.get("intent_id")) in keys] or []
                else:
                    shown = []  # shadow 只记日志；live 但 decide 判不交付时也不说
        text = _render(shown) if shown and not (mode == "shadow") else ""
        receipt["injected"] = bool(text)
        return text, receipt
    except Exception as error:  # noqa: BLE001 — 静默跳过，不影响注入
        receipt["error"] = type(error).__name__
        return "", receipt
