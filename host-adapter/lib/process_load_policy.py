"""H3 加载策略：成功经验在任务开始前按需加载；排障经验只在对应故障出现时注入，不常驻。

两个纯函数：
- ``classify_experience(record)``：把一条过程记忆分成 success（成功经验）、troubleshooting（排障经验）、
  noise（原始工具回执等，本身不是经验）、unclassified。
- ``select_for_load(records, *, moment, error_text)``：按时机挑。moment="task_start" 只给成功经验；
  moment="fault" 只给与故障特征匹配的排障经验；排障经验在没有故障特征时一条都不给。

故障匹配只做确定性的特征比对：失败签名精确命中，或错误文本与记录正文共享足够长的专有片段
（错误码、异常类名、路径片段、带数字的标识）。拿不准的不丢弃，标 ``match: "weak"`` 一起给，
取舍交给模型（原则 2）。

开关 ``EVOLVING_PROFILE_PROCESS_LOAD_POLICY`` 默认关；关闭时 ``select_for_load`` 原样返回，不改变现有行为。
登记（原则 10）：补的是"常驻注入排障经验占上下文、且在没有故障时误导"这一短板。
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable

SUCCESS_OUTCOMES = {"correct", "recovered", "partially_correct"}
FAULT_WORDS = ("error", "failed", "failure", "exception", "traceback", "报错", "失败", "异常", "超时", "timeout", "denied", "refused", "not found")
_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_.:/-]{3,}|[0-9]{3,}|HTTP\s?\d{3}", re.I)
_GENERIC = {"error", "failed", "failure", "exception", "traceback", "false", "true", "none", "null", "tool", "outcome", "ambiguous"}
CAPTURE_PREFIX = "自动捕获失败-修复过程"


def load_policy_enabled(env: dict[str, str] | None = None) -> bool:
    value = str((os.environ if env is None else env).get("EVOLVING_PROFILE_PROCESS_LOAD_POLICY", "0")).strip().casefold()
    return value in {"1", "true", "on", "yes"}


def _text(record: dict[str, Any]) -> str:
    return str(record.get("text") or "")


def classify_experience(record: dict[str, Any]) -> str:
    kind = str(record.get("kind") or "")
    text = _text(record)
    if kind in {"trace", "event"} and (text.startswith("tool=") or text.startswith("Native tool invocation")):
        return "noise"
    if kind == "capability_observation":
        return "unclassified"
    has_failure = (bool(record.get("failure_signature")) or bool(record.get("repair_actions")) or text.startswith(CAPTURE_PREFIX)
                   or "失败事件" in text[:20] or "修复模式" in text[:20] or "recovery" in (record.get("process_dimensions") or []))
    if has_failure or str(record.get("phase") or "") in {"recover", "diagnose"}:
        return "troubleshooting"
    outcome = str(record.get("recorded_outcome") or record.get("outcome") or "").casefold()
    if kind in {"episode", "pattern", "skill", "process_draft"} and (outcome in SUCCESS_OUTCOMES or record.get("task_verified") or record.get("maturity") in {"verified", "replicated", "generalized"}):
        return "success"
    return "unclassified"


def fault_features(error_text: str) -> set[str]:
    """从故障现象里取可比对的特征：专有片段，去掉过于通用的词。"""
    tokens = {t.casefold().rstrip(".:/-") for t in _TOKEN.findall(error_text or "")}
    return {t for t in tokens if len(t) >= 3 and t not in _GENERIC}


def match_fault(record: dict[str, Any], error_text: str) -> dict[str, Any]:
    """返回 {"match": "exact"|"weak"|"none", "hits": [...]}。"""
    features = fault_features(error_text)
    if not features:
        return {"match": "none", "hits": []}
    signatures = {str(s).casefold() for s in record.get("failure_signature") or []}
    exact = sorted(features & signatures)
    if exact:
        return {"match": "exact", "hits": exact}
    body = _text(record).casefold()
    hits = sorted(f for f in features if f in body)
    if len(hits) >= 2 or any(len(h) >= 8 for h in hits):
        return {"match": "weak", "hits": hits}
    return {"match": "none", "hits": hits}


def _fire(mechanism_id, changed=None, **kw):
    """触发计数（见 mechanism_fires）；拿不到模块就什么都不做。"""
    try:
        from lib.mechanism_fires import fire
        fire(mechanism_id, changed, **kw)
    except Exception:  # noqa: BLE001
        pass


def select_for_load(records: Iterable[dict[str, Any]], *, moment: str, error_text: str = "", enabled: bool | None = None) -> list[dict[str, Any]]:
    """按时机挑选。每条返回 {**record, "load_class": ..., "fault_match": ...}，不改原记录。"""
    rows = list(records)
    if enabled is None:
        enabled = load_policy_enabled()
    if not enabled:
        return rows
    if moment not in {"task_start", "fault"}:
        raise ValueError("load_moment_invalid")
    out = []
    for record in rows:
        cls = classify_experience(record)
        if moment == "task_start":
            if cls == "success":
                out.append({**record, "load_class": cls})
        else:
            if cls == "troubleshooting":
                found = match_fault(record, error_text)
                if found["match"] != "none":
                    out.append({**record, "load_class": cls, "fault_match": found})
    if rows:
        _fire("process_load_policy", len(out) < len(rows))
    return out
