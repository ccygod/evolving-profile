#!/usr/bin/env python3
"""知识库自动复盘命令行（lib/kb_auto_reflect.py）。

  kb-auto-reflect.py run --dry-run [--trigger manual]     走完起草与异家族互审，打印将要提交的补丁，不写知识库、不写状态
  kb-auto-reflect.py run [--force] [--trigger manual]     正式运行：互审通过且过闸门的补丁直接生效（--force 跳过门槛与间隔，仍受开关、锁与 token 上限约束）
  kb-auto-reflect.py due                                  现在该不该自动复盘、为什么（只读）
  kb-auto-reflect.py status                               最近的自动复盘记录与可撤销的修订（只读）
  kb-auto-reflect.py models                               起草与互审会用到的模型（不显示密钥，不调模型）

平时不需要手动运行：inbox_autoapply 在检索、控制台轮询与每晚刷新时会检查门槛，到点自动在后台起本脚本。
--state-root 指向状态目录（默认 EVOLVING_PROFILE_STATE_ROOT 或 ~/.evolving-profile）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(state_root: str | None):
    if state_root:
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(Path(state_root).expanduser())
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    sys.path.insert(0, str(HERE))
    from lib import kb_auto_reflect as ar  # noqa: E402
    from lib import knowledge_plane as kp  # noqa: E402
    return kp, ar


def _print_dry(res: dict) -> None:
    print(f"运行 {res['id']}（dry-run）：{res['status']} {res.get('reason') or ''}")
    print(f"信号 {len(res.get('signals') or [])} 条；起草 {(res.get('drafter') or {}).get('model')}；互审 {(res.get('reviewer') or {}).get('model')}；"
          f"{(res.get('pairing') or {}).get('label', '')}；token {res['tokens']}")
    for b in res.get("batches") or []:
        print(f"\n== {b.get('target_kb_id')} {b.get('title')} [{b.get('status')}] {b.get('summary') or ''}")
        if b.get("reason"):
            print(f"   原因：{b['reason']}")
        if b.get("review"):
            print(f"   互审：{b['review']['verdict']} — {b['review']['reason']}")
        if b.get("checks"):
            print(f"   闸门：{json.dumps(b['checks'], ensure_ascii=False)}")
        print(f"   依据：{', '.join(b.get('sources') or [])}")
        if not b.get("diff") and (b.get("edits") or b.get("ops")):
            print(f"   起草原文：{json.dumps(b.get('edits') or b.get('ops'), ensure_ascii=False)[:1200]}")
        for e in b.get("diff") or []:
            print(f"   [{e['id']} {e['change']}]\n     前：{(e.get('before') or '—')[:400]}\n     后：{(e.get('after') or '—')[:400]}")
    labels = {"revised": "据此修订", "closed": "关闭", "deferred": "暂缓", "open": "仍未处理（互审不同意）"}
    if res.get("dispositions"):
        print("\n== 每条信号的终局")
        for d in res["dispositions"]:
            extra = f"（起草原判 {d.get('proposed')}）" if d.get("outcome") == "open" else ""
            print(f" - {d.get('note')} {labels.get(d.get('outcome'), d.get('outcome'))}{extra} {d.get('diagnosis') or ''}：{(d.get('reason') or '')[:300]}")
            if d.get("covered_by"):
                print(f"     已覆盖：{d['covered_by'].get('kb_id')}「{d['covered_by'].get('quote')}」")
            if d.get("review"):
                print(f"     互审：{d['review'].get('verdict')} — {d['review'].get('reason')}")
    if res.get("errors"):
        print("\n调用失败记录：" + "；".join(res["errors"]))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state-root")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--force", action="store_true")
    r.add_argument("--trigger", default="manual")
    r.add_argument("--json", action="store_true")
    sub.add_parser("due")
    sub.add_parser("status")
    sub.add_parser("models")
    args = ap.parse_args(argv)
    kp, ar = _load(args.state_root)
    if args.cmd == "run":
        res = ar.run(kp, trigger=args.trigger, dry_run=args.dry_run, force=args.force)
        if args.dry_run and not args.json:
            _print_dry(res)
        print(json.dumps({k: res.get(k) for k in ("id", "status", "reason", "tokens")}, ensure_ascii=False))
        if args.json:
            print(json.dumps(res, ensure_ascii=False, default=str))
        return 1 if res.get("status") == "failed" else 0
    if args.cmd == "due":
        print(json.dumps(ar.due(kp), ensure_ascii=False))
        return 0
    if args.cmd == "status":
        print(json.dumps(ar.status_summary(kp), ensure_ascii=False, indent=2, default=str))
        return 0
    cands = ar.model_candidates(kp, ar.acfg(kp))
    order = ar.drafter_order(cands)
    out = {"candidates": [ar.public(c) for c in cands]}
    if order:
        rv = ar.reviewer_order(cands, order[0])
        out["drafter"] = ar.public(order[0])
        out["reviewer"] = ar.public(rv[0]) if rv else None
        out["pairing"] = ar.pairing(order[0], rv[0]) if rv else None
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
