"""离线回放：拿真实的引导回执轨迹（只读）逐轮喂给 proactive.decide_turn，输出四档分布，看它"会不会太吵"。

数据：<state>/audit/guidance-entry-receipts/*.json（每轮提示一个回执，含会话与本轮用户原话）。只读。
合成会话（audit/synthetic-sessions.jsonl 登记的）与子智能体回传（<agent-message ...）不算真实用户提问，跳过并计数。
决策写到临时日志（EP_PROACTIVE_LOG 指向临时文件，mode=shadow），不碰线上决策日志。
交接卡：每个会话按 handoff.handoff_card 取一次（有纪要用纪要，没有就从原始事件拼，只读库）；--no-cards 则只测意图/空卡。
每个会话的第一轮按 session_start 事件，其余按 prompt。到期意图为空（目前线上没有数据）；--due-file 可给一份 JSON 列表模拟。
用法：python proactive_replay.py [--since 2026-12-10] [--limit 1000] [--no-cards] [--json]
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import sys
import tempfile
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if __name__ == "__main__":  # EP 自有开关文件（<状态根>/config/switches.env）：环境里没有的开关从这里补
    try:
        import ep_switch_loader
        ep_switch_loader.apply()
    except Exception:
        pass


def load_turns(receipts_dir: str, since: str | None, synthetic: set):
    rows, skipped = [], collections.Counter()
    for f in glob.glob(os.path.join(receipts_dir, "*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            skipped["unreadable"] += 1
            continue
        task = (d.get("request") or {}).get("task") or {}
        msg = (task.get("current_user_message") or task.get("objective") or "").strip()
        sid, at = d.get("session_id") or "", d.get("at") or ""
        if since and at < since:
            continue
        if sid in synthetic:
            skipped["synthetic"] += 1
            continue
        if msg.startswith("<agent-message") or not msg:
            skipped["agent_message_or_empty"] += 1
            continue
        rows.append({"session": sid, "at": at, "question": msg})
    rows.sort(key=lambda r: (r["session"], r["at"]))
    return rows, skipped


def replay(turns, *, cards: dict, due: list | None = None, log_file: str) -> dict:
    saved = {k: os.environ.get(k) for k in ("EP_PROACTIVE_MODE", "EP_PROACTIVE_LOG")}
    os.environ["EP_PROACTIVE_MODE"] = "shadow"
    os.environ["EP_PROACTIVE_LOG"] = log_file
    try:
        return _replay(turns, cards, due)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _replay(turns, cards, due):
    import proactive as pa
    tiers, reasons, per_session = collections.Counter(), collections.Counter(), collections.defaultdict(collections.Counter)
    first = set()
    for t in turns:
        ev = "prompt" if t["session"] in first else "session_start"
        first.add(t["session"])
        now = datetime.fromisoformat(t["at"].replace("Z", "+00:00")) if t["at"] else datetime.now(timezone.utc)
        r = pa.decide_turn(t["question"], t["session"], due, cards.get(t["session"]), event=ev, now=now)
        assert r["delivered"] is False
        tiers[r["tier"]] += 1
        reasons[r["reason"]] += 1
        per_session[t["session"]][r["tier"]] += 1
    n = len(turns)
    noisy = sum(1 for c in per_session.values() if c["brief"] + c["interrupt"] > 3)
    return {"turns": n, "sessions": len(per_session), "tiers": dict(tiers),
            "spoken_rate": round((tiers["brief"] + tiers["interrupt"]) / n, 4) if n else 0.0,
            "reasons": dict(reasons.most_common(8)), "sessions_with_more_than_3_spoken": noisy}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="主动记忆决策的离线回放（只读）")
    ap.add_argument("--receipts-dir")
    ap.add_argument("--since")
    ap.add_argument("--limit", type=int, default=0, help="最多回放多少轮（0=全部）")
    ap.add_argument("--no-cards", action="store_true")
    ap.add_argument("--due-file")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    import summarize_pending as sp
    root = sp.state_root()
    turns, skipped = load_turns(a.receipts_dir or os.path.join(root, "audit", "guidance-entry-receipts"), a.since,
                                sp.synthetic_session_ids())
    if a.limit:
        turns = turns[-a.limit:]
    cards, card_stats = {}, collections.Counter()
    if not a.no_cards:
        import handoff
        for sid in sorted({t["session"] for t in turns}):
            try:
                c = handoff.handoff_card(sid)
            except Exception:  # noqa: BLE001
                c = {"found": False}
            cards[sid] = c
            card_stats["found" if c.get("found") else "missing"] += 1
            if c.get("found"):
                card_stats[c.get("source", "?")] += 1
    due = json.load(open(a.due_file, encoding="utf-8")) if a.due_file else None
    with tempfile.TemporaryDirectory() as td:
        out = replay(turns, cards=cards, due=due, log_file=os.path.join(td, "decisions.jsonl"))
    out["skipped"] = dict(skipped)
    out["cards"] = dict(card_stats)
    print(json.dumps(out, ensure_ascii=False, indent=2) if a.json else
          "\n".join("%s: %s" % kv for kv in out.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
