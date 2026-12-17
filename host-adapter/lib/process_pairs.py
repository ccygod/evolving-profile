"""H2 配对证据的构造：从轨迹层找"同一会话里先失败、后修好"的记录对。

为什么要有它：提炼门槛（process_distill_gate）要求"失败到成功的对照"。存量 648 条整理层/技能层经验没有任何一条
满足，因为过程记忆里没有把"失败回执"和"之后的通过回执"绑成对的证据。本模块用确定性规则把它们配起来，不调模型、不改记录。

规则（每个失败记录至多配一个成功，每个成功至多被配一次；同一会话内按 created_at、记录顺序排序）：
- 失败：kind 属于原始层（trace / event / process_observation），且满足其一：failure_signature 非空；结局是 blocked/regressed；
  tool_success 为 False。
- 层级 strict（严格）：失败之后，同一会话里出现一条任务级独立验证过的成功——task_verified 为真
  （即 verification_evidence 里有独立验证者且状态通过，沿用 process_memory._has_verifier 的定义），且任务族有交集。
- 层级 tool（工具回执级）：失败之后，同一会话里同一个工具（toolchain 完全相同且非空）出现 tool_success 为 True 的回执。
  这只证明"同一个工具后来调用成功了"，不证明任务完成（process_context 的既有口径：回执只对该命令负责），所以单独标层级，
  由调用方决定是否采信（默认只采信 strict）。
  工具名是通用执行类（exec_command 等）且两条记录没有相同的 command_fingerprint 时，层级降为 tool_weak（默认不采信）。
- 失败与成功相隔超过时限（strict 6 小时，tool 与 tool_weak 1 小时）不配对：隔了几天的同名工具成功不是"修好"。
- 没有会话标识的记录不参与配对（不知道是不是同一现场，宁缺毋滥）。

输出的每一对带 pair_id（失败 id + 成功 id 的稳定哈希）、会话、层级、命中的规则说明和时间间隔，不含记录正文。
"""
from __future__ import annotations

import hashlib
import os
from collections import defaultdict
from datetime import datetime
from typing import Any, Iterable

RAW_KINDS = {"trace", "event", "process_observation"}
TIERS = ("strict", "tool", "tool_weak")
# 通用执行类工具：记录里只有工具名，看不出是不是同一件事（"先失败后成功"可能是两条毫不相干的命令）。
# 除非两条记录都带 command_fingerprint 且相同，否则只算 tool_weak。
GENERIC_TOOLS = {"exec_command", "exec", "bash", "shell"}
MAX_GAP_S = {"strict": 6 * 3600, "tool": 3600, "tool_weak": 3600}
FAILURE_OUTCOMES = {"blocked", "regressed", "failure", "failed", "incorrect", "error"}


def accepted_tiers(env: dict[str, str] | None = None) -> tuple[str, ...]:
    """EVOLVING_PROFILE_PROCESS_DISTILL_PAIR_TIERS：逗号分隔，默认只有 strict。"""
    raw = str((os.environ if env is None else env).get("EVOLVING_PROFILE_PROCESS_DISTILL_PAIR_TIERS", "strict"))
    tiers = tuple(t for t in (x.strip().casefold() for x in raw.split(",")) if t in TIERS)
    return tiers or ("strict",)


def session_of(record: dict[str, Any]) -> str | None:
    context = record.get("primary_context") or {}
    return str(context["session_id"]) if isinstance(context, dict) and context.get("session_id") else None


def is_failure(record: dict[str, Any]) -> bool:
    if str(record.get("kind") or "") not in RAW_KINDS:
        return False
    recorded = str(record.get("recorded_outcome") or record.get("outcome") or "").casefold()
    return bool(record.get("failure_signature")) or recorded in FAILURE_OUTCOMES or record.get("tool_success") is False


def _tools(record: dict[str, Any]) -> tuple[str, ...]:
    return tuple(str(x) for x in record.get("toolchain") or [] if x)


def _family(record: dict[str, Any]) -> set[str]:
    return {str(x) for x in record.get("task_archetype") or [] if x}


def _at(record: dict[str, Any]) -> datetime | None:
    try:
        return datetime.fromisoformat(str(record.get("created_at")))
    except (TypeError, ValueError):
        return None


def _is_task_verified(record: dict[str, Any]) -> bool:
    return bool(record.get("task_verified"))


def _within(failure: dict[str, Any], success: dict[str, Any], tier: str) -> bool:
    start, end = _at(failure), _at(success)
    if start is None or end is None:
        return True
    return 0 <= (end - start).total_seconds() <= MAX_GAP_S[tier]


def build_pairs(records: Iterable[dict[str, Any]], *, tiers: Iterable[str] = TIERS) -> list[dict[str, Any]]:
    """从记录列表构造配对证据。records 应是 ProcessMemoryStore.all() 的规范化记录。"""
    tiers = tuple(t for t in tiers if t in TIERS)
    by_session: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    for index, record in enumerate(records):
        if isinstance(record, dict) and str(record.get("kind") or "") in RAW_KINDS and session_of(record):
            by_session[session_of(record)].append((index, record))
    pairs: list[dict[str, Any]] = []
    for session, rows in by_session.items():
        rows.sort(key=lambda item: (str(item[1].get("created_at") or ""), item[0]))
        pending: list[dict[str, Any]] = []  # 尚未配上成功的失败
        for _, record in rows:
            rid = str(record.get("process_memory_id"))
            if is_failure(record):
                pending.append(record)
                continue
            matched, tier, rule = None, "", ""
            if "strict" in tiers and _is_task_verified(record):
                matched = next((f for f in pending if _within(f, record, "strict") and (_family(f) & _family(record) or (not _family(f) and not _family(record)))), None)
                tier, rule = "strict", "同会话先失败、后出现 task_verified 的成功；任务族有交集"
            if matched is None and record.get("tool_success") is True and _tools(record):
                candidate = next((f for f in pending if _tools(f) == _tools(record)), None)
                if candidate is not None:
                    weak = _tools(record)[0] in GENERIC_TOOLS and not (record.get("command_fingerprint") and record.get("command_fingerprint") == candidate.get("command_fingerprint"))
                    tier = "tool_weak" if weak else "tool"
                    if tier in tiers and _within(candidate, record, tier):
                        matched = candidate
                        rule = ("同会话同一通用执行工具先失败、后 tool_success 为真；记录里没有命令指纹，看不出是不是同一件事" if weak
                                else "同会话同一工具（或同一命令指纹）先失败、后 tool_success 为真（只证明该工具后来成功，不证明任务完成）")
            if matched is None:
                continue
            pending.remove(matched)
            fid = str(matched.get("process_memory_id"))
            start, end = _at(matched), _at(record)
            pairs.append({
                "pair_id": "pair:" + hashlib.sha256(f"{fid}|{rid}".encode()).hexdigest()[:16],
                "session_id": session, "tier": tier, "failure_id": fid, "success_id": rid, "rule": rule,
                "failure_basis": [name for name, hit in (("failure_signature", bool(matched.get("failure_signature"))),
                                                         ("outcome_blocked", str(matched.get("outcome") or "").casefold() in FAILURE_OUTCOMES),
                                                         ("tool_success_false", matched.get("tool_success") is False)) if hit],
                "tools": list(_tools(record)), "gap_seconds": (end - start).total_seconds() if start and end else None,
            })
    pairs.sort(key=lambda p: (p["session_id"], p["pair_id"]))
    return pairs


def events_from_pairs(pairs: Iterable[dict[str, Any]], *, tiers: Iterable[str] = ("strict",)) -> list[dict[str, Any]]:
    """把采信层级内的配对转成提炼门槛 has_failure_to_success 读得懂的事件（先失败后成功，成功标 task_verified）。"""
    wanted = set(tiers)
    events: list[dict[str, Any]] = []
    for pair in pairs:
        if pair["tier"] not in wanted:
            continue
        base = {"primary_context": {"session_id": pair["session_id"]}, "pair_id": pair["pair_id"]}
        events.append({**base, "outcome": "failed", "created_at": "0", "id": pair["failure_id"]})
        events.append({**base, "outcome": "correct", "task_verified": True, "created_at": "1", "id": pair["success_id"],
                       "pair_tier": pair["tier"]})
    return events
