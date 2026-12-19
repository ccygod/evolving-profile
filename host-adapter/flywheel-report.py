#!/usr/bin/env python3
"""飞轮只读体检（EP 7.0.0 工作流 J）：对真实数据一次算出 J1 J2 J3 J6 J9 J10 J12 J13 的现状。

  flywheel-report.py [--state-root ~/.evolving-profile] [--kb-root 主库路径] [--days 30] [--json] [--out 文件]

只读：知识库文件、状态目录、结果信号表（只读方式打开）都不写。输出 JSON（默认摘要，--json 全量）。
需要模型的部分（J6 的“跳步 / 理由错”、J7 注入体检、J5 换模型）这里只给计划和 token 预估，不调用。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import flywheel_backfill as bf  # noqa: E402
from lib import flywheel_card as fc  # noqa: E402
from lib import flywheel_data as fd  # noqa: E402
from lib import flywheel_discover as fdisc  # noqa: E402
from lib import flywheel_gate as fg  # noqa: E402
from lib import flywheel_graph as fgr  # noqa: E402
from lib import flywheel_modelswap as fms  # noqa: E402
from lib import flywheel_replay as frp  # noqa: E402
from lib.flywheel_common import fcfg, parse_time, read_jsonl  # noqa: E402


def _note_weight():
    from lib.knowledge_plane import note_weight  # 纯函数；导入本身不写状态目录
    return note_weight


def build_report(state_root: Path, kb_root: Path | None, days: int = 30, now: "dt.datetime | None" = None) -> dict:
    now = now or dt.datetime.now().astimezone()
    w = fd.load_world(state_root, kb_root)
    cfg = w["cfg"]
    root = w["root"]
    nw = _note_weight()
    items = fd.ledger_items(w, nw)
    live_ids = sorted(w["rules"])
    per_doc: dict[str, int] = {}
    for r in w["rules"].values():
        per_doc[r["doc"]] = per_doc.get(r["doc"], 0) + 1
    budget = int((cfg.get("write") or {}).get("rule_budget") or fcfg(cfg)["gate_rule_budget"])
    rep: dict = {"generated_at": now.isoformat(timespec="seconds"), "flags": fcfg(cfg),
                 "inventory": {"live_rules": len(live_ids), "per_doc": per_doc, "budget": budget,
                               "kinds": {k: sum(1 for i in items if i["kind"] == k) for k in ("domain_invariant", "model_workaround", "unlabeled")},
                               "ledger_entries": len(w["ledger"]), "ledger_not_live": sorted(set(w["ledger"]) - set(live_ids)),
                               "replay_cases": len(w["cases"]), "replay_rows": len(w["replay_rows"]),
                               "paired_rows": sum(1 for r in w["replay_rows"] if r.get("kind") == "paired"),
                               "notes": len(w["notes"]), "notes_unhandled": sum(1 for n in w["notes"] if n.get("id") not in w["handled"]),
                               "golden": len(w["golden"])}}
    # J1
    rep["j1_cards"] = {"coverage": fc.card_coverage(live_ids, w["ledger"]), "scoring": fc.compare_scoring(items),
                       "scoring_detail": [{**{k: i[k] for k in ("rule", "harmful", "helpful", "replay_verified", "replay_not_fixed")},
                                           "shadow": fc.shadow_score(i)["score"]} for i in items if i["harmful"] or i["replay_cases"]]}
    # J2
    founding = _founding_commits(root, w["docs"])
    props = []
    verdicts = fd.replay_verdicts(w["replay_rows"])
    notes = [dict(n) for n in w["notes"]]
    for rid, r in sorted(w["rules"].items()):
        props.append(bf.proposal_for(rid, r["text"], r["doc"], root, w["ledger"], w["cases"], notes, verdicts, founding))
    rep["j2_backfill"] = {**bf.backfill_summary(props), "dry_run_model": bf.fill_with_model(props)}
    rep["_proposals"] = props  # flywheel-backfill.py 用；摘要输出时去掉
    # J3
    case_kinds = [c.get("kind") or "origin" for c in w["cases"]]
    judge_cases = sum(1 for c in w["cases"] if (c.get("check") or {}).get("type") == "judge")
    rep["j3_replay"] = {"cases": len(w["cases"]), "origin": case_kinds.count("origin"), "task": case_kinds.count("task"),
                        "judge_cases": judge_cases, "paired_results": sum(1 for r in w["replay_rows"] if r.get("kind") == "paired"),
                        "nightly_estimate_all_cases": frp.estimate_nightly_tokens(case_kinds.count("origin"), case_kinds.count("task"), judge_cases),
                        "nightly_estimate_origin_paired_as_task": frp.estimate_nightly_tokens(0, len(w["cases"]), judge_cases)}
    # J9
    rule_docs = {rid: r["kb_id"] for rid, r in w["rules"].items()}
    log = {}
    patch_log = []
    flips, reverts = [], []
    for kid, d in w["docs"].items():
        hist = fg.git_patch_history(root, d["rel"])
        log[kid] = hist["commits"]
        reverts += [{"doc": kid, "commit": c["commit"], "at": c["at"]} for c in hist["commits"] if c["subject"].startswith("Revert")]
        for c in hist["commits"]:
            if c["subject"].startswith(("kb(review)", "kb(propose)")) and "ledger" not in c["subject"]:
                patch_log.append({"domain": kid, "at": c["at"], "commit": c["commit"]})
        for f_ in fg.detect_flip_flops(hist["versions"]):
            flips.append({**f_, "doc": kid})
    last_patch = {}
    for p in patch_log:
        last_patch[p["domain"]] = max(last_patch.get(p["domain"], ""), p["at"])
    rep["j9_batch"] = {"batch": fg.batch_status(w["notes"], rule_docs, nw, cfg, w["handled"], last_patch, now),
                       "structural_review": fg.structural_review(patch_log, cfg, now), "flip_flops": flips, "reverted_commits": reverts,
                       "patch_commits_per_doc": {k: sum(1 for p in patch_log if p["domain"] == k) for k in w["docs"]}}
    # J10
    graph_rules = {rid: {"doc": r["doc"], "text": r["text"]} for rid, r in w["rules"].items()}
    graph = fgr.build_graph(graph_rules, w["cases"], w["golden"])
    rep["j10_graph"] = fgr.graph_stats(graph)
    # J12 / J13
    rep["j12_sunset"] = fc.sunset_report(w["ledger"], live_ids, cfg, now, rule_texts={k: v.get("text", "") for k, v in w["rules"].items()})
    rep["j13_resident"] = fc.resident_control_report(items, w["ledger"])
    # J6
    sig_db = Path(state_root) / "eval" / "outcome-signals" / "signals.sqlite"
    ingress = read_jsonl(Path(state_root) / "audit" / "prompt-ingress.jsonl", 100000)
    since = (now - dt.timedelta(days=days)).isoformat()
    if sig_db.exists():
        conn = fdisc.open_signals_ro(sig_db)
        rep["j6_discover"] = {"enabled": fcfg(cfg)["discover_enabled"], "window_days": days,
                              **fdisc.discover_summary([r for r in ingress if (parse_time(r.get("at")) or now) >= now - dt.timedelta(days=days)], conn,
                                                       fcfg(cfg)["discover_reask_hours"], since),
                              "all_time": fdisc.discover_summary(ingress, conn, fcfg(cfg)["discover_reask_hours"], ""),
                              "model_probe": fdisc.model_probe(fdisc.model_candidates(conn, since))}
        conn.close()
    # J5 / J8 / J11 计划
    workaround = [i["rule"] for i in items if i["kind"] == "model_workaround"]
    rep["j5_plan"] = fms.plan("<new-model>", workaround, len(w["golden"]) + len(w["cases"]), sum(1 for r in workaround if w["ledger"].get(r, {}).get("origin_case")))
    rep["j8_judge_demo"] = {"claude_executor_judge_check": fms.pick_judge("claude-sonnet-5-5", {"type": "judge"}, cfg, now),
                            "deterministic_check": fms.pick_judge("claude-sonnet-5-5", {"type": "read"}, cfg, now)}
    rep["j11"] = fms.j11_switches(cfg)
    return rep


def _founding_commits(root: Path, docs: dict) -> set[str]:
    """随文档整体迁移引入条目的提交（提交说明含“迁移”）：这些提交引入的条目没有失败案例。"""
    out = set()
    for d in docs.values():
        for c in fg.git_patch_history(root, d["rel"], 200)["commits"]:
            if "迁移" in c["subject"]:
                out.add(c["commit"])
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state-root", default=os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or str(Path.home() / ".evolving-profile"))
    ap.add_argument("--kb-root")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--json", action="store_true", help="输出全量（含逐条回填提案）")
    ap.add_argument("--out")
    args = ap.parse_args(argv)
    rep = build_report(Path(args.state_root), Path(args.kb_root) if args.kb_root else None, args.days)
    if not args.json:
        rep.pop("_proposals", None)
    text = json.dumps(rep, ensure_ascii=False, indent=1, default=str)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
