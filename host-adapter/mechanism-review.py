#!/usr/bin/env python3
"""机制退役：夜间对比、汇总裁决、退役与撤销。

  mechanism-review.py tick                       夜间任务入口（v6 守护进程每 10 分钟调用；窗口外或今晚跑过立即返回 idle）
  mechanism-review.py report [--days 30] [--json] 每个 crutch 的触发数、改变输出比例、按档分布与状态
  mechanism-review.py dry-run [--scan 50]        只渲染不调模型、不写库：看各机制在多少轮里真会产生差异
  mechanism-review.py retire <id> --reason 说明   手动退役（只对 strong 档；wall/fuse 一律拒绝）
  mechanism-review.py restore <id> [--reason 说明] 撤销退役，下一轮钩子起恢复原行为
  mechanism-review.py restore --all              全部撤销
  mechanism-review.py changes                    变更记录

也可经 ep-cli：ep mechanisms report / retire / restore …
开关：EP_MECHANISM_ABLATION=0 停测量；EP_MECHANISM_AUTO_RETIRE=0 只给建议；EP_MECHANISM_RETIRE=0 已退役的立即全部不生效。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
COMMANDS = ("tick", "report", "dry-run", "retire", "restore", "changes")


def _print(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _table(out: dict) -> None:
    print(f"近 {out['days']} 天（触发日志实际覆盖 {out['observed_days']} 天）：" + "，".join(f"{k} {v}" for k, v in sorted(out["counts"].items(), key=lambda kv: -kv[1])))
    order = {s: i for i, s in enumerate(("retired", "retire_ready", "effective", "no_effect", "insufficient", "never_fired", "not_wired"))}
    for r in sorted(out["rows"], key=lambda r: (order.get(r["status"], 9), -r["fires"], r["id"])):
        rate = "-" if r["changed_rate"] is None else f"{r['changed_rate']:.0%}"
        tiers = ",".join(f"{k}:{v}" for k, v in sorted(r["tiers"].items())) or "-"
        ab = r["ablation"]
        extra = f" 对比 {ab['pairs']} 对有差异/{ab['identical']} 轮相同，均值 {ab['mean_delta']}" if ab and (ab["pairs"] or ab["identical"]) else ""
        why = f"（{r['why_not_wired']}）" if r["status"] == "not_wired" and r["why_not_wired"] else ""
        print(f"  {r['status_text']:<14} {r['id']:<38} 触发 {r['fires']:<6} 改变 {rate:<5} 档 {tiers}{extra}{why}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state-root")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tick")
    rp = sub.add_parser("report")
    rp.add_argument("--days", type=int, default=30)
    rp.add_argument("--json", action="store_true")
    dr = sub.add_parser("dry-run")
    dr.add_argument("--scan", type=int, default=50)
    rt = sub.add_parser("retire")
    rt.add_argument("id")
    rt.add_argument("--reason", required=True)
    rs = sub.add_parser("restore")
    rs.add_argument("id", nargs="?")
    rs.add_argument("--all", action="store_true")
    rs.add_argument("--reason", default="手动撤销")
    sub.add_parser("changes")
    args = ap.parse_args(argv)
    if args.state_root:
        os.environ["EVOLVING_PROFILE_STATE_ROOT"] = str(Path(args.state_root).expanduser())
    for path in (str(HERE.parent / "guidance"), str(HERE)):
        if path not in sys.path:
            sys.path.insert(0, path)
    try:  # 两臂里其余开关要与线上钩子一致
        from lib.ep_switch_file import apply_once
        apply_once()
    except Exception:  # noqa: BLE001
        pass
    from lib import mechanism_ablation as A
    from lib import mechanism_retire as MR

    if args.cmd == "tick":
        # 渲染会走到真实的钩子函数，那不是真实流量，不能记进触发日志
        os.environ["EVOLVING_PROFILE_MECHANISM_FIRE_LOG"] = "0"
        print(json.dumps(A.tick(log=lambda m: print(m, file=sys.stderr)), ensure_ascii=False))
        return 0
    if args.cmd == "report":
        out = A.report(days=args.days)
        _print(out) if args.json else _table(out)
        return 0
    if args.cmd == "changes":
        _print(MR.changes())
        return 0
    if args.cmd == "dry-run":
        import datetime as dt
        import tempfile
        os.environ["EVOLVING_PROFILE_MECHANISM_FIRE_LOG"] = "0"
        root = Path(A.C.state_root())
        with tempfile.TemporaryDirectory() as folder:
            store = A.PairStore(Path(folder) / "dry.sqlite")
            out = A.collect(A.measurable(A.registry_index()), A.load_cases(root, since=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)),
                            store, root=root, fetch=A.api_fetcher(), max_pairs=10 ** 6, max_scan=args.scan, dry_run=True)
            store.close()
        out.pop("tasks")
        _print(out)
        return 0
    if args.cmd == "retire":
        try:
            _print(MR.retire(A.registry_index().get(args.id), reason=args.reason))
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 2
        return 0
    ids = sorted(MR.load()) if args.all else [args.id] if args.id else []
    if not ids and not args.all:
        ap.error("restore 需要机制 id 或 --all")
    done = [i for i in ids if MR.restore(i, reason=args.reason)]
    print("已恢复：" + ("、".join(done) or "无（没有处于退役状态的）"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
