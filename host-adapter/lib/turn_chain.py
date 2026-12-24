"""一轮对话的完整链路：提问 → 检索 → 送达 → 工具调用 → 回答 → 是否用到 → 纠正。只读。

编号：check_id 就是提问钩子的 hook_invocation_id，一轮一个；query_id（= execution_id）是控制器那次检索的编号。
两者都能拿来查；旧数据里只有一种编号的行，靠同一轮里同时带两种编号的行（送达回执、轮次轨迹）接上。
"""
from __future__ import annotations

import gzip
import json
import sqlite3
from pathlib import Path

from . import receipt_pack
from .turn_trace import load_turn_trace, state_root

STAGES = ("prompt", "retrieval", "delivery", "tool_calls", "answer", "memory_use", "correction")
_ID_FIELDS = ("check_id", "hook_invocation_id", "query_id", "execution_id")


def _open(path: Path):
    return gzip.open(path, "rt", encoding="utf-8", errors="replace") if path.suffix == ".gz" else path.open(encoding="utf-8", errors="replace")


def rows_with(path: Path, wanted: set):
    """文件里提到任一编号的 JSON 行。先做子串判断再解析，几百 MB 的审计也只要一两秒。"""
    try:
        handle = _open(path)
    except OSError:
        return
    with handle:
        for line in handle:
            if any(w in line for w in wanted):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield receipt_pack.unpack(row)


def audit_files(audit: Path, name: str, *, archives: int = 0) -> list[Path]:
    """当前审计文件，加上最近几份轮转归档（新的在前）。"""
    old = sorted((audit / "archive" / name).glob("*.jsonl.gz"), reverse=True)[:archives] if archives else []
    return [audit / f"{name}.jsonl", *old]


def _pick(row: dict, keys: tuple) -> dict:
    return {k: row[k] for k in keys if row.get(k) not in (None, "", [], {})}


def _matches(row: dict, ids: set) -> bool:
    return any(str(row.get(k) or "") in ids for k in _ID_FIELDS)


def _signals(root: Path, check_ids: set) -> tuple[list, list]:
    db = root / "eval" / "outcome-signals" / "signals.sqlite"
    if not db.exists() or not check_ids:
        return [], []
    marks = ",".join("?" * len(check_ids))
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        signals = [dict(r) for r in conn.execute(
            f"SELECT id, type, at, confidence, root_cause, root_cause_note, root_cause_by FROM signals WHERE check_id IN ({marks}) ORDER BY at",
            sorted(check_ids))]
        has_use = conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_use'").fetchone()
        use = [dict(r) for r in conn.execute(
            f"SELECT memory_id, verdict, shared, evidence FROM memory_use WHERE check_id IN ({marks})", sorted(check_ids))] if has_use else []
        return signals, use
    finally:
        conn.close()


def load_chain(identifier: str, *, root: Path | None = None, archives: int = 0) -> dict:
    """给 check_id 或 query_id，列出整条链。archives：另外翻几份轮转归档（归档大，默认不翻）。"""
    root = Path(root) if root else state_root()
    audit = root / "audit"
    identifier = str(identifier or "").strip()
    chain: dict = {"id": identifier, "check_id": None, "query_ids": [], "stages": {s: [] for s in STAGES}, "missing": list(STAGES)}
    if not identifier:
        return chain
    ids = {identifier}
    effect_files = audit_files(audit, "memory-effectiveness", archives=archives)
    control_files = audit_files(audit, "query-controller", archives=archives)
    trace_files = sorted((audit / "turn-traces").glob("*.jsonl"), reverse=True)
    # 先把两种编号互相补齐，再按全部编号取行
    for path in [*trace_files, *effect_files, *control_files]:
        for row in rows_with(path, {identifier}):
            if _matches(row, {identifier}):
                ids |= {str(row[k]) for k in _ID_FIELDS if row.get(k)}
        if len(ids) > 1:
            break
    stages = chain["stages"]
    checks: set = set()
    for row in rows_with(audit / "prompt-ingress.jsonl", ids):
        if row.get("hook_invocation_id") in ids:
            checks.add(row["hook_invocation_id"])
            stages["prompt"].append(_pick(row, ("at", "host_id", "model", "session_id", "prompt_origin", "prompt_preview")))
    for path in control_files:
        for row in rows_with(path, ids):
            if _matches(row, ids):
                stages["retrieval"].append({"source": "query-controller", **_pick(row, (
                    "at", "event", "query_id", "client", "shape", "outcome", "result_count", "elapsed_ms", "memory_action"))})
    for row in rows_with(audit / "recall-semantic.jsonl", ids):
        if _matches(row, ids):
            stages["retrieval"].append({"source": "recall-semantic", **_pick(row, (
                "at", "query_id", "relevance_candidate_count", "relevance_admitted_count", "relevance_rejected_count", "elapsed_seconds"))})
    for path in effect_files:
        for row in rows_with(path, ids):
            if not _matches(row, ids):
                continue
            stage = row.get("stage")
            if stage == "injection":
                checks |= {row["hook_invocation_id"]} if row.get("hook_invocation_id") else set()
                stages["delivery"].append({"source": "memory-effectiveness", **_pick(row, ("at", "query_id", "injected_count", "injected_ids", "memory_action"))})
            elif stage == "answer":
                stages["answer"].append(_pick(row, ("at", "query_id", "answer_chars", "cited_ids", "likely_used_ids", "answer_preview")))
            elif stage == "correction":
                stages["correction"].append({"source": "memory-effectiveness", **_pick(row, ("at", "query_id", "correction_check_id", "correction_preview"))})
    for check in sorted(checks or {identifier}):
        trace = load_turn_trace(check, root=audit / "turn-traces", audit_root=audit)
        if trace["injection"]:
            checks.add(check)
            stages["delivery"].append({"source": trace["sources"][0] if trace["sources"] else None,
                                       **_pick(trace["injection"], ("at", "query_id", "injected_ids"))})
        stages["tool_calls"] += [_pick(c, ("at", "invocation_started_at", "tool", "tool_name", "tool_call_id", "returned_count",
                                           "memory_ids", "binding_state")) for c in trace["tool_calls"]]
    signals, use = _signals(root, checks or {identifier})
    stages["correction"] += [{"source": "outcome-signals", **{k: v for k, v in s.items() if v is not None}} for s in signals]
    stages["memory_use"] = use
    chain["check_id"] = sorted(checks)[0] if checks else None
    chain["query_ids"] = sorted({str(r["query_id"]) for s in ("retrieval", "delivery", "answer", "correction") for r in stages[s] if r.get("query_id")})
    chain["missing"] = [s for s in STAGES if not stages[s]]
    return chain


def delivered_memories(check_ids: set, *, audit: Path | None = None, archives: int = 0) -> dict:
    """check_id → [{id, text}]：那一轮实际送达的记忆与预览文字。先看小回执，缺的再翻送达台账。"""
    audit = audit or state_root() / "audit"
    missing, out = set(check_ids), {}

    def take(row: dict) -> None:
        cid = row.get("hook_invocation_id")
        if cid in missing and row.get("stage", "injection") == "injection":
            items = [{"id": str(i["id"]), "text": i.get("text_preview") or i.get("text") or ""}
                     for i in row.get("injected_items") or [] if isinstance(i, dict) and i.get("id")]
            if items:
                out[cid] = items
                missing.discard(cid)

    for path in (audit / "hook-output-receipts" / "production").glob("*.json"):
        if not missing:
            break
        try:
            take(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    for path in audit_files(audit, "memory-effectiveness", archives=archives):
        if not missing:
            break
        for row in rows_with(path, {'"injection"'}):
            take(row)
    return out
