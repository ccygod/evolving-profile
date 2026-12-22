"""钩子各阶段的机制触发观测：从已经算好的结果里读出“哪个机制跑了、有没有改变输出”，只计数。

recall.py 里每处只留一行 ``_observe("阶段", 结果)``，判断都在这里，方便与运行副本三方合并。
约定（所有接入点一致）：
  跑了一次          这一轮有东西可处理、机制真的看过（没东西可处理不算，免得把空转算成无用）
  changed=True      输出与“没有这个机制”时不同
  changed=False     看过但什么也没改
  changed=None      说不清
任何异常由调用方吞掉；这里不读写文件，不记正文。
"""
from __future__ import annotations

from . import mechanism_fires as F


def turn_start(hook_input: dict | None) -> None:
    """一轮钩子的开头：设好宿主与模型上下文，并让已退役的机制在本轮（仅限对应档）关掉。"""
    from .host_identity import resolve_host_id, resolve_model_id
    hook_input = hook_input if isinstance(hook_input, dict) else {}
    probe = hook_input.get("memory_prompt_origin") == "test_probe"

    def model():
        return resolve_model_id("recall", hook_input)

    F.set_context(host=resolve_host_id("recall", hook_input), model=model, synthetic=True if probe else None)
    from . import mechanism_retire
    mechanism_retire.apply(model)
    from .recall_delivery import tier_delivery_enabled
    if tier_delivery_enabled():
        F.fire("model_tier_delivery", True)


def fire(mechanism_id: str, changed: bool | None = None) -> None:
    F.fire(mechanism_id, changed)


def entry(receipt: dict | None) -> None:
    """偏好入口（guidance_entry）的回执：选、去重、限长、相关度展开各改了什么。"""
    receipt = receipt or {}
    rendered = receipt.get("rendered_guidance") or {}
    result = receipt.get("result") or {}
    task = (receipt.get("request") or {}).get("task") or {}
    if result and result.get("coverage") != "unavailable":
        candidates = [r for r in result.get("included") or [] if isinstance(r, dict)]
        shown = rendered.get("deferred") or []
        F.fire("guidance_candidate_selection", bool(result.get("deferred")))
        F.fire("entry_context_cap", any((r or {}).get("reason") == "entry_body_budget" for r in shown))
        F.fire("session_redelivery_dedupe", bool(rendered.get("already_delivered_this_session")))
        if candidates and "withheld_low_relevance" in rendered:
            F.fire("entry_preference_relevance", bool(rendered.get("withheld_low_relevance")))
        rows = candidates + [r for r in result.get("stable_profile") or [] if isinstance(r, dict)]
        if rows:
            F.fire("pref_governance_view_fields", any(isinstance(r.get("governance"), dict) for r in rows))
        tiers = result.get("prohibition_tiers")
        if isinstance(tiers, dict):
            F.fire("pref_prohibition_tiers", bool(result.get("hard_predicates")))
    message = "".join(str(task.get("current_user_message") or "").split())
    if message:
        from guidance_entry import SHORT_FOLLOWUP_MAX_CHARS
        if len(message) <= SHORT_FOLLOWUP_MAX_CHARS:
            F.fire("short_followup_inherit", bool(task.get("continuation")))


def route(route: str, *, probe_route: str, aligned: bool, coverage: dict | None, weak: bool,
          enforcement: str, slim: bool) -> None:
    F.fire("forced_memory_route", route in {"multi_route", "recall", "research", "get_preference", "agent_process",
                                            "live_audit", "exhaustive"} and enforcement == "required")
    if probe_route in ("recall", "research") and not coverage:
        F.fire("hook_route_align", bool(aligned))
    if coverage or weak:
        F.fire("coverage_intent_exhaustive_override", bool(coverage) and probe_route != "exhaustive")
    F.fire("injection_slim", bool(slim))


def arranged(body: str, stats: dict | None, fit: dict | None) -> None:
    from .injection_layout import INSTRUCTION, TURN_LINES
    if f"<{INSTRUCTION}" in body:
        F.fire("fixed_usage_instruction", INSTRUCTION not in ((stats or {}).get("deduped") or []))
    F.fire("prefix_turn_split", any(f"<{tag}>" in body for _, tag in TURN_LINES.values()))
    host_fit(fit)


def host_fit(fit: dict | None) -> None:
    if isinstance(fit, dict) and fit.get("limit"):
        F.fire("host_fit_degrade", bool(fit.get("steps")))


def packet(packet: dict | None, *, relevance: dict | None = None, contract: dict | None = None,
           hedged: bool = False) -> None:
    """记忆包：相关度降级、同文/近似折叠、单条限额、排版。relevance 是 annotate_hook_relevance 的摘要。"""
    relevance, packet, contract = relevance or {}, packet or {}, contract or {}
    # 降级的那次已由 recall.py 立即写行，这里只补“看过但没降级”的次数，否则改变率永远是 100%
    if relevance.get("candidates") and relevance.get("mode") != "off" and not relevance.get("demoted"):
        F.fire("hook_relevance_annotate", False)
    if "same_text_folded" in relevance and relevance.get("folded_from"):
        F.fire("fold_same_text", bool(relevance.get("same_text_folded")))
    stats = packet.get("pack_stats") or {}
    if stats.get("near_dup_fold") and (stats.get("rendered_bundle_count") or stats.get("folded_count")):
        F.fire("pack_near_dup_fold", bool(stats.get("folded_count")))
    if stats.get("item_quota") and stats.get("rendered_bundle_count"):
        F.fire("pack_item_quota", bool(stats.get("truncated_count")))
    if hedged:
        F.fire("memory_packet_hedged_format", True)
    if contract.get("mode") == "enforce":
        F.fire("admission_contract", contract.get("state") == "enforced")


def flush() -> None:
    F.flush()
