#!/usr/bin/env python3
"""机制级登记命令行（EP 7.0 J14/J12）。

  mechanism-registry.py list [--json] [--kind model_workaround]   全部登记机制：开关、默认开启档、复验与到期
  mechanism-registry.py check [--json] [--today YYYY-MM-DD]       找三类问题：代码里有开关但没登记 / 登记了但开关不存在 / 已过到期日未复验
                                                                  （另报位置失效、无开关提示）；有问题时退出码 1
  mechanism-registry.py sunset [--write]                          model_workaround 到期未续验 -> 休眠建议；auto_dormant 默认关，只出清单
  mechanism-registry.py renew <id> --basis 说明                   记录一次续验（写状态目录，不改登记表）
  mechanism-registry.py export-delivery                           输出 recall-policy.json delivery.mechanisms 同形状的字典

只读登记表与源码；状态写 <状态根>/mechanisms/。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import mechanism_registry as mr  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--registry")
    ap.add_argument("--state-root")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--json", action="store_true")
    ls.add_argument("--kind")
    ck = sub.add_parser("check")
    ck.add_argument("--json", action="store_true")
    ck.add_argument("--today")
    sn = sub.add_parser("sunset")
    sn.add_argument("--write", action="store_true")
    sn.add_argument("--today")
    sn.add_argument("--with-passive-stats", action="store_true", help="读结果信号表与回执轨迹做续验对照（只读）")
    rn = sub.add_parser("renew")
    rn.add_argument("id")
    rn.add_argument("--basis", required=True)
    sub.add_parser("export-delivery")
    args = ap.parse_args(argv)
    reg = mr.load_registry(args.registry)

    if args.cmd == "list":
        rows = [r for r in mr.list_rows(reg, root=args.state_root) if not args.kind or r["kind"] == args.kind]
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for r in rows:
                flag = "休眠" if r["dormant"] else ("到期" if r["expired"] else "")
                print(f"{r['id']:36} {r['kind']:17} 开关={r['switch']:6} 档={','.join(r['default_on_tiers']) or '-':20} 复验={r['last_verified']} 到期={r['expires'] or '-'} {flag}")
        return 0
    if args.cmd == "check":
        result = mr.check(reg, root=args.state_root, today=args.today)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"登记机制 {result['mechanisms']} 个；问题计数 {result['counts']}")
            for kind, items in result["problems"].items():
                for it in items:
                    print(f"[{kind}] {json.dumps(it, ensure_ascii=False)}")
            for it in result["info"]["no_switch"]:
                print(f"[提示·无开关] {it['id']} 计划：{it.get('planned') or it.get('note')}")
        return 0 if result["ok"] else 1
    if args.cmd == "sunset":
        passive = None
        if args.with_passive_stats:
            from lib import model_tiers as mt
            passive = mt.passive_stats(args.state_root)
        print(json.dumps(mr.sunset_report(reg, today=args.today, root=args.state_root, passive=passive, write=args.write), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "renew":
        print(json.dumps(mr.renew(args.id, basis=args.basis, root=args.state_root, registry=reg), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "export-delivery":
        print(json.dumps(mr.export_delivery_mechanisms(reg), ensure_ascii=False, indent=2))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
