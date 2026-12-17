#!/usr/bin/env python3
"""人工抽检（B11，默认关）：从最近的轮次轨迹里按分层随机抽 N 轮，排成一页给人看，并记下人的判断。

只做工具，不替人判断；不阻塞任何流程；抽检记录供评测与效用模块以后读。

  EVOLVING_PROFILE_SPOT_CHECK=1 ep-spot-check.py sample [--n 10] [--days 14] [--seed S] [--include-synthetic]
  EVOLVING_PROFILE_SPOT_CHECK=1 ep-spot-check.py record CHECK_ID --verdict good|irrelevant|harmful|missed [--note 文字] [--missed 漏了什么]
  EVOLVING_PROFILE_SPOT_CHECK=1 ep-spot-check.py status

分层：按（宿主，本轮有没有注入）分层，每层至少 1 轮（N 允许时），其余按层大小比例分配；
同一 seed 抽到同一批；已判断过的轮次不再抽。页面只含提问摘要（宿主截断的短摘要）、注入候选的编号/类型/分数、
事后读了什么（工具、读源条数）、结果信号；不含注入全文。判断写入 <状态根>/eval/spot-check/judgments.jsonl（只追加）。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ep_trace_reader as reader  # noqa: E402

VERDICTS = ("good", "irrelevant", "harmful", "missed")
SCHEMA = "ep.spot_check.v1"


def enabled() -> bool:
    return os.environ.get("EVOLVING_PROFILE_SPOT_CHECK", "0").strip().lower() in {"1", "true", "on", "yes"}


def spot_dir(root: Path | None = None) -> Path:
    return (Path(root) if root else reader.state_root()) / "eval" / "spot-check"


def judgments(root: Path | None = None) -> list[dict]:
    path = spot_dir(root) / "judgments.jsonl"
    rows = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def collect_turns(root: Path | None, days: int, include_synthetic: bool) -> list[dict]:
    """每个 check_id 一轮：注入记录 + 之后同 check_id 的工具调用。"""
    turns: dict[str, dict] = {}
    tools: dict[str, list[dict]] = {}
    for row in reader.iter_trace_rows(root, days):
        cid = row.get("check_id")
        if not cid:
            continue
        if row.get("kind") == "injection":
            if not include_synthetic and row.get("prompt_origin") != "user_direct":
                continue
            turns[cid] = row
        elif row.get("kind") == "tool_call":
            tools.setdefault(cid, []).append(row)
    out = []
    for cid, row in turns.items():
        state = row.get("retrieval_state") or {}
        items = (state.get("candidates") or {}).get("items") or []
        out.append({"check_id": cid, "at": row.get("at"), "host": state.get("host_id") or "unknown",
                    "injected": [i for i in items if i.get("injected")], "candidate_total": (state.get("candidates") or {}).get("total", 0),
                    "tools": tools.get(cid, [])})
    return out


def stratified_sample(turns: list[dict], n: int, seed: str) -> list[dict]:
    """分层：（宿主，有无注入）；每层先各取 1，剩余按层大小比例，最大余数法分配；同 seed 同结果。"""
    rng = random.Random(seed)
    strata: dict[tuple, list[dict]] = {}
    for turn in sorted(turns, key=lambda t: t["check_id"]):
        strata.setdefault((turn["host"], bool(turn["injected"])), []).append(turn)
    keys = sorted(strata)
    n = min(n, len(turns))
    quota = {k: 0 for k in keys}
    for k in keys[:n]:
        quota[k] = 1
    remaining = n - sum(quota.values())
    if remaining > 0:
        room = {k: len(strata[k]) - quota[k] for k in keys}
        total = sum(room.values()) or 1
        shares = {k: remaining * room[k] / total for k in keys}
        for k in keys:
            take = min(room[k], int(shares[k]))
            quota[k] += take
        left = n - sum(quota.values())
        for k in sorted(keys, key=lambda k: shares[k] - int(shares[k]), reverse=True):
            if left <= 0:
                break
            if quota[k] < len(strata[k]):
                quota[k] += 1
                left -= 1
    picked = []
    for k in keys:
        picked += rng.sample(strata[k], quota[k])
    return sorted(picked, key=lambda t: t["at"] or "")


def render_page(sample: list[dict], previews: dict, signals: dict) -> str:
    lines = ["# 人工抽检（%d 轮）" % len(sample), "",
             "判断用：`ep-spot-check.py record <check_id> --verdict good|irrelevant|harmful|missed [--note ..] [--missed ..]`",
             "good=注入有用  irrelevant=无关  harmful=有害/误导  missed=该给而没给（用 --missed 写漏了什么）", ""]
    for number, turn in enumerate(sample, 1):
        lines += [f"## {number}. {turn['check_id']}  ({turn['host']}, {turn['at']})", "",
                  f"- 提问摘要：{previews.get(turn['check_id'], '（无摘要）')}",
                  f"- 候选 {turn['candidate_total']} 条，注入 {len(turn['injected'])} 条："]
        for item in turn["injected"][:12]:
            lines.append(f"  - {item.get('id')}  类型={item.get('type', '?')}  分数={item.get('score', '?')}")
        reads = turn["tools"]
        lines.append(f"- 事后读了什么：{len(reads)} 次工具调用" if reads else "- 事后读了什么：无")
        for call in reads[:8]:
            lines.append(f"  - {call.get('tool')}  返回 {call.get('returned_count')}  读源 {call.get('source_read_count')}  失败={bool(call.get('failed'))}")
        sig = signals.get(turn["check_id"], [])
        lines.append("- 结果信号：" + ("；".join(f"{s['type']}({s['category']},{s['confidence']})" for s in sig) if sig else "无"))
        lines.append("")
    return "\n".join(lines)


def record(check_id: str, verdict: str, note: str = "", missed: str = "", root: Path | None = None) -> dict:
    if verdict not in VERDICTS:
        raise ValueError("verdict 必须是 " + "/".join(VERDICTS))
    if verdict == "missed" and not missed:
        raise ValueError("verdict=missed 时用 --missed 写漏了什么")
    entry = {"schema": SCHEMA, "check_id": check_id, "verdict": verdict, "note": note[:500], "missed": missed[:500],
             "judged_at": datetime.now(timezone.utc).isoformat()}
    directory = spot_dir(root)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / "judgments.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return entry


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["sample", "record", "status"])
    p.add_argument("check_id", nargs="?")
    p.add_argument("--n", type=int, default=10)
    p.add_argument("--days", type=int, default=14)
    p.add_argument("--seed")
    p.add_argument("--include-synthetic", action="store_true")
    p.add_argument("--verdict")
    p.add_argument("--note", default="")
    p.add_argument("--missed", default="")
    p.add_argument("--root", type=Path, help="状态根（测试用）")
    a = p.parse_args(argv)
    if not enabled():
        print("人工抽检默认关：设置 EVOLVING_PROFILE_SPOT_CHECK=1 后再用。", file=sys.stderr)
        return 3
    if a.command == "record":
        if not a.check_id or not a.verdict:
            p.error("record 需要 CHECK_ID 和 --verdict")
        print(json.dumps(record(a.check_id, a.verdict, a.note, a.missed, a.root), ensure_ascii=False))
        return 0
    done = judgments(a.root)
    if a.command == "status":
        counts = {v: sum(1 for j in done if j["verdict"] == v) for v in VERDICTS}
        print(json.dumps({"judged": len(done), **counts}, ensure_ascii=False))
        return 0
    judged = {j["check_id"] for j in done}
    turns = [t for t in collect_turns(a.root, a.days, a.include_synthetic) if t["check_id"] not in judged]
    seed = a.seed or datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    sample = stratified_sample(turns, a.n, seed)
    ids = [t["check_id"] for t in sample]
    print(render_page(sample, reader.prompt_previews(ids, a.root), reader.outcome_signals(ids, a.root)))
    print(f"\n（seed={seed}，候选轮次 {len(turns)}，已判断 {len(judged)}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
