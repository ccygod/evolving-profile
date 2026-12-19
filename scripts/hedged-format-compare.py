#!/usr/bin/env python3
"""记忆包旧排版 / 句内表态排版的离线对照（WP-802）。只生成文本，不调模型、不连数据库、不读运行目录。

输入一份冻结的检索结果（同题、同候选），对每道题分别用旧排版和新排版（lib/hedged_format）生成注入文本，
输出并排对比、字符数与词元估算（汉字按 1 个、其他字符 4 个一组，和 lib/memory_eval.estimate_tokens 同一口径）。

输入 JSON：
  {"cases": [{"id": "c1", "full_prompt": "问题原文",
              "items": [ {build_memory_packet 的候选：id/text/type/occurred_start|mentioned_at/metadata{...}} ],
              "required_slots": [], "max_rendered_chars": 24000}]}
  metadata._ccy_relevance.confidence（high/medium/low）、metadata.ep_source_authority 等字段决定新排版里
  哪些条目照常陈述、哪些在句首表态；与钩子里 annotate_hook_relevance 写入的字段同形。

用法：
  hedged-format-compare.py scripts/fixtures/hedged-format-sample.json            文本报告（并排 + 统计）
  hedged-format-compare.py 输入.json --json                                       统计的 JSON
  hedged-format-compare.py 输入.json --emit-dir 目录                              每题写 <id>.old.txt / <id>.new.txt，
                                                                                 供之后同题同模型的 A/B 作答
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ADAPTER = HERE.parent / "host-adapter"
if str(ADAPTER) not in sys.path:
    sys.path.insert(0, str(ADAPTER))

from lib.memory_packet import build_memory_packet  # noqa: E402
from lib.hedged_format import HEDGE_MARKERS  # noqa: E402

_ITEM_SPLIT = re.compile(r"(?m)^(?=- \[)")


def estimate_tokens(text: str) -> int:
    cjk = len(re.findall(r"[㐀-鿿豈-﫿]", text or ""))
    return cjk + (len(text or "") - cjk + 3) // 4


def _parts(rendered: str) -> tuple[str, list[str]]:
    """(包头，[逐条文本])。"""
    body = rendered.rsplit("\n</evolving_profile_memory_packet>", 1)[0]
    pieces = _ITEM_SPLIT.split(body)
    return pieces[0], [p.rstrip("\n") for p in pieces[1:]]


def render_case(case: dict) -> dict:
    args = {
        "full_prompt": str(case.get("full_prompt") or ""),
        "required_slots": list(case.get("required_slots") or []),
    }
    if case.get("max_rendered_chars") is not None:
        args["max_rendered_chars"] = int(case["max_rendered_chars"])
    old = build_memory_packet(items=copy.deepcopy(case.get("items") or []), **args)
    new = build_memory_packet(items=copy.deepcopy(case.get("items") or []), hedged_format=True, **args)
    out = {"id": case.get("id"), "full_prompt": args["full_prompt"]}
    for name, packet in (("old", old), ("new", new)):
        text = packet["rendered_context"]
        header, items = _parts(text)
        out[name] = {
            "text": text, "chars": len(text), "tokens": estimate_tokens(text),
            "header_chars": len(header), "items": len(items),
            "item_chars": sum(len(i) for i in items),
            "hedged_items": sum(1 for i in items if any(m in i for m in HEDGE_MARKERS)),
            "rendered_bundles": packet["rendered_bundle_count"],
        }
    n = out["old"]["items"] or 1
    out["saved_chars"] = out["old"]["chars"] - out["new"]["chars"]
    out["saved_tokens"] = out["old"]["tokens"] - out["new"]["tokens"]
    out["saved_item_chars_per_item"] = round((out["old"]["item_chars"] - out["new"]["item_chars"]) / n, 1)
    return out


def summarize(rows: list[dict]) -> dict:
    items = sum(r["old"]["items"] for r in rows) or 1
    return {
        "cases": len(rows),
        "items": sum(r["old"]["items"] for r in rows),
        "old_chars": sum(r["old"]["chars"] for r in rows), "new_chars": sum(r["new"]["chars"] for r in rows),
        "old_tokens": sum(r["old"]["tokens"] for r in rows), "new_tokens": sum(r["new"]["tokens"] for r in rows),
        "hedged_items": sum(r["new"]["hedged_items"] for r in rows),
        "saved_item_chars_per_item": round(sum(r["old"]["item_chars"] - r["new"]["item_chars"] for r in rows) / items, 1),
        "header_chars_old_new": [rows[0]["old"]["header_chars"], rows[0]["new"]["header_chars"]] if rows else None,
        "same_bundle_counts": all(r["old"]["rendered_bundles"] == r["new"]["rendered_bundles"] for r in rows),
    }


def text_report(rows: list[dict], summary: dict) -> str:
    lines = []
    for r in rows:
        lines += [f"===== 题 {r['id']}：{r['full_prompt']}",
                  f"--- 旧排版（{r['old']['chars']} 字符，约 {r['old']['tokens']} 词元，{r['old']['items']} 条）",
                  r["old"]["text"],
                  f"--- 新排版（{r['new']['chars']} 字符，约 {r['new']['tokens']} 词元，{r['new']['items']} 条，其中待核实 {r['new']['hedged_items']} 条）",
                  r["new"]["text"],
                  f"--- 省 {r['saved_chars']} 字符 / 约 {r['saved_tokens']} 词元；逐条正文部分平均每条省 {r['saved_item_chars_per_item']} 字符",
                  ""]
    s = summary
    lines += ["===== 汇总",
              f"题数 {s['cases']}，条目 {s['items']}（两种排版条数一致：{'是' if s['same_bundle_counts'] else '否'}）",
              f"总字符 {s['old_chars']} → {s['new_chars']}；词元估算 {s['old_tokens']} → {s['new_tokens']}",
              f"逐条平均每条省 {s['saved_item_chars_per_item']} 字符（不含包头）；包头 {s['header_chars_old_new']}（旧/新，含 full_prompt）",
              f"新排版里句首表态（待核实）的条目 {s['hedged_items']}"]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", help="冻结检索结果 JSON")
    ap.add_argument("--json", action="store_true", help="输出统计 JSON（不含全文）")
    ap.add_argument("--emit-dir", help="把每题两种注入文本写成 <id>.old.txt / <id>.new.txt")
    args = ap.parse_args(argv)
    data = json.loads(Path(args.input).read_text(encoding="utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else data
    rows = [render_case(c) for c in cases or []]
    summary = summarize(rows)
    if args.emit_dir:
        out = Path(args.emit_dir)
        out.mkdir(parents=True, exist_ok=True)
        for r in rows:
            for name in ("old", "new"):
                (out / f"{r['id']}.{name}.txt").write_text(r[name]["text"] + "\n\n" + r["full_prompt"] + "\n", encoding="utf-8")
    if args.json:
        slim = [{k: ({kk: vv for kk, vv in v.items() if kk != "text"} if isinstance(v, dict) else v) for k, v in r.items()} for r in rows]
        print(json.dumps({"summary": summary, "cases": slim}, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(text_report(rows, summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
