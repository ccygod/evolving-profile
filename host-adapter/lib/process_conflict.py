"""H9 冲突裁决顺序（纯函数，供读路径调用）。

优先级从高到低：
  1 current_instruction  当前指令（本轮用户明确说的）
  2 safety_forget        安全与遗忘（安全约束、用户要求忘掉/不得使用的内容）
  3 environment_truth    环境真相（本机当下实测：端口、版本、配置、探针结果）
  4 skill_preference     技能与偏好（过程经验、技能、用户偏好）
  5 background           背景（历史转述、摘要、未核实的候选）

规则：
- 同一话题（``key``）下的多条主张，按类别高低取胜；同类别按 ``at`` 较新者胜；同类别同时间保留并列，标 unresolved。
- 遗忘（``action == "forget"``）把其 ``targets`` 里列出的主张压制掉（标 suppressed），除非目标本身是更高类别的当前指令。
- 标注不拒绝：落败的主张不删除，带着 ``overridden_by`` 和理由一起返回，取舍交给调用方（原则 2）。

开关 ``EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER`` 默认关；本模块的函数与开关无关，开关只给读路径决定要不要调用。
登记（原则 10）：补的是"模型在多源冲突时按出现顺序或文字多少取舍"这一短板。
"""

from __future__ import annotations

import os
from typing import Any, Iterable

ORDER = ("current_instruction", "safety_forget", "environment_truth", "skill_preference", "background")
RANK = {name: index for index, name in enumerate(ORDER)}

_SOURCE_TYPE_TO_CLASS = {
    "user_prompt": "current_instruction", "current_instruction": "current_instruction", "user_instruction": "current_instruction",
    "safety_policy": "safety_forget", "safety": "safety_forget", "forget_request": "safety_forget", "forget": "safety_forget",
    "runtime_probe": "environment_truth", "tool_result": "environment_truth", "system_probe": "environment_truth", "environment": "environment_truth",
    "skill": "skill_preference", "preference": "skill_preference", "process_memory": "skill_preference", "guidance": "skill_preference",
    "background": "background", "summary": "background", "historical": "background", "candidate": "background",
}


def conflict_order_enabled(env: dict[str, str] | None = None) -> bool:
    value = str((os.environ if env is None else env).get("EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER", "0")).strip().casefold()
    return value in {"1", "true", "on", "yes"}


def classify_source(claim: dict[str, Any]) -> str:
    """显式 ``source_class`` 优先；否则按 ``source_type`` 映射；认不出一律落到最低的 background（保守）。"""
    explicit = claim.get("source_class")
    if explicit in RANK:
        return explicit
    if claim.get("action") == "forget":
        return "safety_forget"
    return _SOURCE_TYPE_TO_CLASS.get(str(claim.get("source_type") or "").casefold(), "background")


def _fire(mechanism_id, changed=None, **kw):
    """触发计数（见 mechanism_fires）；拿不到模块就什么都不做。"""
    try:
        from lib.mechanism_fires import fire
        fire(mechanism_id, changed, **kw)
    except Exception:  # noqa: BLE001
        pass


def resolve_conflicts(claims: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """claims: [{"id", "key", "value", "source_type"|"source_class", "at"?, "action"?, "targets"?}]

    返回 {"resolutions": {key: {...}}, "suppressed": [...], "order": ORDER}。"""
    items = []
    for index, claim in enumerate(claims):
        if not isinstance(claim, dict):
            raise ValueError("conflict_claim_invalid")
        items.append({**claim, "id": claim.get("id", f"claim-{index}"), "_class": classify_source(claim), "_i": index})
    by_id = {item["id"]: item for item in items}

    suppressed: dict[str, dict[str, Any]] = {}
    for item in items:
        if item.get("action") != "forget":
            continue
        for target in item.get("targets") or []:
            victim = by_id.get(target)
            if victim is None or victim is item:
                continue
            if RANK[victim["_class"]] < RANK[item["_class"]]:
                continue  # 更高类别的当前指令不被遗忘请求压制
            suppressed.setdefault(target, {"id": target, "by": item["id"], "reason": "forget_request"})

    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        if item["id"] in suppressed or item.get("action") == "forget":
            continue
        groups.setdefault(str(item.get("key")), []).append(item)

    resolutions: dict[str, Any] = {}
    for key, group in groups.items():
        best_rank = min(RANK[g["_class"]] for g in group)
        top = [g for g in group if RANK[g["_class"]] == best_rank]
        rule = "class_rank" if len(group) > len(top) else "single_source"
        if len(top) > 1:
            stamped = [g for g in top if g.get("at")]
            if len(stamped) == len(top):
                latest = max(str(g["at"]) for g in top)
                newest = [g for g in top if str(g["at"]) == latest]
                if len(newest) == 1:
                    top, rule = newest, "recency_within_class"
        values = {repr(g.get("value")) for g in top}
        if len(top) > 1 and len(values) > 1:
            resolutions[key] = {"winner": None, "unresolved": [_public(g) for g in top], "rule": "unresolved_tie",
                                "overridden": [_public(g, by=None) for g in group if g not in top]}
            continue
        winner = top[0]
        resolutions[key] = {"winner": _public(winner), "rule": rule,
                            "overridden": [_public(g, by=winner["id"]) for g in group if g is not winner]}
    if items:
        _fire("process_conflict_order", bool(suppressed) or any(r.get("rule") != "single_source" for r in resolutions.values()))
    return {"resolutions": resolutions, "suppressed": list(suppressed.values()), "order": list(ORDER)}


def _public(claim: dict[str, Any], by: str | None = None) -> dict[str, Any]:
    out = {k: v for k, v in claim.items() if not k.startswith("_")}
    out["source_class"] = claim["_class"]
    if by is not None:
        out["overridden_by"] = by
    return out
