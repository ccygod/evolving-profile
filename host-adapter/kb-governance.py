#!/usr/bin/env python3
"""知识库治理层命令行（只读为主）：依赖复核、漂移、零结果分流、使用信号、复核节奏、矛盾扫描、合并账本。

  kb-governance.py report [--days 30] [--no-implicit] [--write-cache]   整包报告（写缓存才会动状态目录，供 kb_status 摘要）
  kb-governance.py deps [--implicit] | drift | zero [--days N] | signals | cadence | ledger
  kb-governance.py contradictions [--mode full|incremental --doc mount:path] [--run]   默认 dry-run，只列要问模型的对
  kb-governance.py ack MOUNT PATH [--note ...]      声明某篇已按上游最新状态复核
  kb-governance.py undo LEDGER_ID                   一步撤销一次合并 / 取代
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["report", "deps", "drift", "zero", "signals", "cadence", "ledger", "contradictions", "ack", "undo"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--implicit", action="store_true")
    ap.add_argument("--no-implicit", action="store_true")
    ap.add_argument("--write-cache", action="store_true")
    ap.add_argument("--mode", default="full")
    ap.add_argument("--doc")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--note", default="")
    a = ap.parse_args(argv)
    from lib import knowledge_plane as kp
    from lib import kb_governance as gov
    if a.cmd == "report":
        rep = gov.full_report(kp, implicit_deps=not a.no_implicit, days=a.days)
        if a.write_cache:
            kp._ensure_root()
            (kp.KP_ROOT / "governance-report.json").write_text(json.dumps(gov.summary(rep), ensure_ascii=False, indent=2), encoding="utf-8")
        out = rep
    elif a.cmd == "deps":
        out = gov.dependency_review(kp, a.implicit)
    elif a.cmd == "drift":
        out = gov.drift_check(kp)
    elif a.cmd == "zero":
        out = gov.zero_triage(kp, a.days)
    elif a.cmd == "signals":
        out = gov.doc_signals(kp, max(a.days, 90))
    elif a.cmd == "cadence":
        out = gov.review_cadence(kp)
    elif a.cmd == "ledger":
        out = gov.merge_ledger(kp)
    elif a.cmd == "contradictions":
        out = gov.contradiction_scan(kp, mode=a.mode, doc_key=a.doc, dry_run=not a.run)
    elif a.cmd == "ack":
        out = gov.review_ack(kp, a.args[0], a.args[1], host="cli", note=a.note)
    else:
        out = gov.merge_undo(kp, a.args[0], host="console")
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
