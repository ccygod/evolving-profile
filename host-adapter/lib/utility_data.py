"""效用闭环的只读数据入口：回执轨迹、旧回执、提问入口、结果信号表。

全部只读；没有数据时返回空而不是报错。轮次以 check_id 为键。
"""
from __future__ import annotations

import datetime as _dt
import glob
import json
import sqlite3
from pathlib import Path

from .utility_config import state_root


def parse_at(value) -> _dt.datetime | None:
    try:
        return _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(_dt.timezone.utc)
    except (ValueError, TypeError):
        return None


def _jsonl(path: Path):
    try:
        handle = path.open(encoding="utf-8")
    except OSError:
        return
    with handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def load_ingress(path: Path | None = None) -> dict:
    """check_id → 提问入口行（宿主、模型、提问预览、指纹、来源类型）。"""
    path = path or state_root() / "audit" / "prompt-ingress.jsonl"
    out = {}
    for row in _jsonl(path):
        cid = row.get("hook_invocation_id")
        if cid:
            out.setdefault(cid, row)
    return out


def _turn_from_state(row: dict, state: dict) -> dict:
    cands = (state.get("candidates") or {}).get("items") or []
    injected_ids = [str(i) for i in row.get("injected_ids") or [] if i]
    by_id = {c.get("id"): c for c in cands if isinstance(c, dict)}
    return {
        "check_id": row.get("check_id"), "session_id": row.get("session_id"), "at": row.get("at"),
        "host": state.get("host_id"), "model": state.get("model_id"),
        "prompt_fingerprint": row.get("prompt_fingerprint"), "prompt_origin": row.get("prompt_origin"),
        "injected_ids": injected_ids,
        "injected": [{"id": i, "score": (by_id.get(i) or {}).get("score"), "type": (by_id.get(i) or {}).get("type"),
                      "text": None} for i in injected_ids],
        "candidate_total": (state.get("candidates") or {}).get("total"),
        "policy": (state.get("policy") or {}).get("combined"), "code": (state.get("code") or {}).get("stat_fingerprint"),
        "source": "turn-traces",
    }


def load_turns(*, trace_root: Path | None = None, receipts_root: Path | None = None, ingress: dict | None = None,
               since: _dt.datetime | None = None) -> dict:
    """check_id → 轮次摘要。先读新回执轨迹；再用旧注入回执（hook-output-receipts，带注入原文预览）补缺。"""
    root = state_root()
    trace_root = trace_root or root / "audit" / "turn-traces"
    receipts_root = receipts_root or root / "audit" / "hook-output-receipts"
    ingress = ingress if ingress is not None else {}
    turns: dict = {}
    for path in sorted(glob.glob(str(trace_root / "*.jsonl"))):
        for row in _jsonl(Path(path)):
            if row.get("kind") != "injection" or not row.get("check_id"):
                continue
            at = parse_at(row.get("at"))
            if since and at and at < since:
                continue
            turns.setdefault(row["check_id"], _turn_from_state(row, row.get("retrieval_state") or {}))
    for path in sorted(glob.glob(str(receipts_root / "production" / "*.json"))):
        try:
            rec = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        cid = rec.get("hook_invocation_id")
        if not cid:
            continue
        at = parse_at(rec.get("at"))
        if since and at and at < since:
            continue
        if cid in turns:
            # 新轨迹没有注入原文；旧回执有预览，补进去供重放使用。
            texts = {i.get("id"): i.get("text_preview") for i in rec.get("injected_items") or [] if isinstance(i, dict)}
            for item in turns[cid]["injected"]:
                item["text"] = item["text"] or texts.get(item["id"])
            continue
        ids = [str(i) for i in rec.get("injected_ids") or [] if i]
        items = [{"id": str(i.get("id")), "score": i.get("score"), "type": i.get("type"),
                  "text": i.get("text_preview")} for i in rec.get("injected_items") or [] if isinstance(i, dict) and i.get("id")]
        known = {i["id"] for i in items}
        items += [{"id": i, "score": None, "type": None, "text": None} for i in ids if i not in known]
        turns[cid] = {"check_id": cid, "session_id": rec.get("session_id"), "at": rec.get("at"), "host": None,
                      "model": None, "prompt_fingerprint": None, "prompt_origin": rec.get("prompt_origin"),
                      "injected_ids": [i["id"] for i in items], "injected": items,
                      "candidate_total": rec.get("candidate_count"), "policy": None, "code": None,
                      "source": "hook-output-receipts"}
    for cid, turn in turns.items():
        ing = ingress.get(cid)
        if ing:
            turn["host"] = turn["host"] or ing.get("host_id")
            if not turn["model"] or str(turn["model"]).startswith("unidentified"):
                turn["model"] = ing.get("model") if not str(ing.get("model") or "").startswith("unidentified") else turn["model"]
            turn["prompt_fingerprint"] = turn["prompt_fingerprint"] or ing.get("prompt_fingerprint")
            turn["prompt_origin"] = turn["prompt_origin"] or ing.get("prompt_origin")
            turn["session_id"] = turn["session_id"] or ing.get("session_id")
            turn["prompt_preview"] = ing.get("prompt_preview")
            turn["transcript_path"] = ing.get("transcript_path")
    return turns


def load_signals(db: Path | None = None, *, since: str | None = None) -> list[dict]:
    """结果信号表（只读）。库不存在返回空列表。"""
    db = db or state_root() / "eval" / "outcome-signals" / "signals.sqlite"
    if not Path(db).exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        sql = "SELECT id,type,category,host,session_id,turn_index,check_id,at,confidence,evidence,root_cause FROM signals"
        args: list = []
        if since:
            sql += " WHERE at>=?"
            args.append(since)
        rows = []
        for r in conn.execute(sql, args):
            d = dict(r)
            try:
                d["evidence"] = json.loads(d.get("evidence") or "{}")
            except ValueError:
                d["evidence"] = {}
            rows.append(d)
        return rows
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def covered_sessions(db: Path | None = None) -> set:
    """信号提取已处理（所以"没有信号"有意义）的会话。"""
    db = db or state_root() / "eval" / "outcome-signals" / "signals.sqlite"
    if not Path(db).exists():
        return set()
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {r[0] for r in conn.execute("SELECT session_id FROM sources WHERE session_id IS NOT NULL AND (skip IS NULL OR skip='')")}
    except sqlite3.Error:
        return set()
    finally:
        conn.close()


def signals_by_check(signals: list[dict]) -> dict:
    out: dict = {}
    for s in signals:
        if s.get("check_id"):
            out.setdefault(s["check_id"], []).append(s)
    return out
