#!/usr/bin/env python3
"""H2 配对证据只读统计：能构造出多少"同会话先失败、后修好"的记录对，覆盖多少条现有经验，并抽样供人工核对。

  process-pairs.py [--store P] [--sample 20] [--seed 7] [--json]
只读：不写过程记忆。抽样只给编号与规则命中说明，不含记录正文；--show-text 才附正文前 80 字（人工抽检用，勿贴进仓库/报告）。
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import process_distill_gate as gate  # noqa: E402
from lib import process_layers as layers  # noqa: E402
from lib import process_pairs as pairs_mod  # noqa: E402
from lib.process_memory import ProcessMemoryStore  # noqa: E402

EXPERIENCE_KINDS = {"episode", "pattern", "skill", "process_draft"}


def coverage(records: list[dict], pairs: list[dict], tiers: tuple[str, ...]) -> dict:
    index = {r["process_memory_id"]: r for r in records}
    by_session = collections.defaultdict(list)
    by_member = collections.defaultdict(list)
    for pair in pairs:
        if pair["tier"] in tiers:
            by_session[pair["session_id"]].append(pair)
            by_member[pair["failure_id"]].append(pair)
            by_member[pair["success_id"]].append(pair)
    units = [r for r in records if r["kind"] in EXPERIENCE_KINDS]
    session_hit = member_hit = 0
    for unit in units:
        chain = layers.provenance_chain(index, unit["process_memory_id"])
        sessions = {gate.session_of(index[i]) for i in chain["raw_ids"] if i in index} | {
            m.group(1) for x in chain["external_locators"] if (m := gate.EXTERNAL_ID.match(x))}
        sessions.discard(None)
        if any(s in by_session for s in sessions):
            session_hit += 1
        if any(i in by_member for i in chain["raw_ids"]):
            member_hit += 1
    return {"experience_units": len(units), "covered_by_session": session_hit, "covered_by_member_trace": member_hit}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--store", default=os.environ.get("EVOLVING_PROFILE_PROCESS_MEMORY_PATH") or str(Path.home() / ".evolving-profile/process-memory/records.json"))
    ap.add_argument("--sample", type=int, default=20)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--show-text", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    records = ProcessMemoryStore(args.store).all()
    found = pairs_mod.build_pairs(records)
    index = {r["process_memory_id"]: r for r in records}
    report = {"records": len(records), "pairs_total": len(found),
              "by_tier": dict(collections.Counter(p["tier"] for p in found)),
              "sessions_with_pairs": len({p["session_id"] for p in found}),
              "coverage_strict": coverage(records, found, ("strict",)),
              "coverage_all_tiers": coverage(records, found, pairs_mod.TIERS),
              "by_tool_tier_tool": dict(collections.Counter(",".join(p["tools"]) for p in found if p["tier"] == "tool").most_common(8))}
    rng = random.Random(args.seed)
    sample = rng.sample(found, min(args.sample, len(found)))
    report["sample"] = [{**{k: p[k] for k in ("pair_id", "tier", "failure_id", "success_id", "failure_basis", "tools", "gap_seconds", "rule")},
                         **({"failure_text": str(index[p["failure_id"]].get("text"))[:80], "success_text": str(index[p["success_id"]].get("text"))[:80]} if args.show_text else {})}
                        for p in sample]
    print(json.dumps(report, ensure_ascii=False, indent=None if args.json else 2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
