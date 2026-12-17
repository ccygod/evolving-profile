#!/usr/bin/env python3
"""5% 随机抽审（D11，默认关）：离线批处理，从轮次轨迹里把高置信候选随机抽 5% 放进"待抽审"清单。

只读轨迹、不碰在线读路径、不改任何返回内容；清单只记编号与当时的置信依据，不存候选正文。
目的：避免只看"被接受的样本"——高置信也会错，抽一部分让人（或日后的标注流程）核对。

  ep-random-audit.py plan  [--days 14] [--rate 0.05] [--min-score 0.8]          # 默认：只报告会抽到什么，不写
  EVOLVING_PROFILE_RANDOM_AUDIT=1 ep-random-audit.py plan --apply               # 追加到清单（开关默认关）
  ep-random-audit.py status

抽样是确定性的：对 (seed, check_id, 候选编号) 取哈希，落在前 rate 的就入选，所以同一份轨迹重复跑得到同一批，
追加时按 (check_id, 候选编号) 去重，批次可重复执行、不会重复入队。清单：<状态根>/eval/spot-check/audit-queue.jsonl（只追加）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ep_trace_reader as reader  # noqa: E402

SCHEMA = "ep.random_audit_queue.v1"
DEFAULT_SEED = "ep-random-audit-v1"


def enabled() -> bool:
    return os.environ.get("EVOLVING_PROFILE_RANDOM_AUDIT", "0").strip().lower() in {"1", "true", "on", "yes"}


def queue_path(root: Path | None = None) -> Path:
    return (Path(root) if root else reader.state_root()) / "eval" / "spot-check" / "audit-queue.jsonl"


def draw(seed: str, check_id: str, candidate_id: str) -> float:
    """[0,1) 的确定性随机数。"""
    digest = hashlib.sha256(f"{seed}|{check_id}|{candidate_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2 ** 64


def _policy_sha(state: dict) -> str | None:
    policy = state.get("policy")
    return hashlib.sha256(json.dumps(policy, sort_keys=True, default=str).encode()).hexdigest()[:12] if policy else None


def eligible(row: dict, min_score: float):
    """高置信候选：注入回执里被注入的、工具调用里被返回的，且分数不低于 min_score。"""
    state = row.get("retrieval_state") or {}
    items = (state.get("candidates") or {}).get("items") or []
    kind = row.get("kind")
    for item in items:
        score = item.get("score")
        if score is None or score < min_score or not item.get("id"):
            continue
        if kind == "injection" and not item.get("injected"):
            continue
        if kind == "tool_call" and not item.get("returned"):
            continue
        yield item, state


def plan(root: Path | None, days: int, rate: float, min_score: float, seed: str) -> dict:
    existing = set()
    path = queue_path(root)
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                existing.add((row["check_id"], row["candidate_id"]))
            except (ValueError, KeyError):
                continue
    seen, eligible_count, drawn, fresh = set(), 0, 0, []
    for row in reader.iter_trace_rows(root, days):
        if row.get("kind") not in {"injection", "tool_call"} or not row.get("check_id"):
            continue
        for item, state in eligible(row, min_score):
            key = (row["check_id"], str(item["id"]))
            if key in seen:
                continue
            seen.add(key)
            eligible_count += 1
            if draw(seed, *key) >= rate:
                continue
            drawn += 1
            if key in existing:
                continue
            fresh.append({"schema": SCHEMA, "check_id": key[0], "candidate_id": key[1],
                          "source_kind": row["kind"] + (":" + str(row.get("tool")) if row.get("tool") else ""),
                          "host_id": state.get("host_id"), "trace_at": row.get("at"),
                          "basis": {k: item.get(k) for k in ("score", "type", "source", "status", "filter_reason") if item.get(k) is not None},
                          "policy_sha": _policy_sha(state), "rate": rate, "min_score": min_score, "seed": seed})
    return {"eligible": eligible_count, "drawn": drawn, "already_queued": drawn - len(fresh), "new": fresh,
            "observed_rate": round(drawn / eligible_count, 4) if eligible_count else None}


def apply(entries: list[dict], root: Path | None = None) -> int:
    path = queue_path(root)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    batch = "audit-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    queued_at = datetime.now(timezone.utc).isoformat()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        for entry in entries:
            os.write(fd, (json.dumps({**entry, "batch_id": batch, "queued_at": queued_at}, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return len(entries)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["plan", "status"])
    p.add_argument("--days", type=int, default=14)
    p.add_argument("--rate", type=float, default=0.05)
    p.add_argument("--min-score", type=float, default=0.8)
    p.add_argument("--seed", default=DEFAULT_SEED)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--root", type=Path, help="状态根（测试用）")
    a = p.parse_args(argv)
    if a.command == "status":
        path = queue_path(a.root)
        print(json.dumps({"queued": len(path.read_text().splitlines()) if path.is_file() else 0}))
        return 0
    result = plan(a.root, a.days, a.rate, a.min_score, a.seed)
    report = {k: v for k, v in result.items() if k != "new"} | {"new_count": len(result["new"]), "mode": "apply" if a.apply else "dry-run"}
    if a.apply:
        if not enabled():
            print("随机抽审默认关：设置 EVOLVING_PROFILE_RANDOM_AUDIT=1 后才写清单。", file=sys.stderr)
            print(json.dumps(report, ensure_ascii=False))
            return 3
        report["appended"] = apply(result["new"], a.root)
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
