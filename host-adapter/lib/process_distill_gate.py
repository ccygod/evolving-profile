"""H2 提炼门槛：一条经验要进技能层，需要三样东西同时具备。

1. 意外度：不是模型本来就会的常识（需要模型判断，这里只留接口，见 ``SurpriseJudge``）。
2. 至少两次独立实例：不同会话（不同任务现场）里各出现一次，同一会话里重复不算。
3. 有"失败到成功"的对照：同一现场里先有失败信号、之后有经独立验证的成功。

设计取向（按 EP 7.0.0 原则 2、6）：门槛只给结论和理由，不拒绝、不删除、不弹确认。
没过门槛的经验照样留在整理层，只是 ``layer`` 标成 ``curated``，不进技能层；
意外度没人判过时标 ``hold_for_surprise``（保守留在整理层，等判完再放行）。
本模块是纯函数，不读写存储；信号库只读函数单独列在文件末尾。

登记（原则 10 要求）：本机制补的是"模型把一次偶然技巧当规律写进规则"这一短板；
关闭开关（``EVOLVING_PROFILE_PROCESS_DISTILL_GATE`` 为 0/off）后 ``gate_enabled()`` 为假，
调用方应回到现有行为。默认关闭。
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Protocol

FAILURE_OUTCOMES = {"failure", "failed", "incorrect", "error", "blocked", "regressed"}
SUCCESS_OUTCOMES = {"correct", "recovered", "partially_correct", "success", "passed"}
EXTERNAL_ID = re.compile(r"^(?:codex_thread_history|historical):([0-9a-f-]{8,})", re.I)


def gate_enabled(env: dict[str, str] | None = None) -> bool:
    value = str((os.environ if env is None else env).get("EVOLVING_PROFILE_PROCESS_DISTILL_GATE", "0")).strip().casefold()
    return value in {"1", "true", "on", "yes", "enforce", "annotate"}


class SurpriseJudge(Protocol):
    """意外度判定接口：由调度者接模型实现；测试里用假对象。

    返回 ``{"surprising": bool, "confidence": 0..1, "reason": str}``；
    返回 None 或抛错都按"没判过"处理，不会让门槛失败。"""

    def __call__(self, candidate: dict[str, Any], instances: list[dict[str, Any]]) -> dict[str, Any] | None: ...


def session_of(record: dict[str, Any]) -> str | None:
    """记录所属的任务现场：优先会话号，其次历史导入 id 里带的会话号，再次采集指纹。"""
    context = record.get("primary_context") or {}
    if isinstance(context, dict):
        for key in ("session_id", "task_id", "capture_fingerprint"):
            if context.get(key):
                return str(context[key])
    for source in record.get("source_trace_ids") or []:
        match = EXTERNAL_ID.match(str(source))
        if match:
            return match.group(1)
    return None


def independent_instance_count(instances: Iterable[dict[str, Any]]) -> tuple[int, list[str]]:
    """独立实例数 = 不同现场数。没有现场标识的记录各自算 1 个，但只在"有标识的现场数不足"时才兜底，
    以免把无标识噪声当成独立证据（宁可少算）。"""
    sessions: list[str] = []
    for item in instances:
        sid = session_of(item)
        if sid and sid not in sessions:
            sessions.append(sid)
    return len(sessions), sessions


def _is_failure(item: dict[str, Any]) -> bool:
    """失败：结局为失败类（含 blocked/regressed）、信号表 *_failed、工具回执 tool_success 为假，或带失败签名的原始回执。"""
    outcome = str(item.get("recorded_outcome") or item.get("outcome") or "").casefold()
    if outcome in FAILURE_OUTCOMES or str(item.get("type") or "").endswith("_failed") or item.get("tool_success") is False:
        return True
    return bool(item.get("failure_signature")) and str(item.get("kind") or "") in {"trace", "event", "process_observation"}


def _is_verified_success(item: dict[str, Any]) -> bool:
    if str(item.get("type") or "").endswith("_recovered"):
        return True
    outcome = str(item.get("outcome") or "").casefold()
    return outcome in SUCCESS_OUTCOMES and bool(item.get("task_verified"))


def has_failure_to_success(events: Iterable[dict[str, Any]]) -> bool:
    """同一现场里，先有失败、之后有经独立验证的成功。events 需带 ``at``（可排序）；缺时间则按给定顺序。

    有两种来源都认：过程记忆记录（outcome + task_verified），或结果信号（``*_failed`` 后接 ``*_recovered``，同一前缀）。"""
    by_session: dict[str, list[dict[str, Any]]] = {}
    for index, event in enumerate(events):
        by_session.setdefault(session_of(event) or event.get("session_id") or f"_anon{index}", []).append({**event, "_i": index})
    for rows in by_session.values():
        rows.sort(key=lambda r: (str(r.get("at") or r.get("created_at") or ""), r["_i"]))
        failed_prefixes: set[str] = set()
        failed_any = False
        for row in rows:
            if _is_failure(row):
                failed_any = True
                kind = str(row.get("type") or "")
                if kind.endswith("_failed"):
                    failed_prefixes.add(kind[: -len("_failed")])
            elif _is_verified_success(row) and failed_any:
                kind = str(row.get("type") or "")
                if not kind.endswith("_recovered") or kind[: -len("_recovered")] in failed_prefixes:
                    return True
    return False


@dataclass
class GateVerdict:
    layer: str                       # "skill" 可进技能层；"curated" 留在整理层
    decision: str                    # admit | hold_for_surprise | not_independent | no_contrast
    instance_count: int
    sessions: list[str]
    failure_to_success: bool
    surprise: dict[str, Any] | None
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"layer": self.layer, "decision": self.decision, "instance_count": self.instance_count, "sessions": self.sessions,
                "failure_to_success": self.failure_to_success, "surprise": self.surprise, "reasons": self.reasons}


def evaluate_distillation(candidate: dict[str, Any], instances: list[dict[str, Any]], *, events: list[dict[str, Any]] | None = None,
                          judge: SurpriseJudge | None = None, min_instances: int = 2, require_contrast: bool = True,
                          require_surprise: bool = True) -> GateVerdict:
    """裁决一条候选经验能不能进技能层。

    instances: 支持这条经验的记录（来自不同现场的实例）；events: 用于找失败→成功对照的事件，缺省用 instances。
    判定顺序固定：先独立实例，再对照，最后意外度——越便宜越靠前，模型调用最后才发生。"""
    count, sessions = independent_instance_count(instances)
    contrast = has_failure_to_success(events if events is not None else instances)
    reasons: list[str] = []
    if count < min_instances:
        reasons.append(f"独立实例 {count} < {min_instances}：单次现场里的偶然做法")
        return GateVerdict("curated", "not_independent", count, sessions, contrast, None, reasons)
    if require_contrast and not contrast:
        reasons.append("没有同现场的失败到成功对照（失败信号之后没有独立验证的成功）")
        return GateVerdict("curated", "no_contrast", count, sessions, contrast, None, reasons)
    surprise = None
    if require_surprise:
        if judge is None:
            reasons.append("意外度尚未判定，保守留在整理层")
            return GateVerdict("curated", "hold_for_surprise", count, sessions, contrast, None, reasons)
        try:
            surprise = judge(candidate, instances)
        except Exception as error:  # noqa: BLE001 — 判定失败不能让门槛失败，也不能放行
            surprise = None
            reasons.append("意外度判定出错：" + type(error).__name__)
        if not isinstance(surprise, dict) or "surprising" not in surprise:
            reasons.append("意外度判定无有效结果，保守留在整理层")
            return GateVerdict("curated", "hold_for_surprise", count, sessions, contrast, None, reasons)
        if not surprise.get("surprising"):
            reasons.append("模型判为常识，不进技能层：" + str(surprise.get("reason") or "")[:120])
            return GateVerdict("curated", "hold_for_surprise", count, sessions, contrast, surprise, reasons)
    reasons.append("三项都满足")
    return GateVerdict("skill", "admit", count, sessions, contrast, surprise, reasons)


# ---- 只读：结果信号库 --------------------------------------------------------

def load_recovery_signals(path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """读结果信号表里的 *_failed / *_recovered，按会话和轮次排序。只读打开，库不存在返回空。"""
    target = os.fspath(path)
    if not os.path.exists(target):
        return []
    connection = sqlite3.connect(f"file:{target}?mode=ro&immutable=1", uri=True)
    try:
        rows = connection.execute(
            "select session_id, type, turn_index, at from signals where type like '%\\_failed' escape '\\' or type like '%\\_recovered' escape '\\' "
            "order by session_id, turn_index").fetchall()
    finally:
        connection.close()
    return [{"session_id": r[0], "type": r[1], "turn_index": r[2], "at": r[3]} for r in rows]


# ---- 接进写路径（promote_skill）----------------------------------------------

def surprise_required(env: dict[str, str] | None = None) -> bool:
    """EVOLVING_PROFILE_PROCESS_DISTILL_SURPRISE：required（默认，没有判定者就留在整理层）| off（只看实例数与对照）。
    登记：意外度补的是"模型把常识当经验"这一短板；判定需要模型调用，接入前可设 off 先用确定性两项。"""
    return str((os.environ if env is None else env).get("EVOLVING_PROFILE_PROCESS_DISTILL_SURPRISE", "required")).strip().casefold() not in {"off", "0", "false", "no", "skip"}


def _fire(mechanism_id, changed=None, **kw):
    """触发计数（见 mechanism_fires）；拿不到模块就什么都不做。"""
    try:
        from lib.mechanism_fires import fire
        fire(mechanism_id, changed, **kw)
    except Exception:  # noqa: BLE001
        pass


def gate_for_skill_promotion(all_records: list[dict[str, Any]], pattern_records: list[dict[str, Any]], *, judge: SurpriseJudge | None = None,
                             tiers: Iterable[str] | None = None) -> GateVerdict:
    """裁决"把这些 pattern 提升为技能"能不能进技能层。

    实例 = 候选来源链上各原始记录所属的不同会话（含历史导入指向的外部会话）；
    对照 = 链上原始记录的先后关系 + 这些会话里用 process_pairs 构造出的配对证据（只采信 tiers，默认 strict）。"""
    from . import process_layers as layers
    from . import process_pairs as pairs

    index = {str(r.get("process_memory_id")): r for r in all_records if isinstance(r, dict)}
    sessions: list[str] = []
    members: list[dict[str, Any]] = []
    for record in pattern_records:
        chain = layers.provenance_chain(index, str(record.get("process_memory_id")))
        members.extend(index[i] for i in chain["raw_ids"] if i in index)
        found = [session_of(index[i]) for i in chain["raw_ids"] if i in index] + [m.group(1) for x in chain["external_locators"] if (m := EXTERNAL_ID.match(x))]
        for sid in found:
            if sid and sid not in sessions:
                sessions.append(sid)
    wanted = tuple(tiers) if tiers is not None else pairs.accepted_tiers()
    scope = set(sessions)
    related = [r for r in all_records if isinstance(r, dict) and pairs.session_of(r) in scope]
    events = members + events_from_pair_list(pairs.build_pairs(related, tiers=wanted), wanted)
    instances = [{"primary_context": {"session_id": sid}} for sid in sessions]
    verdict = evaluate_distillation({"process_memory_ids": [r.get("process_memory_id") for r in pattern_records]}, instances, events=events,
                                 judge=judge, require_surprise=surprise_required())
    _fire("process_distill_gate", verdict.layer != "skill")  # 没放进技能层就是这道门槛改变了结果
    return verdict


def events_from_pair_list(found: list[dict[str, Any]], tiers: Iterable[str]) -> list[dict[str, Any]]:
    from . import process_pairs as pairs
    return pairs.events_from_pairs(found, tiers=tiers)
