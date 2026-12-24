#!/usr/bin/env python3
"""机制级登记命令行（EP 7.0 J14/J12）。

  mechanism-registry.py list [--json] [--kind model_workaround]   全部登记机制：开关、默认开启档、复验与到期
  mechanism-registry.py check [--json] [--today YYYY-MM-DD]       找三类问题：代码里有开关但没登记 / 登记了但开关不存在 / 已过到期日未复验
                                                                  （另报位置失效、无开关提示）；有问题时退出码 1
  mechanism-registry.py sunset [--write]                          model_workaround 到期未续验 -> 休眠建议；auto_dormant 默认关，只出清单
  mechanism-registry.py renew <id> --basis 说明                   记录一次续验（写状态目录，不改登记表）
  mechanism-registry.py export-delivery                           输出 recall-policy.json delivery.mechanisms 同形状的字典
  mechanism-registry.py classes [--json] [--rules] [--kb-root DIR] 三分类汇总（wall/fuse/crutch 数量、每类清单、默认归类）；
                                                                  --rules 另读主库元认知文档的常驻规则只读分类（不改知识库）
  mechanism-registry.py fires [--days 30] [--json]                触发日志汇总：近 N 天每项触发次数，及从未触发的登记项
  mechanism-registry.py report | retire | restore | changes | dry-run   机制退役（见 mechanism-review.py）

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


def _rule_classes(args) -> dict:
    """主库元认知文档的现行条目（常驻规则）只读分类；台账里有 class 字段的优先用。"""
    import os
    from lib import flywheel_data as fd
    from lib import mechanism_class as mc
    state_root = Path(args.state_root or os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
    try:
        kb = Path(args.kb_root) if args.kb_root else fd.kb_root_from_config(state_root)
        docs = fd.load_rule_docs(kb, cfg=fd._read_cfg(state_root))
    except (OSError, ValueError) as error:
        return {"error": str(error)}
    rules = {}
    for d in docs.values():
        for rid, text in d["rules"].items():
            rules.setdefault(rid, text)
    out = mc.rule_classes(rules, fd.load_ledger(kb))
    out["docs"] = sorted(d["rel"] for d in docs.values())
    return out


REVIEW = ("report", "retire", "restore", "changes", "dry-run")  # 退役相关的子命令在 mechanism-review.py


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in REVIEW:
        import runpy
        return runpy.run_path(str(HERE / "mechanism-review.py"))["main"](argv)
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
    cl = sub.add_parser("classes")
    cl.add_argument("--json", action="store_true")
    cl.add_argument("--rules", action="store_true", help="同时对主库元认知文档的常驻规则做只读分类")
    cl.add_argument("--kb-root", help="主库路径（缺省按状态根的知识平面配置解析）")
    fi = sub.add_parser("fires")
    fi.add_argument("--days", type=int, default=30)
    fi.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    reg = mr.load_registry(args.registry)

    if args.cmd == "list":
        rows = [r for r in mr.list_rows(reg, root=args.state_root) if not args.kind or r["kind"] == args.kind]
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for r in rows:
                flag = "休眠" if r["dormant"] else ("到期" if r["expired"] else "")
                print(f"{r['id']:36} {r['kind']:17} {str(r.get('class') or '-'):6} 开关={r['switch']:6} 档={','.join(r['default_on_tiers']) or '-':20} 复验={r['last_verified']} 到期={r['expires'] or '-'} {flag}")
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
    if args.cmd == "classes":
        from lib import mechanism_class as mc
        out = {"mechanisms": mc.mechanism_classes(reg)}
        if args.rules:
            out["rules"] = _rule_classes(args)
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            for part, data in out.items():
                if "error" in data:
                    print(f"[{part}] 读取失败：{data['error']}")
                    continue
                print(f"[{part}] 共 {data['total']} 项：" + "，".join(f"{k} {v}" for k, v in data["counts"].items())
                      + f"；默认归类（待复核）{data['default_count']} 项")
                for cls, ids in data["by_class"].items():
                    print(f"  {cls}: {', '.join(ids)}")
        return 0
    if args.cmd == "fires":
        from lib import mechanism_fires as mf
        out = mf.summarize(args.days, registry_ids=[m["id"] for m in reg["mechanisms"]], extra_rows=mf.receipt_rows(args.days))
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(f"近 {out['days']} 天触发 {out['total']} 次")
            for mid, row in out["by_id"].items():
                tiers = ",".join(f"{t}:{c['fires']}" for t, c in sorted(row["tiers"].items()))
                print(f"  {mid:40} {row['fires']:6} 次（改变输出 {row['changed']}，未改变 {row['unchanged']}，未知 {row['unknown']}；档 {tiers}）")
            print(f"从未触发的登记项 {len(out['never_fired'])} 个：{', '.join(out['never_fired'])}")
        return 0
    if args.cmd == "export-delivery":
        print(json.dumps(mr.export_delivery_mechanisms(reg), ensure_ascii=False, indent=2))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
