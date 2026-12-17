#!/usr/bin/env python3
"""J2 存量规则回填提案：给现行元认知条目补类别、理由、起源案例（只出提案，不写任何知识库文件）。

  flywheel-backfill.py [--state-root ~/.evolving-profile] [--kb-root 路径] [--out 提案.md] [--json 提案.json]
                       [--model-fill]  [--execute]

默认 dry-run：确定性推得出的先推；需要模型判定的只报调用数与 token 预估。
--model-fill 才会组装模型调用；真实调用还要再加 --execute（走 llm_entry.call_model，模型配置在 flywheel.backfill_model）。
输出路径不许落在知识库目录里（本脚本从不写知识库）。批准后的写入走 kb_ledger / ledger_label，一条一提交，不在这里做。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import flywheel_backfill as bf  # noqa: E402
from lib import flywheel_data as fd  # noqa: E402
from lib import flywheel_gate as fg  # noqa: E402


def build(state_root: Path, kb_root: Path | None) -> tuple[list[dict], dict]:
    w = fd.load_world(state_root, kb_root)
    founding = set()
    for d in w["docs"].values():
        founding |= {c["commit"] for c in fg.git_patch_history(w["root"], d["rel"], 200)["commits"] if "迁移" in c["subject"]}
    verdicts = fd.replay_verdicts(w["replay_rows"])
    props = [bf.proposal_for(rid, r["text"], r["doc"], w["root"], w["ledger"], w["cases"], w["notes"], verdicts, founding)
             for rid, r in sorted(w["rules"].items())]
    return props, w


def render_markdown(props: list[dict], summary: dict, model_plan: dict) -> str:
    L = ["# M5 规则回填提案（dry-run，未写入任何知识库文件）", "",
         f"现行条目 {summary['rules']} 条；台账里已可追溯（类别 + 起源案例）{summary['already_traceable']} 条。", "",
         "## 汇总", "",
         f"- 起源来源：{json.dumps(summary['origin_by_kind'], ensure_ascii=False)}",
         f"- 类别沿用台账 {summary['kind_kept']} 条；需要定类别：{', '.join(summary['kind_needs_decision']) or '无'}",
         f"- 确定性回填后可追溯（有 note 或回放案例）：{summary['traceable_after']} 条；另有创立条款（无失败案例）{summary['origin_by_kind']['founding']} 条",
         f"- 理由字段确定性补齐的条数：{summary['reason_complete_after_deterministic']}；其余需要模型（dry-run 预估 {model_plan.get('would_call')} 次调用、约 {model_plan.get('est_tokens')} token）",
         "", "## 逐条提案", "",
         "| 条目 | 文档 | 类别（来源） | 起源 | 现象（确定性可得） | 需模型 |", "|---|---|---|---|---|---|"]
    for p in props:
        k = p["kind"]
        o = p["origin"]
        phen = (p["reason"].get("phenomenon") or "").replace("|", "／").replace("\n", " ")[:60]
        L.append(f"| {p['rule']} | {Path(p['doc']).name[:14]} | {k['kind']}（{k['source']}{'/' + k['confidence'] if k.get('confidence') not in ('kept', 'model') else ''}） "
                 f"| {o['kind']} {o.get('ref') or ''} | {phen} | {'是' if p['needs_model'] else '否'} |")
    L += ["", "## 拟写入的台账字段（供批准后逐条走 ledger_label，一条一提交）", "", "```json"]
    patch = {}
    for p in props:
        e: dict = {}
        if p["kind"]["source"] != "已在台账":
            e["kind"] = p["kind"]["kind"]
        if p["origin_field"] and not p["current"].get("origin_case"):
            e["origin_case"] = p["origin_field"]
        reason = {k: v for k, v in p["reason"].items() if v}
        if reason:
            e["reason"] = reason
        if e:
            patch[p["rule"]] = e
    L += [json.dumps(patch, ensure_ascii=False, indent=1), "```", ""]
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state-root", default=os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or str(Path.home() / ".evolving-profile"))
    ap.add_argument("--kb-root")
    ap.add_argument("--out")
    ap.add_argument("--json")
    ap.add_argument("--model-fill", action="store_true", help="对 needs_model 的条目组装模型调用（仍是 dry-run，除非加 --execute）")
    ap.add_argument("--execute", action="store_true", help="真的调用模型（走统一入口，受预算管控）；需要 flywheel.backfill_model 已配置")
    args = ap.parse_args(argv)
    props, w = build(Path(args.state_root), Path(args.kb_root) if args.kb_root else None)
    caller = bf.default_model_caller(w["cfg"]) if (args.model_fill and args.execute) else None
    model_plan = bf.fill_with_model(props, caller)
    summary = bf.backfill_summary(props)
    for target in (args.out, args.json):
        if target and str(Path(target).resolve()).startswith(str(Path(w["root"]).resolve()) + os.sep):
            raise SystemExit("拒绝：输出路径在知识库目录里；本脚本从不写知识库")
    if args.out:
        Path(args.out).write_text(render_markdown(props, summary, model_plan), encoding="utf-8")
    if args.json:
        Path(args.json).write_text(json.dumps({"summary": summary, "proposals": props, "model": model_plan}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"summary": summary, "model": {k: v for k, v in model_plan.items() if k != "rules"}}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
