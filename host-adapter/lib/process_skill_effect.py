"""H5：按（技能，模型家族）记录有效性，并给出吊销建议（默认只出清单，不改任何记录）。

数据来源（均只读）：
- 加载事件：工具调用审计（agent_recall / agent_research / read_agent_process_memory 的 memory_ids、session_id、时间）；
  模型家族由调用方给的 `model_of(session_id, at)` 解析，解析不出的记为 `unknown`。
- 事后信号：结果信号表 signals.sqlite（同一会话里加载之后一个时间窗内的信号）。

判定（保守）：加载后窗口内
- 有负向信号（纠正、测试/构建/lint 失败、改动被丢弃、提交回滚、重问）且没有正向信号 -> ineffective
- 有正向信号（明确肯定、测试/构建/lint 恢复）且没有负向信号 -> effective
- 其余（没有信号，或正负并存）-> unobserved / mixed，不计入任何一边
吊销建议：同一（技能，模型家族）按时间排序，最近连续 ineffective 达阈值（默认 3）且之后没有 effective。
"suspected_correction"（疑似纠正）单独计、不算负向，避免误吊。
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

NEGATIVE = {"correction", "test_failed", "lint_failed", "build_failed", "change_discarded", "commit_reverted", "reask"}
POSITIVE = {"explicit_positive", "test_recovered", "lint_recovered", "build_recovered"}
LOAD_TOOLS = {"agent_recall", "agent_research", "read_agent_process_memory"}


def _parse(ts: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def model_index_from_records(records: Iterable[dict[str, Any]]) -> dict[str, str]:
    """过程记忆里每次 MCP 工具调用都有一条 trace，带 tool_call_id 和 model_profile.family（来自会话绑定）。
    用它给加载审计补模型标识：审计行自己没有模型字段时，按 tool_call_id 对上 trace。unknown 不收。"""
    index: dict[str, str] = {}
    for record in records:
        call = record.get("tool_call_id")
        family = (record.get("model_profile") or {}).get("family")
        if call and family and str(family).casefold() not in {"unknown", "historical_unknown", "none", ""}:
            index[str(call)] = str(family)
    return index


def load_events(activity_path: str | Path, *, model_of: Callable[[str, str], str | None] | None = None,
                skill_of: Callable[[str], str] | None = None, model_by_call: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """读工具调用审计，展开成（技能 id，会话，时间，模型家族）事件。
    模型标识的取值顺序：审计行自带的 model_family / model（控制器补上该字段后）、按 tool_call_id 对上的 trace（model_by_call）、
    调用方给的 model_of(session, at)，都没有则 unknown。"""
    events: list[dict[str, Any]] = []
    path = Path(activity_path)
    if not path.exists():
        return events
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("tool") not in LOAD_TOOLS or not row.get("session_id"):
            continue
        ids = [str(i) for i in (row.get("memory_ids") or []) if str(i).startswith("pm_")]
        for pid in ids:
            own = row.get("model_family") or row.get("model")
            family = ((own if str(own or "").casefold() not in {"", "unknown"} else None)
                      or (model_by_call or {}).get(str(row.get("tool_call_id") or ""))
                      or (model_of(row["session_id"], row.get("at")) if model_of else None) or "unknown")
            events.append({"skill_id": skill_of(pid) if skill_of else pid, "session_id": str(row["session_id"]), "at": row.get("at"), "model_family": family})
    return events


def load_signals(signals_path: str | Path) -> dict[str, list[dict[str, Any]]]:
    conn = sqlite3.connect(f"file:{signals_path}?mode=ro&immutable=1", uri=True)
    try:
        rows = conn.execute("SELECT session_id, type, at FROM signals WHERE session_id IS NOT NULL").fetchall()
    finally:
        conn.close()
    by_session: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sid, typ, at in rows:
        by_session[str(sid)].append({"type": typ, "at": at})
    return by_session


def judge(event: dict[str, Any], signals_by_session: dict[str, list[dict[str, Any]]], *, window_hours: float = 6.0) -> str:
    start = _parse(event.get("at"))
    if start is None:
        return "unobserved"
    end = start + timedelta(hours=window_hours)
    neg = pos = 0
    for signal in signals_by_session.get(event["session_id"], []):
        at = _parse(signal.get("at"))
        if at is None:
            continue
        if at.tzinfo is None and start.tzinfo is not None:
            at = at.replace(tzinfo=start.tzinfo)
        if not (start <= at <= end):
            continue
        neg += signal["type"] in NEGATIVE
        pos += signal["type"] in POSITIVE
    if neg and not pos:
        return "ineffective"
    if pos and not neg:
        return "effective"
    return "mixed" if neg and pos else "unobserved"


def summarize(events: Iterable[dict[str, Any]], signals_by_session: dict[str, list[dict[str, Any]]], *,
              window_hours: float = 6.0, revoke_after: int = 3) -> dict[str, Any]:
    table: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for event in events:
        table[(event["skill_id"], event["model_family"])].append((str(event.get("at") or ""), judge(event, signals_by_session, window_hours=window_hours)))
    rows, suggestions = [], []
    for (skill, family), items in sorted(table.items()):
        items.sort()
        counts = {k: sum(1 for _, v in items if v == k) for k in ("effective", "ineffective", "mixed", "unobserved")}
        streak = 0
        for _, verdict in reversed(items):
            if verdict == "ineffective":
                streak += 1
            elif verdict in {"effective", "mixed"}:
                break
        row = {"skill_id": skill, "model_family": family, "loads": len(items), **counts, "trailing_ineffective_streak": streak}
        rows.append(row)
        if streak >= revoke_after:
            suggestions.append({**row, "suggestion": "revoke_for_model_family", "applied": False})
    return {"window_hours": window_hours, "revoke_after": revoke_after, "pairs": len(rows), "total_loads": sum(r["loads"] for r in rows),
            "loads_with_known_model": sum(r["loads"] for r in rows if r["model_family"] != "unknown"),
            "observed_loads": sum(r["effective"] + r["ineffective"] + r["mixed"] for r in rows), "rows": rows, "revocation_suggestions": suggestions}
