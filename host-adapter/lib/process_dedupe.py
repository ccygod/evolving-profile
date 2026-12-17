"""模板化 pattern/skill 去重（H4 的一部分）：同文字的条目合并成一个代表条目 + 实例计数。

存量里 551 条可检索 pattern 只有 22 种文字，是历史聚类把同一段模板复制了很多遍。
本模块：
- plan(records)：只读，按"正文完全相同"成组，选最早的一条做代表，统计**不同会话**的真实复现数
  （历史聚类复制不算；测试夹具会话如 `isolated` 单独标记、不计入）。
- apply_plan：把被合并的条目标上 `superseded_by`（被代表条目取代）并置 `status=deprecated`
  （检索闸门已有的"已弃用"排除），代表条目写 `instance_count`、`represents_ids`。全部带 `dedupe_batch`，
  原状态存进 `dedupe_prev_status`；不删除任何记录。
- revert_batch：按批还原，状态与标记原样回退。
写入默认关：命令行不带 --apply 只出清单；代码里 apply 需要显式调用。
"""
from __future__ import annotations

import copy
import hashlib
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from .process_distill_gate import session_of

DEDUPE_KINDS = ("pattern", "skill")
SYNTHETIC_SESSIONS = {"isolated", "unknown", "test", "none", ""}
_WS = re.compile(r"\s+")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm(text: Any) -> str:
    return _WS.sub(" ", str(text or "")).strip()


def _sessions_of(record: dict[str, Any], index: dict[str, dict[str, Any]]) -> set[str]:
    """沿来源链（最多 4 层）收集记录涉及的会话号。"""
    found: set[str] = set()
    seen: set[str] = set()
    frontier = [record]
    for _ in range(4):
        nxt: list[dict[str, Any]] = []
        for item in frontier:
            sid = session_of(item)
            if sid:
                found.add(sid)
            for ref in [*(item.get("source_trace_ids") or []), *(item.get("derived_from") or [])]:
                ref = str(ref)
                if ref in seen:
                    continue
                seen.add(ref)
                if ref in index:
                    nxt.append(index[ref])
        frontier = nxt
        if not frontier:
            break
    return found


def plan(records: list[dict[str, Any]], *, kinds: tuple[str, ...] = DEDUPE_KINDS) -> dict[str, Any]:
    index = {str(r.get("process_memory_id")): r for r in records if isinstance(r, dict) and r.get("process_memory_id")}
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for record in records:
        if not isinstance(record, dict) or record.get("kind") not in kinds:
            continue
        if record.get("status") == "deprecated" or record.get("superseded_by"):
            continue  # 已被取代/弃用的不再参与
        text = _norm(record.get("text"))
        if not text:
            continue
        groups.setdefault((str(record["kind"]), text), []).append(record)
    entries = []
    for (kind, text), members in groups.items():
        if len(members) < 2:
            continue
        members = sorted(members, key=lambda r: (str(r.get("created_at") or ""), str(r.get("process_memory_id"))))
        rep, rest = members[0], members[1:]
        sessions: set[str] = set()
        for member in members:
            sessions |= _sessions_of(member, index)
        real = sorted(s for s in sessions if s.casefold() not in SYNTHETIC_SESSIONS)
        entries.append({
            "kind": kind, "representative": rep["process_memory_id"], "text_preview": text[:100],
            "text_sha": hashlib.sha256(text.encode()).hexdigest()[:12], "member_count": len(members),
            "merged_ids": [m["process_memory_id"] for m in rest], "real_session_count": len(real),
            "real_sessions": real[:20], "synthetic_sessions": sorted(s for s in sessions if s.casefold() in SYNTHETIC_SESSIONS),
            "created_by_cluster_copy": len(real) <= 1,
        })
    entries.sort(key=lambda e: -e["member_count"])
    return {"groups": len(entries), "merged_total": sum(len(e["merged_ids"]) for e in entries),
            "records_in_scope": sum(1 for r in records if isinstance(r, dict) and r.get("kind") in kinds), "entries": entries}


_REP_KEYS = ("instance_count", "represents_count", "represents_ids", "dedupe_rep_batch", "updated_at")


def _snapshot(record: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    """只记"原本有的键"和它们的原值；原本没有的键不进快照，回退时据此删掉而不是写成默认值。"""
    return {key: copy.deepcopy(record[key]) for key in keys if key in record}


def _restore(record: dict[str, Any], keys: tuple[str, ...], prev: dict[str, Any]) -> None:
    for key in keys:
        if key in prev:
            record[key] = copy.deepcopy(prev[key])
        else:
            record.pop(key, None)


def apply_plan(store, the_plan: dict[str, Any], *, batch_id: str | None = None) -> dict[str, Any]:
    batch = batch_id or "dedupe_" + uuid.uuid4().hex[:12]
    with store.locked():
        data = store._read_strict()
        by_id = {str(r.get("process_memory_id")): r for r in data["records"] if isinstance(r, dict)}
        merged = 0
        stamp = _now()
        for entry in the_plan["entries"]:
            rep = by_id.get(entry["representative"])
            if rep is None:
                continue
            ids = []
            for mid in entry["merged_ids"]:
                member = by_id.get(mid)
                if member is None or member.get("superseded_by") or member.get("dedupe_batch"):
                    continue
                member["dedupe_prev"] = _snapshot(member, _MEMBER_KEYS)
                member["status"] = "deprecated"
                member["superseded_by"] = entry["representative"]
                member["dedupe_batch"] = batch
                member["updated_at"] = stamp
                ids.append(mid)
                merged += 1
            if ids:
                # 代表条目可能被多个批次先后覆盖：每批把"覆盖前原样"压进历史栈，回退时按栈还原
                rep.setdefault("dedupe_rep_history", []).append({"batch": batch, "prev": _snapshot(rep, _REP_KEYS)})
                rep["instance_count"] = entry["real_session_count"]
                rep["represents_count"] = len(ids) + 1
                rep["represents_ids"] = ids
                rep["dedupe_rep_batch"] = batch
                rep["updated_at"] = stamp
        store._write(data)
    return {"batch_id": batch, "merged": merged}


_MEMBER_KEYS = ("status", "updated_at")


def revert_batch(store, batch_id: str) -> dict[str, Any]:
    with store.locked():
        data = store._read_strict()
        restored = 0
        stamp = _now()
        for record in data["records"]:
            if not isinstance(record, dict):
                continue
            if record.get("dedupe_batch") == batch_id:
                if "dedupe_prev" in record:
                    _restore(record, _MEMBER_KEYS, record.pop("dedupe_prev") or {})
                else:  # 旧批次（只有 dedupe_prev_status）：沿用旧口径
                    prev = record.pop("dedupe_prev_status", None)
                    record["status"] = prev if prev is not None else "active"
                    record["updated_at"] = stamp
                record.pop("superseded_by", None)
                record.pop("dedupe_batch", None)
                restored += 1
            history = record.get("dedupe_rep_history")
            if isinstance(history, list) and any(h.get("batch") == batch_id for h in history if isinstance(h, dict)):
                position = next(i for i, h in enumerate(history) if isinstance(h, dict) and h.get("batch") == batch_id)
                prev = history[position].get("prev") or {}
                if position == len(history) - 1:
                    _restore(record, _REP_KEYS, prev)  # 最新一批：还原到它覆盖之前的样子
                else:
                    history[position + 1]["prev"] = prev  # 夹在中间的一批：后一批的"覆盖前"改成更早的原样，当前值不动
                history.pop(position)
                if not history:
                    record.pop("dedupe_rep_history", None)
            elif record.get("dedupe_rep_batch") == batch_id:  # 旧批次没有历史栈
                for key in ("instance_count", "represents_count", "represents_ids", "dedupe_rep_batch"):
                    record.pop(key, None)
                record["updated_at"] = stamp
        if restored:
            store._write(data)
    return {"batch_id": batch_id, "restored": restored}
