"""H1 三层结构与下钻指针。

层次（自下而上）：
  raw      原始记录（trace / event / process_observation / capability_observation）：不可变，只追加。
  curated  整理层（episode / pattern / process_draft）：只增不回滚，旧条目靠 status / supersedes 退役。
  skill    技能层（skill）：按版本组织，可回滚；回滚只改状态，不删除任何版本。

指针：每一层都带 ``source_trace_ids``（直达原始记录）和 ``derived_from``（上一层）。
``provenance_chain`` 从任一条目走到原始记录；历史导入的原始记录指向外部会话（``codex_thread_history:<会话号>``），
算"可追到外部原文"，不算断链。

本模块的读函数是纯函数；唯一会写存储的是 ``rollback_skill_lineage``，它只改状态、追加历史，且默认要求显式调用。
开关 ``EVOLVING_PROFILE_PROCESS_LAYER_FIELDS`` 默认关：开启后 ``layer_fields_for_new_skill`` 才给新技能补
``layer`` / ``skill_lineage`` / ``skill_version`` 字段（不迁移存量）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Iterable

RAW_KINDS = {"trace", "event", "process_observation", "capability_observation"}
CURATED_KINDS = {"episode", "pattern", "process_draft"}
SKILL_KINDS = {"skill"}
EXTERNAL_LOCATOR = re.compile(r"^(?:codex_thread_history|historical):")
# 原始记录里"内容"类字段；updated_at、selection_exposure、drift/revalidation 等运行时状态不算内容。
RAW_IMMUTABLE_FIELDS = ("process_memory_id", "kind", "text", "source_trace_ids", "primary_context", "created_at", "failure_signature",
                        "toolchain", "environment_fingerprint", "model_profile", "raw_source_locator")


def layer_fields_enabled(env: dict[str, str] | None = None) -> bool:
    value = str((os.environ if env is None else env).get("EVOLVING_PROFILE_PROCESS_LAYER_FIELDS", "0")).strip().casefold()
    return value in {"1", "true", "on", "yes"}


def layer_of(record_or_kind: dict[str, Any] | str) -> str:
    kind = record_or_kind if isinstance(record_or_kind, str) else str(record_or_kind.get("kind") or "")
    if kind in RAW_KINDS:
        return "raw"
    if kind in SKILL_KINDS:
        return "skill"
    return "curated"


def _list(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return [value] if value else []
    return [str(v) for v in value or [] if str(v)]


def provenance_chain(records: dict[str, dict[str, Any]], record_id: str, *, max_depth: int = 8) -> dict[str, Any]:
    """从一条记录走到原始记录。records: {process_memory_id: record}。

    返回 {"traceable": bool, "raw_ids": [...], "external_locators": [...], "missing": [...], "paths": n, "layers": [...]}。
    traceable = 至少有一条路径到达原始记录或外部原文，且没有断在不存在的内部 id 上（断链记入 missing 但不否定其它路径）。"""
    raw_ids: list[str] = []
    external: list[str] = []
    missing: list[str] = []
    layers: list[str] = []
    seen: set[str] = set()

    def visit(current: str, depth: int) -> None:
        if current in seen or depth > max_depth:
            return
        seen.add(current)
        record = records.get(current)
        if record is None:
            if EXTERNAL_LOCATOR.match(current):
                if current not in external:
                    external.append(current)
            elif current not in missing:
                missing.append(current)
            return
        layer = layer_of(record)
        if layer not in layers:
            layers.append(layer)
        if layer == "raw":
            if current not in raw_ids:
                raw_ids.append(current)
            for locator in _list(record.get("source_trace_ids")):
                if EXTERNAL_LOCATOR.match(locator) and locator not in external:
                    external.append(locator)
            return
        parents = _list(record.get("derived_from")) + _list(record.get("source_trace_ids"))
        for parent in parents:
            if parent != current:
                visit(parent, depth + 1)

    visit(str(record_id), 0)
    return {"record_id": record_id, "traceable": bool(raw_ids or external), "raw_ids": raw_ids, "external_locators": external,
            "missing": missing, "layers": layers}


def raw_fingerprint(record: dict[str, Any]) -> str:
    payload = {key: record.get(key) for key in RAW_IMMUTABLE_FIELDS}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def raw_immutability_violations(before: Iterable[dict[str, Any]], after: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    """比较两次快照：原始记录不许消失、不许改内容。新增是允许的。"""
    later = {r.get("process_memory_id"): r for r in after}
    problems = []
    for record in before:
        if layer_of(record) != "raw":
            continue
        rid = record.get("process_memory_id")
        if rid not in later:
            problems.append({"id": str(rid), "problem": "removed"})
        elif raw_fingerprint(later[rid]) != raw_fingerprint(record):
            problems.append({"id": str(rid), "problem": "content_changed"})
    return problems


def skill_lineage_key(skill: dict[str, Any]) -> str:
    """同一职责的技能共用一个谱系：显式字段优先，否则取"任务族 + 来源模式"的稳定哈希。"""
    if skill.get("skill_lineage"):
        return str(skill["skill_lineage"])
    basis = {"archetype": sorted(skill.get("task_archetype") or []), "derived_from": sorted(_list(skill.get("derived_from")))}
    return "lineage:" + hashlib.sha256(json.dumps(basis, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def skill_versions(records: Iterable[dict[str, Any]], lineage: str) -> list[dict[str, Any]]:
    rows = [r for r in records if layer_of(r) == "skill" and skill_lineage_key(r) == lineage]
    rows.sort(key=lambda r: (int(r.get("skill_version") or 0), str(r.get("created_at") or "")))
    return rows


def layer_fields_for_new_record(existing: Iterable[dict[str, Any]], record: dict[str, Any], *, enabled: bool | None = None) -> dict[str, Any]:
    """技能与模式（pattern）共用的版本字段：同谱系同类型的已有条目取最大版本号加一，supersedes 指向上一版。
    上一版本原样保留（不改它），回滚靠 rollback_skill_lineage 改状态。开关关闭返回空字典。"""
    if enabled is None:
        enabled = layer_fields_enabled()
    if not enabled:
        return {}
    kind = str(record.get("kind") or "skill")
    lineage = skill_lineage_key(record)
    versions = [r for r in existing if str(r.get("kind") or "") == kind and skill_lineage_key(r) == lineage]
    versions.sort(key=lambda r: (int(r.get("skill_version") or 0), str(r.get("created_at") or "")))
    previous = versions[-1] if versions else None
    version = (int(previous.get("skill_version") or len(versions)) + 1) if previous else 1
    fields: dict[str, Any] = {"layer": layer_of(kind), "skill_lineage": lineage, "skill_version": version}
    if previous:
        fields["supersedes"] = [previous["process_memory_id"]]
    return fields


def layer_fields_for_new_skill(existing: Iterable[dict[str, Any]], skill: dict[str, Any], *, enabled: bool | None = None) -> dict[str, Any]:
    """给新技能补谱系与版本号；开关关闭时返回空字典（不改变现有写入）。"""
    if enabled is None:
        enabled = layer_fields_enabled()
    if not enabled:
        return {}
    lineage = skill_lineage_key(skill)
    versions = skill_versions(existing, lineage)
    previous = versions[-1] if versions else None
    version = int(previous.get("skill_version") or len(versions)) + 1 if previous else 1
    fields: dict[str, Any] = {"layer": "skill", "skill_lineage": lineage, "skill_version": version}
    if previous:
        fields["supersedes"] = [previous["process_memory_id"]]
    return fields


def rollback_skill_lineage(store: Any, lineage: str, target_version: int, *, reason: str = "", kind: str = "skill") -> dict[str, Any]:
    """把技能谱系回滚到某个版本：高于它的版本标 rolled_back，目标版本恢复 active。只改状态、追加 rollout_history，
    不删除任何版本；重复调用结果不变（幂等）。store 需要 ProcessMemoryStore 的 locked/_read/_write。"""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    with store.locked():
        data = store._read_strict()  # 写路径：基线不可读时抛错，不能退回空库再整库覆盖
        members = [r for r in data["records"] if str(r.get("kind") or "") == kind and skill_lineage_key(r) == lineage]
        if not members:
            raise ValueError("skill_lineage_not_found")
        target = next((r for r in members if int(r.get("skill_version") or 0) == int(target_version)), None)
        if target is None:
            raise ValueError("skill_version_not_found")
        changed = {"rolled_back": [], "restored": []}
        for record in members:
            version = int(record.get("skill_version") or 0)
            if version > int(target_version) and record.get("rollout_state") != "rolled_back":
                record["rollout_state"] = "rolled_back"
                record.setdefault("rollout_history", []).append({"action": "rollback", "at": now, "reason": reason or f"rollback_to_v{target_version}", "experiment_id": None, "evaluation": None})
                record["updated_at"] = now
                changed["rolled_back"].append(record["process_memory_id"])
        if target.get("rollout_state") == "rolled_back" or target.get("status") in {"deprecated"}:
            target["rollout_state"] = "active"
            if target.get("status") == "deprecated":
                target["status"] = "active"
            target.setdefault("rollout_history", []).append({"action": "restore", "at": now, "reason": reason or f"rollback_to_v{target_version}", "experiment_id": None, "evaluation": None})
            target["updated_at"] = now
            changed["restored"].append(target["process_memory_id"])
        if changed["rolled_back"] or changed["restored"]:
            store._write(data)
    return {"lineage": lineage, "target_version": int(target_version), **changed, "deleted": []}
