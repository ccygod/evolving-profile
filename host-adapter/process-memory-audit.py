#!/usr/bin/env python3
"""过程记忆存量只读审计（M6）：三层下钻覆盖、提炼门槛（H2）统计、加载分类（H3）统计。

只读：不写过程记忆、不写信号库。用法：
  process-memory-audit.py [--store 路径] [--signals 信号库路径] [--json]
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import process_distill_gate as gate  # noqa: E402
from lib import process_layers as layers  # noqa: E402
from lib import process_load_policy as policy  # noqa: E402
from lib.process_memory import ProcessMemoryStore  # noqa: E402


def audit(records: list[dict], signals: list[dict]) -> dict:
    index = {r["process_memory_id"]: r for r in records}
    report: dict = {"total": len(records), "by_kind": dict(collections.Counter(r["kind"] for r in records)),
                    "by_layer": dict(collections.Counter(layers.layer_of(r) for r in records))}

    # H1：技能层与整理层能否追到原始记录
    trace = collections.defaultdict(lambda: collections.Counter())
    for r in records:
        if layers.layer_of(r) == "raw":
            continue
        chain = layers.provenance_chain(index, r["process_memory_id"])
        status = "traceable_internal_raw" if chain["raw_ids"] else ("traceable_external_only" if chain["external_locators"] else "untraceable")
        if chain["missing"] and status != "untraceable":
            status += "_with_missing_links"
        trace[r["kind"]][status] += 1
    report["h1_traceability"] = {k: dict(v) for k, v in trace.items()}
    report["h1_skill_version_fields"] = {"skills": sum(1 for r in records if r["kind"] == "skill"),
                                         "with_skill_version": sum(1 for r in records if r["kind"] == "skill" and r.get("skill_version"))}

    # H2：候选 = 整理层与技能层的条目，加上带失败签名的原始自动捕获
    by_session_signals = collections.defaultdict(list)
    for s in signals:
        by_session_signals[s["session_id"]].append(s)
    units = [r for r in records if r["kind"] in {"episode", "pattern", "skill", "process_draft"}]
    outcome = collections.Counter()
    detail = collections.Counter()
    for unit in units:
        chain = layers.provenance_chain(index, unit["process_memory_id"])
        members = [index[i] for i in chain["raw_ids"]] + [unit]
        sessions = {gate.session_of(m) for m in members if gate.session_of(m)} | {
            gate.EXTERNAL_ID.match(x).group(1) for x in chain["external_locators"] if gate.EXTERNAL_ID.match(x)}
        events = list(members)
        for sid in sessions:
            events += by_session_signals.get(sid, [])
        instances = [{"primary_context": {"session_id": sid}} for sid in sorted(sessions)]
        verdict = gate.evaluate_distillation(unit, instances, events=events, judge=None)
        outcome[verdict.decision] += 1
        detail[(unit["kind"], verdict.decision)] += 1
        detail[(unit["kind"], "instances>=2" if verdict.instance_count >= 2 else "instances<2")] += 1
    report["h2_decisions"] = dict(outcome)
    report["h2_by_kind"] = {f"{k}:{d}": n for (k, d), n in sorted(detail.items())}
    report["h2_note"] = "hold_for_surprise = 实例数与失败到成功对照两项确定性条件都满足、意外度待模型判定；其余为确定性不满足。"
    report["signals_loaded"] = len(signals)

    # H3：加载分类
    classes = collections.Counter(); retrievable = collections.Counter()
    for r in records:
        c = policy.classify_experience(r)
        classes[(r["kind"], c)] += 1
        if r.get("rollout_state") not in {"shadow", "rolled_back"} and r.get("status") not in {"deprecated", "blocked"}:
            retrievable[c] += 1
    report["h3_classes_by_kind"] = {f"{k}:{c}": n for (k, c), n in sorted(classes.items())}
    report["h3_retrievable_by_class"] = dict(retrievable)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="过程记忆存量只读审计")
    parser.add_argument("--store", default=str(Path.home() / ".evolving-profile/process-memory/records.json"))
    parser.add_argument("--signals", default=str(Path.home() / ".evolving-profile/eval/outcome-signals/signals.sqlite"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    records = ProcessMemoryStore(args.store).all()
    report = audit(records, gate.load_recovery_signals(args.signals))
    print(json.dumps(report, ensure_ascii=False, indent=2 if not args.json else None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
