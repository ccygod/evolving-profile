"""Say so when part of a search did not finish.

The controller stops its searches at a deadline and delivers what has arrived. The Hook only spoke up when
the whole call failed, so a search cut short with nothing in hand looked like "there is no record"
(4 of 313 real prompts on 2026-12-21/22, three with 0 rows and one with 1).

``EP_RECALL_PARTIAL_NOTICE=0`` turns this off.
"""
from __future__ import annotations

import os

SIDES = {
    "latest_state": "最新状态", "supersession": "被替代的旧内容", "earlier": "最初阶段", "transitions": "中间变化",
    "latest": "最新阶段", "stage_coverage": "各阶段", "system_definitions": "定义与职责", "role_relations": "上下游关系",
    "alias_relations": "别名", "boundaries": "边界", "sources": "来源", "time_ranges": "时间范围", "subjects": "涉及对象",
    "actions_results": "做了什么和结果", "supporting_evidence": "支持依据", "counter_evidence": "反例与冲突",
    "scope": "适用范围", "source": "原话与来源", "evidence_time": "证据时间", "version": "版本与先后",
    "old_state": "旧状态", "new_state": "新状态", "validity": "当前是否有效", "aliases": "别名", "known_gaps": "已知缺口",
    "steps": "步骤", "outcomes": "结果", "failure_modes": "失败情况", "related_decisions": "相关决定",
    "related_entities": "相关对象",
}


def enabled() -> bool:
    return os.environ.get("EP_RECALL_PARTIAL_NOTICE", "1").strip() != "0"


def partial_text(receipt: dict | None) -> str:
    """One sentence for the model, or nothing when every search came back."""
    receipt = receipt or {}
    unfinished = [str(error) for error in receipt.get("errors") or []]
    if not enabled() or not unfinished or receipt.get("official_execution_complete") is not False:
        return ""
    missing = (receipt.get("coverage_receipt") or {}).get("missing") or []
    names = list(dict.fromkeys(SIDES[side] for side in missing if side in SIDES))
    sides = f"，还没查到的方面：{'、'.join(names)}" if names else ""
    return (f"本轮记忆检索未完成：有 {len(unfinished)} 路查询没有返回{sides}。这不代表没有记录；"
            "需要时用 user_recall（单点）或 user_research（多对象、时间线）补查。")
