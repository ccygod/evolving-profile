#!/usr/bin/env python3
"""记忆侧评测（EP 7.0 M1）：一条命令对黄金题跑 EP 的真实读路径，同时跑朴素基线，按组报分。

  memory-eval.py validate [--bank 路径或附加题库名]            只校验题库（--bank inventory-v1 读 <状态根>/eval/memory-golden/inventory-v1.jsonl）
  memory-eval.py run [--limit N] [--group dev,anchor] [--ids a,b] [--dry-run] [--no-baseline] [--label 名]
  memory-eval.py compare A B                                 两次结果的配对比较（A 旧 B 新），三态裁决
  memory-eval.py noise [--limit N] ...                       同一版本连跑两次估噪声底
  memory-eval.py stats A B [--cluster-by session|origin_ref|none]   配对统计：精确 McNemar、聚类 Wilson、配对差值区间
  memory-eval.py clusters [--group holdout] [--cluster-by origin_ref]  题目是否扎堆出自少数会话（只出比例）
  memory-eval.py run --group sealed [--label 名]               封印组（WP-814）：只出聚合数字，记暴露账本
  memory-eval.py sealed status                               封印组本批题数、已用次数、剩余次数（只读）

封印组（WP-814）：题目在 <状态根>/eval/memory-golden/sealed-v1.jsonl（--bank 可改），不进主题库，
默认不跑；--group sealed 不能与其他组混跑。终端、结果文件、compare、stats 都只出聚合数字，不出题号、题面、
出处与错因；逐题结果另存 results/sealed/<时间戳>.rows.json，只供统计函数读取。每跑一次记一行
sealed-ledger.jsonl；用满上限（缺省 12 次，EP_EVAL_SEALED_LIMIT 可改）提示换批，超过仍可跑但标“已过期批次”。

等价出处与要点（WP-804）：题库同目录若有 golden-equivalents.jsonl（或 --equivalents 路径 / 环境变量 EP_EVAL_EQUIVALENTS），
按其中登记的等价出处与要点判分；--equivalents off 关闭。文件不在时评测与之前完全一致。

题库默认 <状态根>/eval/memory-golden/golden.jsonl，结果落 <状态根>/eval/memory-golden/results/<时间戳>.json，
并追加一行摘要到 results.jsonl。进程带 EP_SYNTHETIC_TYPE=eval；读路径的临时工作区放系统临时目录，评测完删除。
不调用任何模型（judge 题只标 needs_judge）；读路径里 API 自身若有模型调用，计在 API 的用量里。
退出码：run 结论 blocked 时为 2；compare 裁决 fail 时为 2；题库有不合格题时 validate 为 1。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from lib import memory_eval as me  # noqa: E402
from lib import sealed_eval as se  # noqa: E402


def _split(value):
    return [v.strip() for v in value.split(",") if v.strip()] if value else None


def _load(args):
    bank = me.resolve_bank(args.bank)
    if not bank.is_file():
        print(f"题库不存在：{bank}", file=sys.stderr)
        raise SystemExit(1)
    questions, problems = me.load_bank(bank)
    return bank, questions, problems


def _report_problems(problems):
    for p in problems:
        print(f"  第 {p['line']} 行 {p['id'] or '(无 id)'}：{'、'.join(p['errors'])}")


def _print_summary(result):
    s = result["summary"]
    m = s["matrix"]
    print(f"结论：{s['conclusion']}  题数 {len(result['questions'])}  用时 {result['meta']['seconds']}s  结果文件 {result.get('file', '(未写入)')}")
    if s.get("silent_tools"):
        print(f"  整类没有一题通过：{'、'.join(s['silent_tools'])}（工具坏了，或这批题的出处已失效；总分看不出来）")
    if s["anchors_failed"]:
        print(f"  锚点题未过（阻断）：{', '.join(s['anchors_failed'])}")
    if s["trap_alarms"]:
        print(f"  陷阱题被'答对'（告警）：{', '.join(s['trap_alarms'])}")
    inv = m.get("inventory")
    if inv:
        print(f"  盘点题 {inv['questions']} 道：命中 {inv['items_hit']}/{inv['items_expected']} 项，漏项率 {inv['miss_rate']}，"
              f"完全不漏 {inv['full_recall_questions']}/{inv['questions']}；耗时 p50/p90 {inv['latency_ms']['p50']}/{inv['latency_ms']['p90']} ms")
        print("    逐题 命中/应有：" + "  ".join(f"{p['id']} {p['hit']}/{p['expected']}" for p in inv["per_question"]))
    sr = m.get("state_reversal")
    if sr:
        print(f"  状态反转 {sr['questions']} 题：答旧值（任一候选）{sr['answered_old_any']}，前 5 名口径 {sr['answered_old_top5']}")
    v2 = (m.get("hit_rate_v2") or {}).get("by_group") or {}
    for g, r in m["hit_rate"]["by_group"].items():
        n2 = v2.get(g) or {}
        print(f"  [{g}] {r['pass']}/{r['scored']} = {r['rate']}  95%区间 {r['ci95']}  待模型裁判 {r['needs_judge']}"
              f"  新口径 {n2.get('pass')}/{n2.get('scored')}")
    capped = m.get("rewrite_over_daily_cap") or []
    if capped:
        print(f"  ⚠ 查询改写当日次数已用完，{len(capped)} 题没走改写（结果偏低，不宜与其他轮直接比较）：{', '.join(capped[:20])}")
    if m.get("hit_via_derived"):
        print(f"  经衍生记忆命中 {m['hit_via_derived']['count']} 题")
    b = s["baseline"]
    if b["paired"]:
        print(f"  系统 vs 朴素基线：系统 {b['system_rate']}  基线 {b['baseline_rate']}  净值 {b['net']:+d}"
              f"（系统独对 {len(b['system_only'])}，基线独对 {len(b['baseline_only'])}）裁决 {b['verdict']}")
    rp = s["repeats"]
    print(f"  补跑 {rp['repeated_questions']} 题；稳定修复 {rp['stable_fix']}、稳定回归 {rp['stable_regression']}、"
          f"不稳定 {rp['unstable']}；噪声底 {(rp['noise_floor'] or {}).get('rate', '未测')}")
    pts = s.get("points")
    if pts:
        o = pts["overall"]
        print(f"  旧口径（二值）{o['binary_pass']}/{o['scored']}（只认题库原出处 {o['binary_pass_strict']}）；"
              f"新口径平均要点召回 {o['mean_point_recall']}；带要点 {pts['questions_with_points']} 题，带等价出处 {pts['questions_with_equivalents']} 题")
        if pts["via_equivalent"]:
            print(f"  靠等价出处判对（审计）：{', '.join(pts['via_equivalent'])}")
    if s["vs_previous"]:
        print(f"  与上一次相比：{s['vs_previous']['decision']}（修好 {s['vs_previous']['b_fixed']}，改坏 {s['vs_previous']['c_broken']}）")
    print(f"  延迟 p50/p95 {m['latency_ms']['p50']}/{m['latency_ms']['p95']} ms；返回体积 p50 {m['payload_chars']['p50']} 字符"
          f"（约 {m['payload_tokens_est']['p50']} token）；读路径出错 {m['errors']} 题")


def _sealed_status(args):
    st = se.status(se.bank_path(args.bank), se.ledger_path())
    if args.json:
        print(json.dumps(st, ensure_ascii=False, indent=1))
        return 0
    size = f"{st['questions']} 题" if st["bank_exists"] else "题库文件不存在"
    print(f"封印批次 {st['batch']}：{size}（可答 {st['answerable']}，库里没有 {st['absent']}）；"
          f"已用 {st['used']} 次，上限 {st['limit']}，剩余 {st['remaining']} 次")
    if st["expired"]:
        print(f"!!! 已过期批次：{se.RETIRE_MESSAGE}")
    elif st["retire_due"]:
        print(f"!!! {se.RETIRE_MESSAGE}")
    return 0


def _load_any(ref, results_dir):
    """compare / stats 的结果文件：先找结果目录，再找封印组子目录。"""
    path = Path(ref)
    if not path.is_file():
        name = ref if ref.endswith(".json") else ref + ".json"
        for d in (results_dir, se.results_dir(results_dir)):
            if (d / name).is_file():
                path = d / name
                break
    return json.loads(path.read_text(encoding="utf-8"))


def _count_only(line):
    """封印组进度只打 [i/n]，不打题号与对错。"""
    head = str(line).split("]", 1)[0]
    print(head + "]" if head.startswith("[") else "…", file=sys.stderr)


def _notify(title, message):
    """本机通知（与每日健康检查同一做法）；没有 osascript 时静默跳过。"""
    import shutil
    import subprocess
    if not shutil.which("osascript"):
        return
    esc = lambda s: s.replace("\\", " ").replace('"', "'")[:230]  # noqa: E731
    subprocess.run(["osascript", "-e", f'display notification "{esc(message)}" with title "{esc(title)}"'],
                   capture_output=True, timeout=15)


def _run_sealed(args, results_dir, *, make_env=None, notify=_notify):
    groups = _split(args.group)
    if set(groups) != {se.SEALED_GROUP}:
        print("--group sealed 不能与其他组混跑", file=sys.stderr)
        return 1
    if args.cmd == "noise" or args.ids or args.limit:
        print("封印组只支持整批 run（不支持 noise、--ids、--limit）", file=sys.stderr)
        return 1
    bank = se.bank_path(args.bank)
    if not bank.is_file():
        print(f"封印题库不存在：{bank}", file=sys.stderr)
        return 1
    questions, problems = me.load_bank(bank)
    chosen = me.select_questions(questions, groups=[se.SEALED_GROUP])
    if problems:
        print(f"封印题库有 {len(problems)} 道不合格的题，已跳过（validate --bank 看明细）", file=sys.stderr)
    st = se.status(bank, se.ledger_path())
    if args.dry_run:
        print(f"dry-run：封印组 {bank.name} 将评测 {len(chosen)} 题；已用 {st['used']}/{st['limit']} 次。"
              "不调用读路径、不写结果、不记账本")
        return 0
    if not chosen:
        print("封印题库里没有 group=sealed 的题", file=sys.stderr)
        return 1
    env = (make_env or me.LiveEnvironment)(k=args.k)
    try:
        if args.via == "ep_find":
            from lib.tool_facade_eval import facade_readers
            readers = facade_readers(env)
        else:
            readers = env.readers()
        result = se.run(chosen, readers, bank=bank, results_base=results_dir,
                        baseline=None if args.no_baseline else env.naive_baseline, repeats=args.repeats, k=args.k,
                        label=args.label, source_aliases=env.source_aliases, derived_aliases=env.derived_aliases,
                        progress=None if args.quiet else _count_only, notify=notify)
    finally:
        env.close()
    for line in se.format_summary(result):
        print(line)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="EP 记忆侧评测")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("sealed", help="封印组暴露账本（只读）")
    sp.add_argument("action", choices=("status",))
    sp.add_argument("--bank")
    sp.add_argument("--json", action="store_true")
    for name in ("validate", "run", "noise", "compare", "stats", "clusters"):
        p = sub.add_parser(name)
        p.add_argument("--bank")
        p.add_argument("--results-dir")
        if name in ("validate", "run", "noise"):
            p.add_argument("--equivalents", default=None,
                           help="等价出处旁挂文件：路径，或 auto（缺省，题库同目录的 golden-equivalents.jsonl 存在才用）/ off")
        if name in ("stats", "clusters"):
            p.add_argument("--cluster-by", choices=me.CLUSTER_BY, default="session",
                           help="session：题目自带会话标识（没有就按题）；origin_ref：用 origin.ref 近似；none：按题")
        if name == "clusters":
            p.add_argument("--group")
        if name in ("run", "noise"):
            p.add_argument("--limit", type=int)
            p.add_argument("--group")
            p.add_argument("--ids")
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--label")
            p.add_argument("--no-baseline", action="store_true")
            p.add_argument("--repeats", type=int, default=me.DEFAULT_REPEATS)
            p.add_argument("--k", type=int, default=me.DEFAULT_BASELINE_K)
            p.add_argument("--quiet", action="store_true")
            p.add_argument("--json", action="store_true", help="把完整结果打印为 JSON")
            p.add_argument("--inventory-reconcile", choices=("on", "off"), default=None,
                           help="盘点题的 research 是否走枚举加对账（设置 EP_RESEARCH_INVENTORY_RECONCILE）；缺省按模块默认值")
            p.add_argument("--query-rewrite", choices=("on", "off"), default=None,
                           help="主动检索是否选入 API 的查询改写（设置 EP_RECALL_ALLOW_QUERY_REWRITE）；缺省 on，与线上主动检索一致")
            p.add_argument("--via", choices=("direct", "ep_find"), default="direct",
                           help="direct：按题库 tool 字段直调旧工具（默认）；ep_find：只把问题交给四入口 ep_find")
        if name in ("compare", "stats"):
            p.add_argument("a")
            p.add_argument("b")
        if name == "compare":
            p.add_argument("--rule", choices=("table", "evalue"), default="table")
    args = ap.parse_args(argv)
    if args.cmd == "sealed":
        return _sealed_status(args)
    results_dir = Path(args.results_dir) if args.results_dir else me.default_results_dir()

    if args.cmd in ("compare", "stats"):
        ra, rb = _load_any(args.a, results_dir), _load_any(args.b, results_dir)
        if se.is_sealed_result(ra) or se.is_sealed_result(rb):
            if not (se.is_sealed_result(ra) and se.is_sealed_result(rb)):
                print("封印组结果只能和封印组结果比较", file=sys.stderr)
                return 1
            sdir = se.results_dir(results_dir)
            out = se.compare(ra, rb, sdir) if args.cmd == "compare" else se.paired_stats(ra, rb, sdir)
            print(json.dumps(out, ensure_ascii=False, indent=1))
            return 2 if args.cmd == "compare" and out.get("decision") == "fail" else 0

    if args.cmd == "compare":
        out = me.compare_results(me.load_result(args.a, results_dir), me.load_result(args.b, results_dir), rule=args.rule)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 2 if out["decision"] == "fail" else 0

    if args.cmd in ("stats", "clusters"):
        bank, questions, _ = _load(args)
        if args.cmd == "clusters":
            chosen = me.select_questions(questions, groups=_split(args.group))
            print(json.dumps(me.cluster_concentration(chosen, args.cluster_by), ensure_ascii=False, indent=1))
            return 0
        out = me.paired_stats(me.load_result(args.a, results_dir), me.load_result(args.b, results_dir),
                              me.cluster_keys(questions, args.cluster_by))
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0

    if getattr(args, "query_rewrite", None):
        import os
        os.environ["EP_RECALL_ALLOW_QUERY_REWRITE"] = "1" if args.query_rewrite == "on" else "0"
    if getattr(args, "inventory_reconcile", None):
        import os
        os.environ["EP_RESEARCH_INVENTORY_RECONCILE"] = "1" if args.inventory_reconcile == "on" else "0"
    if args.cmd in ("run", "noise") and se.is_sealed_selection(_split(args.group)):
        return _run_sealed(args, results_dir)
    bank, questions, problems = _load(args)
    eq_path = me.resolve_equivalents(args.equivalents, bank)
    if args.cmd == "validate":
        print(f"题库 {bank.name}：合格 {len(questions)} 题，不合格 {len(problems)} 题")
        _report_problems(problems)
        by = {}
        for q in questions:
            by[q["group"]] = by.get(q["group"], 0) + 1
        print("  分组：" + "，".join(f"{k} {v}" for k, v in sorted(by.items())))
        eq_problems = []
        if eq_path:
            entries, eq_problems = me.load_equivalents(eq_path)
            _, info = me.apply_equivalents(questions, entries)
            print(f"等价出处旁挂 {eq_path.name}：合格 {len(entries)} 条，不合格 {len(eq_problems)} 条；"
                  f"生效 {len(info['applied'])} 题，题库里找不到 {len(info['not_in_selection'])} 条，不适用（库外/陷阱）{len(info['not_applicable'])} 条")
            _report_problems(eq_problems)
        return 1 if problems or eq_problems else 0

    if problems:
        print(f"跳过 {len(problems)} 道不合格的题（先跑 validate 看明细）", file=sys.stderr)
    chosen = me.select_questions(questions, groups=_split(args.group), ids=_split(args.ids), limit=args.limit)
    if args.dry_run:
        print(f"dry-run：将评测 {len(chosen)} 题，不调用读路径、不写结果")
        marked = set()
        if eq_path:
            marked = set(me.apply_equivalents(chosen, me.load_equivalents(eq_path)[0])[1]["applied"])
            print(f"  等价出处旁挂 {eq_path.name}：本次生效 {len(marked)} 题")
        for q in chosen:
            tag = "  [等价出处]" if q["id"] in marked else ""
            print(f"  {q['id']} [{q['group']}/{q['kind']}] tool={q['tool']} check={q['check']} as_of={q.get('as_of')}{tag}")
        return 0
    env = me.LiveEnvironment(k=args.k)
    if args.via == "ep_find":
        from lib.tool_facade_eval import facade_readers
        readers = facade_readers(env)
    else:
        readers = env.readers()
    progress = None if args.quiet else (lambda line: print(line, file=sys.stderr))
    try:
        if args.cmd == "noise":
            result = me.noise(chosen, readers, bank_path=bank, results_dir=results_dir, progress=progress, label=args.label,
                              equivalents=args.equivalents)
            n = result["noise"]
            print(f"噪声底：{n['flips']}/{n['n']} 题翻转，翻转率 {n['rate']}（95%区间 {n['ci95']}）；"
                  f"两次结论 {n['conclusions']}，{'一致' if n['conclusion_consistent'] else '不一致'}；结果文件 {result['file']}")
        else:
            result = me.evaluate(chosen, readers, bank_path=bank, results_dir=results_dir,
                                 baseline=None if args.no_baseline else env.naive_baseline,
                                 repeats=args.repeats, k=args.k, label=args.label,
                                 source_aliases=env.source_aliases, progress=progress,
                                 derived_aliases=env.derived_aliases, equivalents=args.equivalents)
            _print_summary(result)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=1))
    finally:
        env.close()
    return 2 if result["summary"]["conclusion"] == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
