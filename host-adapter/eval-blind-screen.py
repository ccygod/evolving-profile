#!/usr/bin/env python3
"""盲答筛选（EP 7.0 B1）：不给任何记忆让模型答题，标出"不靠记忆也能答对"的题。默认只演练，不调模型。

  eval-blind-screen.py [--group dev,holdout,anchor] [--ids a,b] [--limit N] [--tries 2]
                       [--models 前缀1,前缀2] [--judge 前缀] [--apply] [--out 文件]

  --models  每个前缀对应一组环境变量 <前缀>_BASE_URL / <前缀>_API_KEY / <前缀>_MODEL（缺省 EP_BLIND_SCREEN）。
            建议两个不同家族的模型各一个前缀。
  --judge   可选裁判模型前缀：题目没有 must_include 时用它比对参考答案；不给则这类题记 undetermined。
  --apply   真的调用模型。不带时只打印将筛多少题、最多多少次调用，不连任何服务。

模型调用一律走 lib.llm_entry.call_model（后台优先级）：每日预算到降级档或硬上限时被拒，脚本写下已完成部分后
以退出码 75 结束。结果写到 <状态根>/eval/memory-golden/blind-screen/<时间戳>.json，只含题号、分组与对错标记，
不含题面、答案与模型回答。筛出的题由用户决定改题或剔除，本脚本不改题库。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from lib import blind_screen as bs  # noqa: E402
from lib import memory_eval as me  # noqa: E402

EX_TEMPFAIL = 75
DEFAULT_PREFIX = "EP_BLIND_SCREEN"


def _split(value):
    return [v.strip() for v in value.split(",") if v.strip()] if value else None


def main(argv=None, *, build_model=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bank")
    ap.add_argument("--group", default=",".join(bs.DEFAULT_GROUPS))
    ap.add_argument("--ids")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--tries", type=int, default=bs.DEFAULT_TRIES)
    ap.add_argument("--models", default=DEFAULT_PREFIX)
    ap.add_argument("--judge")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--out")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    if args.tries < 1:
        ap.error("--tries 至少 1")
    bank = me.resolve_bank(args.bank)
    if not bank.is_file():
        print(f"题库不存在：{bank}", file=sys.stderr)
        return 1
    questions, _ = me.load_bank(bank)
    chosen = me.select_questions(questions, groups=_split(args.group), ids=_split(args.ids), limit=args.limit)
    chosen = [q for q in chosen if q["group"] not in ("out_of_bank", "trap")
              and not (q["group"] == me.SEALED_GROUP and q["check"] == "abstain")]  # 封印组里“库里没有”的题本来就没有答案
    prefixes = _split(args.models) or [DEFAULT_PREFIX]
    with_needles = sum(1 for q in chosen if (q.get("expected") or {}).get("must_include"))
    calls = bs.estimate_calls(len(chosen), len(prefixes), args.tries, bool(args.judge),
                              judged_share=(1 - with_needles / len(chosen)) if chosen else 0)
    print(f"盲答筛选：{len(chosen)} 题（有必含字面值 {with_needles} 题），模型 {len(prefixes)} 个 × 每题 {args.tries} 次；"
          f"最多约 {calls} 次模型调用{'（含裁判）' if args.judge else ''}")
    if not args.apply:
        print("演练：未调用任何模型。加 --apply 才真的跑（受每日预算护栏管控）。")
        return 0
    make = build_model or bs.build_model
    try:
        models = {prefix: make(prefix) for prefix in prefixes}
        judge = make(args.judge) if args.judge else None
    except Exception as error:  # noqa: BLE001 — 多半是环境变量没配
        print(f"模型没配好：{error}", file=sys.stderr)
        return 1
    progress = None if args.quiet else (lambda line: print(line, file=sys.stderr))
    result = bs.screen(chosen, models, tries=args.tries, judge=judge, progress=progress)
    result["bank_sha256"] = me.file_sha256(bank)
    out = Path(args.out) if args.out else me.eval_root() / "blind-screen" / f"{dt.datetime.now():%Y%m%dT%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    s = result["summary"]
    print(f"完成 {result['done']}/{result['planned']} 题；不靠记忆稳定答对 {len(s['answerable_without_memory'])} 题，"
          f"至少答对一次 {len(s['suspect'])} 题，判不出 {len(s['undetermined'])} 题；结果 {out}")
    if s["answerable_without_memory"]:
        print("  不靠记忆也能答对：" + ", ".join(s["answerable_without_memory"]))
    if result["paused"]:
        print(f"预算护栏暂停：{result['paused']}；已完成部分已写入，之后可用 --ids 续跑剩下的题", file=sys.stderr)
        return EX_TEMPFAIL
    return 0


if __name__ == "__main__":
    os.environ.setdefault("EP_SYNTHETIC_TYPE", "eval")
    raise SystemExit(main())
