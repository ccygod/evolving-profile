"""轮次轨迹、提问摘要、结果信号的只读读取（人工抽检与随机抽审共用）。只读，不写任何东西。"""
from __future__ import annotations

import gzip
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path


def state_root() -> Path:
    return Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")


def trace_dir(root: Path | None = None) -> Path:
    return (Path(root) if root else state_root()) / "audit" / "turn-traces"


def iter_trace_rows(root: Path | None = None, days: int = 14, now: datetime | None = None):
    """按日分片读轨迹（含 .jsonl.gz 归档），只取最近 days 天；坏行跳过。"""
    base = trace_dir(root)
    if not base.is_dir():
        return
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).date().isoformat()
    for path in sorted(base.iterdir()):
        stem = path.name.split(".")[0]
        if stem < cutoff or not (path.name.endswith(".jsonl") or path.name.endswith(".jsonl.gz")):
            continue
        opener = gzip.open if path.name.endswith(".gz") else open
        try:
            with opener(path, "rt", encoding="utf-8") as stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        yield row
        except OSError:
            continue


def prompt_previews(check_ids, root: Path | None = None) -> dict[str, str]:
    """check_id -> 提问摘要（prompt-ingress 里的 prompt_preview，已是宿主截断过的短摘要）。"""
    wanted, found = set(check_ids), {}
    path = (Path(root) if root else state_root()) / "audit" / "prompt-ingress.jsonl"
    if not wanted or not path.is_file():
        return found
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            cid = row.get("hook_invocation_id")
            if cid in wanted and row.get("prompt_preview"):
                found[cid] = str(row["prompt_preview"])
    return found


def outcome_signals(check_ids, root: Path | None = None) -> dict[str, list[dict]]:
    """check_id -> 结果信号（类型、置信度、规则）；库不存在时返回空。"""
    path = (Path(root) if root else state_root()) / "eval" / "outcome-signals" / "signals.sqlite"
    out: dict[str, list[dict]] = {}
    if not path.is_file() or not check_ids:
        return out
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        ids = list(check_ids)
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" * len(chunk))
            for cid, kind, cat, conf, rule in conn.execute(
                    f"SELECT check_id, type, category, confidence, rule FROM signals WHERE check_id IN ({marks})", chunk):
                out.setdefault(cid, []).append({"type": kind, "category": cat, "confidence": conf, "rule": rule})
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return out
