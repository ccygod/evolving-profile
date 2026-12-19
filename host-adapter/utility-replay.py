#!/usr/bin/env python3
"""K1 夜间配对重放（记忆侧）。默认 dry-run：只输出"将重放多少轮、预估多少 token"，不写盘、不调模型。

  utility-replay.py plan   [--json] [--write-pack DIR]     选轮、估算；--write-pack 才落任务包
  utility-replay.py run    --pack DIR --execute            调模型生成各臂回答（需环境变量，见 config/utility.json）
  utility-replay.py ingest --pack DIR [--judge] --db PATH  读结果、判定、根因分流、写信用库
  utility-replay.py demote [--db PATH]                     降级建议清单（只读）
  utility-replay.py rejudge --pack DIR [--pack DIR2 | --all] [--db PATH] [--out FILE]
                                                           用多维量表重判旧对照（调裁判模型，不写信用库），
                                                           输出新旧胜负方向一致率、平局比例、位置偏差

预算触线：run 保存断点后以 75 退出，稍后重跑同一命令即从断点继续。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import utility_config as C  # noqa: E402
from lib import utility_data as D  # noqa: E402
from lib import utility_run as R  # noqa: E402
from lib.utility_credits import CreditStore, demotion_candidates  # noqa: E402


def _common(ap):
    ap.add_argument("--config")
    ap.add_argument("--days", type=int)
    ap.add_argument("--trace-root", type=Path)
    ap.add_argument("--receipts-root", type=Path)
    ap.add_argument("--ingress", type=Path)
    ap.add_argument("--signals-db", type=Path)
    ap.add_argument("--db", type=Path, help="信用库路径；默认取配置")
    ap.add_argument("--json", action="store_true")


def _load(args, cfg):
    days = args.days or cfg["data"]["window_days"]
    since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)
    ingress = D.load_ingress(args.ingress)
    turns = D.load_turns(trace_root=args.trace_root, receipts_root=args.receipts_root, ingress=ingress, since=since)
    signals = D.load_signals(args.signals_db)
    return turns, D.signals_by_check(signals)


def cmd_plan(args, cfg) -> int:
    turns, by_check = _load(args, cfg)
    db = args.db or C.resolve_path(cfg, "credits_db")
    from lib.utility_credits import replayed_check_ids_ro
    replayed = replayed_check_ids_ro(db)  # 只读取已重放轮次（含排错队列）；库不存在时不创建
    p = R.plan(cfg, turns, by_check, replayed=replayed)
    out = {"mode": "dry-run", "turns_with_receipt": len(turns), "pool_replayable": p["selection"]["pool_size"],
           "excluded": p["selection"]["excluded"], "high_leverage_available": p["selection"]["high_leverage_available"],
           "control_available": p["selection"]["control_available"], "will_replay_turns": len(p["tasks"]),
           "by_stratum": {s: sum(1 for t in p["tasks"] if t["stratum"] == s) for s in ("high_leverage", "control")},
           "sandbox_needed_turns": p["sandbox_needed"], "tasks_without_any_memory_text": p["tasks_without_any_memory_text"],
           "estimated_tokens": p["estimate"]["expected_tokens"], "upper_bound_tokens": p["estimate"]["upper_bound_tokens"],
           "cap": p["cap"], "nightly_limits": {"max_turns": cfg["replay"]["nightly_max_turns"],
                                              "max_tokens": cfg["replay"]["nightly_max_tokens"]}}
    if p["selection"].get("split"):
        out["by_queue"] = {q: sum(1 for t in p["tasks"] if t.get("queue") == q) for q in ("overall", "debug")}
        out["split"] = p["selection"]["split"]
    if args.write_pack:
        from lib import utility_select as S
        S.write_pack(p["tasks"], args.write_pack, {"at": _dt.datetime.now(_dt.timezone.utc).isoformat()})
        out["pack_written"] = str(args.write_pack)
    print(json.dumps(out, ensure_ascii=False, indent=None if args.json else 2))
    return 0


def cmd_run(args, cfg) -> int:
    from lib.utility_model import EX_TEMPFAIL, ChatExecutor, ModelNotConfigured
    if not args.execute:
        print("未加 --execute：只做检查，不调模型。")
        return 0
    try:
        ex = ChatExecutor.from_env(cfg["replay"]["model_env"], caller="utility_replay", timeout=cfg["replay"]["request_timeout_s"])
    except ModelNotConfigured as error:
        print(str(error), file=sys.stderr)
        return 2
    cap = args.max_tokens or cfg["replay"]["nightly_max_tokens"]
    res = R.run_pack(args.pack, ex, cfg, token_cap=int(cap))
    print(json.dumps(res, ensure_ascii=False))
    return EX_TEMPFAIL if res["status"] == "paused" else 0


def cmd_ingest(args, cfg) -> int:
    from lib import utility_judge as J
    from lib.utility_model import ChatExecutor, ModelNotConfigured
    judge = None
    if args.judge:
        try:
            jx = ChatExecutor.from_env(cfg["replay"]["judge_env"], caller="utility_judge", timeout=cfg["replay"]["request_timeout_s"])
            exec_model = __import__("os").environ.get(cfg["replay"]["model_env"]["model"], "")
            if C.feature_enabled(cfg, "judge_scale_v2"):
                judge = J.ScaleJudge(jx, judge_model=jx.model, exec_model=exec_model,
                                     require_different_family=cfg["judge"]["require_different_family"],
                                     swap_positions=cfg["judge"]["swap_positions"],
                                     tie_band=float(cfg["judge_scale_v2"]["tie_band"]))
            else:
                judge = J.BlindJudge(jx, judge_model=jx.model, exec_model=exec_model,
                                     require_different_family=cfg["judge"]["require_different_family"],
                                     swap_positions=cfg["judge"]["swap_positions"])
        except (ModelNotConfigured, J.JudgeError) as error:
            print(str(error), file=sys.stderr)
            return 2
    db = args.db or C.resolve_path(cfg, "credits_db")
    store = CreditStore(db)
    batch = args.batch or "b-" + _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S")
    print(json.dumps({"batch_id": batch, **R.ingest_pack(args.pack, store, cfg, judge=judge, batch_id=batch)}, ensure_ascii=False))
    return 0


def cmd_demote(args, cfg) -> int:
    db = args.db or C.resolve_path(cfg, "credits_db")
    if not Path(db).exists():
        print(json.dumps({"suggestions": [], "note": "信用库尚不存在"}, ensure_ascii=False))
        return 0
    store = CreditStore(db)
    print(json.dumps({"apply_enabled": cfg["demotion"]["apply_enabled"], "suggestions": demotion_candidates(store, cfg)},
                     ensure_ascii=False, indent=2))
    return 0


def cmd_rejudge(args, cfg) -> int:
    """旧对照重判：同一批已生成的回答，用旧裁判（或信用库里已记的结果）和量表裁判各判一次，比方向。

    只读信用库；调裁判模型（走 lib.llm_entry 后台优先级与每日护栏）。--max-tokens 到顶即停，已判的照样输出。"""
    from lib import utility_endpoints as E
    from lib import utility_judge as J
    from lib.utility_model import ChatExecutor
    import os
    import sqlite3
    packs = list(args.pack or [])
    if args.all:
        packs += sorted(p for p in C.resolve_path(cfg, "replay_dir").glob("*") if (p / "tasks").is_dir())
    if not packs:
        print("需要 --pack DIR 或 --all", file=sys.stderr)
        return 2
    ends = E.resolve(cfg, C.state_root(), os.environ)
    if ends["reason"]:
        print(json.dumps({"error": ends["reason"]}, ensure_ascii=False), file=sys.stderr)
        return 2
    used = {"tokens": 0}

    class _Counted:
        def __init__(self, inner):
            self.inner = inner

        def __call__(self, prompt):
            if used["tokens"] >= args.max_tokens:
                raise R.RejudgeStop("max_tokens")
            out = self.inner.complete(prompt)
            used["tokens"] += int(out.get("tokens") or 0)
            return out["text"]

    jx = ChatExecutor(ends["judge"]["base_url"], ends["judge"]["api_key"], ends["judge"]["model"],
                      caller="utility_rejudge", timeout=cfg["replay"]["request_timeout_s"])
    kw = dict(judge_model=ends["judge"]["model"], exec_model=ends["executor"]["model"],
              require_different_family=cfg["judge"]["require_different_family"], swap_positions=cfg["judge"]["swap_positions"])
    old_judge = J.BlindJudge(_Counted(jx), **kw)
    tie_band = float(args.tie_band if args.tie_band is not None else cfg["judge_scale_v2"]["tie_band"])
    new_judge = J.ScaleJudge(_Counted(jx), tie_band=tie_band, **kw)
    stored: dict = {}
    db = args.db or C.resolve_path(cfg, "credits_db")
    if Path(db).exists():
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        for table in ("pair_results", "debug_pair_results"):
            try:
                stored.update({r[0]: r[1] for r in conn.execute(f"SELECT task_id, outcome FROM {table} WHERE revoked_at IS NULL")})
            except sqlite3.Error:
                pass
        conn.close()
    out = R.rejudge_packs(packs, old_judge, new_judge, stored=stored, tie_band=tie_band, rejudge_old=args.rejudge_old)
    out["summary"]["tokens"] = used["tokens"]
    summary, rows = out["summary"], out["pairs"]
    text = json.dumps({"summary": summary, "pairs": rows}, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(text)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("plan")
    _common(p)
    p.add_argument("--write-pack", type=Path)
    r = sub.add_parser("run")
    _common(r)
    r.add_argument("--pack", type=Path, required=True)
    r.add_argument("--execute", action="store_true")
    r.add_argument("--max-tokens", type=int)
    i = sub.add_parser("ingest")
    _common(i)
    i.add_argument("--pack", type=Path, required=True)
    i.add_argument("--judge", action="store_true")
    i.add_argument("--batch")
    d = sub.add_parser("demote")
    _common(d)
    rj = sub.add_parser("rejudge")
    _common(rj)
    rj.add_argument("--pack", type=Path, action="append")
    rj.add_argument("--all", action="store_true", help="重判 replay_dir 下所有任务包")
    rj.add_argument("--out", type=Path)
    rj.add_argument("--max-tokens", type=int, default=200000)
    rj.add_argument("--tie-band", type=float)
    rj.add_argument("--rejudge-old", action="store_true", help="信用库里有旧结果也用旧裁判重判一次")
    args = ap.parse_args()
    cfg = C.load_config(args.config) if getattr(args, "config", None) else C.load_config()
    return {"plan": cmd_plan, "run": cmd_run, "ingest": cmd_ingest, "demote": cmd_demote, "rejudge": cmd_rejudge,
            None: cmd_plan}[args.cmd](
        args if args.cmd else ap.parse_args(["plan"]), cfg)


if __name__ == "__main__":
    sys.exit(main())
