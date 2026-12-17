"""偏好冲突配对与处理（EP 7.0.0 PRD F4）：新候选发布前，与已生效偏好做冲突配对。

不用“最新的盖掉旧的”。流程：

1. **确定性预筛**（不调模型，把配对数压下来）：同维度；作用域（项目/媒介/领域）有交集或一侧为空；
   正文与适用条件有足够多的共同词面；一条的“禁止/不要…”与另一条的“要/必须…”落在同一对象上，
   或命中配置里的反义词组。四关都过才算一个候选配对。
2. **模型裁决**（只对预筛命中的配对）：``no_conflict``（预筛误报）/ ``coexist``（条件并存）/ ``supersede``（新取代旧）/
   ``pending``（真冲突待定）。模型调用走 ``llm_budget_guard.call_model``（后台优先级、受每日预算护栏）。
3. **落地**：
   - 并存：两条都补上区分条件（旧条目写派生修订，可回退）；
   - 取代：旧条目标为 superseded（不删、不改正文，可回退）；需要开关 ``conflict_auto_supersede``，
     关着时按“待定”处理（两条都保留，裁决留在日志里）；
   - 待定：两条都保留，各自 ``governance.conflicts_with`` 标冲突，并写入可复审队列。

整个流程挂开关 ``conflict_pairing``（默认关）。本模块不直接发起网络请求；模型函数可注入，测试用假对象。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import re
import sys

from preference_governance import coerce_list, derive_governance, load_config, short_statement

DECISIONS = ("no_conflict", "coexist", "supersede", "pending")
CONFLICT_QUEUE_STATUS = "conflict_pending"
CHARS_PER_TOKEN = 1.6
OUTPUT_TOKENS_PER_PAIR = 140

_NEGATION = r"(?:不要|别再|别|勿|禁止|不得|严禁|不许|避免|不用|无需|不必|不能|不可|绝不|不再|不准)"
_AFFIRM = r"(?:必须|需要|应当|应该|务必|总是|一律|默认|始终|优先|每次都|要|请|先)"
_STOP_CHARS = set("的了是在和与或及也都就把被给让对从向到以并而且但又很更最还会能可有这那其之个们么吗呢吧啊着过等")
_PUNCT = "，。；;,.!！?？\n、：:（）()“”\"'"


def _cfg(config: dict | None) -> dict:
    config = config or load_config()
    return config.get("conflicts") or {}


def _terms(text: str) -> set[str]:
    """内容词：中文二元组（剔除含虚词的）＋ 长度≥3 的英文词。"""
    value = str(text or "").casefold()
    out = {w for w in re.findall(r"[a-z][a-z0-9_]{2,}", value)}
    for run in re.findall(r"[一-鿿]+", value):
        for i in range(len(run) - 1):
            pair = run[i:i + 2]
            if not (set(pair) & _STOP_CHARS):
                out.add(pair)
    return out


def _after_markers(text: str, marker: str, window: int = 10) -> set[str]:
    """标记词之后（到标点为止，至多 window 字）出现的内容词。"""
    value = str(text or "")
    if marker is _AFFIRM_MASKED:
        value = re.sub(_NEGATION, "\x00", value)
        marker = _AFFIRM
    found: set[str] = set()
    for hit in re.finditer(marker, value):
        tail = value[hit.end():hit.end() + window]
        cut = min([i for i, ch in enumerate(tail) if ch in _PUNCT or ch == "\x00"] or [len(tail)])
        found |= _terms(tail[:cut])
    return found


_AFFIRM_MASKED = object()


def view(unit: dict, config: dict | None = None) -> dict:
    """配对用的单元视图：正文、适用条件、维度、作用域集合、内容词。"""
    gov = unit.get("governance") if isinstance(unit.get("governance"), dict) else None
    if gov is None:
        gov = derive_governance(unit, config=config)
    scope = gov.get("scope") or {}
    legacy = unit.get("scope") if isinstance(unit.get("scope"), dict) else {}
    text = str(unit.get("text") or "")
    applies = [str(v) for v in coerce_list(unit.get("applies_when"))]
    corpus = " ".join([text, *applies])
    return {
        "id": unit.get("id") or unit.get("target_id"), "revision": unit.get("revision"),
        "text": text, "applies_when": applies, "corpus": corpus,
        "dimension": gov.get("dimension") or unit.get("primary_category"),
        "projects": set(scope.get("project_ids") or legacy.get("project_ids") or []),
        "media": set(scope.get("media") or legacy.get("media") or []),
        "domains": set(scope.get("domains") or legacy.get("domains") or []),
        "terms": _terms(corpus),
        "neg": _after_markers(text, _NEGATION), "aff": _after_markers(text, _AFFIRM_MASKED),
    }


def _scope_intersects(a: dict, b: dict) -> tuple[bool, list[str]]:
    shared = []
    for key in ("projects", "media", "domains"):
        if a[key] and b[key]:
            if not a[key] & b[key]:
                return False, []
            shared.append(key)
    return True, shared


def _opposition(a: dict, b: dict, config: dict) -> list[str]:
    """行动方向相反的信号词：禁止/要求落在同一对象上，或命中反义词组。"""
    hits: list[str] = []
    generic = set(_cfg(config).get("generic_terms", []))
    common = ((a["neg"] & b["aff"]) | (b["neg"] & a["aff"])) - generic
    if common:
        hits.append("negation_vs_affirm:" + ",".join(sorted(common)[:3]))
    for left, right in _cfg(config).get("antonym_groups", []):
        if (any(w in a["corpus"] for w in left) and any(w in b["corpus"] for w in right)) or \
           (any(w in b["corpus"] for w in left) and any(w in a["corpus"] for w in right)):
            hits.append("antonym:" + left[0] + "|" + right[0])
    return hits


def prefilter(new: dict, old: dict, config: dict | None = None) -> dict | None:
    """确定性预筛。四关都过返回命中详情，否则 None。``new``/``old`` 是 :func:`view` 的结果。"""
    config = config or load_config()
    settings = _cfg(config)
    if not new["id"] or new["id"] == old["id"]:
        return None
    if new["dimension"] != old["dimension"]:
        return None
    ok, shared_scope = _scope_intersects(new, old)
    if not ok:
        return None
    shared = new["terms"] & old["terms"]
    if len(shared) < int(settings.get("min_shared_terms", 3)):
        return None
    opposite = _opposition(new, old, config)
    if not opposite:
        return None
    return {"shared_terms": sorted(shared)[:8], "shared_term_count": len(shared), "shared_scope": shared_scope,
            "opposition": opposite}


def candidate_pairs(new_units: list[dict], existing: list[dict], config: dict | None = None) -> list[dict]:
    """新单元（可含多条）对已有单元做预筛，返回命中的配对（每个配对带稳定编号）。"""
    config = config or load_config()
    old_views = [view(u, config) for u in existing]
    pairs = []
    for unit in new_units:
        nv = view(unit, config)
        for ov in old_views:
            hit = prefilter(nv, ov, config)
            if hit:
                pairs.append({"pair_id": f"{nv['id']}|{ov['id']}", "new": nv, "old": ov, "prefilter": hit})
    return pairs


def all_pairs(units: list[dict], config: dict | None = None) -> list[dict]:
    """已有单元两两配对（只回放统计用，每对只算一次）。"""
    config = config or load_config()
    views = [view(u, config) for u in units]
    pairs = []
    for i, a in enumerate(views):
        for b in views[i + 1:]:
            hit = prefilter(a, b, config)
            if hit:
                pairs.append({"pair_id": f"{a['id']}|{b['id']}", "new": a, "old": b, "prefilter": hit})
    return pairs


# ---- 模型裁决 ------------------------------------------------------------------------------------

def pair_items(pairs: list[dict]) -> list[dict]:
    def side(v: dict) -> dict:
        return {"text": short_statement({"text": v["text"]}, 260), "applies_when": v["applies_when"][:4],
                "dimension": v["dimension"], "domains": sorted(v["domains"]), "media": sorted(v["media"])}
    return [{"id": p["pair_id"], "new": side(p["new"]), "old": side(p["old"]),
             "why_flagged": p["prefilter"]["opposition"][:2]} for p in pairs]


def conflict_prompt(items: list[dict]) -> str:
    return (
        "你在处理用户偏好的冲突。每项给出新偏好 new 和已生效偏好 old（各自的正文、适用条件、领域、媒介），"
        "以及预筛认为它们可能冲突的原因 why_flagged（只是线索，可能误报）。逐项裁决 decision：\n"
        "no_conflict：其实不矛盾，可以同时成立；\n"
        "coexist：看似冲突但在不同条件下各自成立——必须给出区分条件 new_condition（新偏好在什么条件下成立）和 "
        "old_condition（旧偏好在什么条件下成立），都用一句中文写成可以直接放进“适用条件”的短句；\n"
        "supersede：同一条件下两者互斥，且新的明确是用户后来改了主意，新的取代旧的；\n"
        "pending：确实互斥，但证据不足以判断谁对，保留两条并标为冲突待定。\n"
        "拿不准一律选 pending，不要选 supersede。不得编造原文里没有的条件。\n"
        "只返回 JSON {\"results\":[{\"id\":\"...\",\"decision\":\"no_conflict|coexist|supersede|pending\","
        "\"new_condition\":\"\",\"old_condition\":\"\",\"reason\":\"\"}]}，每个输入恰好一项。\n输入：\n"
        + json.dumps(items, ensure_ascii=False))


def estimate_tokens(pairs: list[dict], batch_size: int = 6) -> dict:
    items = pair_items(pairs)
    batches = [items[i:i + batch_size] for i in range(0, len(items), batch_size)]
    prompt = sum(int(len(conflict_prompt(b)) / CHARS_PER_TOKEN) for b in batches)
    output = OUTPUT_TOKENS_PER_PAIR * len(items)
    return {"pairs": len(items), "batches": len(batches), "prompt_tokens": prompt, "output_tokens": output,
            "total_tokens": prompt + output}


def adjudicate(pairs: list[dict], cfg: dict, *, batch_size: int = 6, call=None) -> dict[str, dict]:
    """对预筛命中的配对发起后台模型调用。预算触线（``BudgetPaused``）原样抛出。返回 {pair_id: 裁决}。"""
    from preference_backfill import run_model

    results: dict[str, dict] = {}
    items = pair_items(pairs)
    for index in range(0, len(items), batch_size):
        batch = items[index:index + batch_size]
        rows = run_model(conflict_prompt(batch), {i["id"] for i in batch}, cfg, caller="preference_conflicts", call=call)
        for row in rows:
            results[row["id"]] = normalize_decision(row)
    return results


def normalize_decision(row: dict) -> dict:
    """模型输出规整：未知裁决按 pending；coexist 缺任一区分条件降为 pending（不编造条件）。"""
    decision = str(row.get("decision") or "").strip()
    if decision not in DECISIONS:
        decision = "pending"
    new_cond = str(row.get("new_condition") or "").strip()[:160]
    old_cond = str(row.get("old_condition") or "").strip()[:160]
    if decision == "coexist" and not (new_cond and old_cond):
        decision = "pending"
    return {"decision": decision, "new_condition": new_cond, "old_condition": old_cond,
            "reason": str(row.get("reason") or "")[:300]}


# ---- 落地 ----------------------------------------------------------------------------------------

def plan_resolution(decision: dict, *, auto_supersede: bool) -> dict:
    """裁决 → 要做的动作。取代在开关关时降为待定（保守，留痕）。"""
    kind = decision["decision"]
    if kind == "supersede" and not auto_supersede:
        return {**decision, "action": "pending", "downgraded_from": "supersede",
                "note": "conflict_auto_supersede 关闭：不自动取代旧条目，两条都保留并标冲突"}
    return {**decision, "action": kind}


def _append_condition(applies_when: list, condition: str) -> list:
    base = [str(v) for v in coerce_list(applies_when)]
    return base + [condition] if condition and condition not in base else base


def apply_to_new_proposal(proposal: dict, plans: list[dict]) -> dict:
    """把裁决落到新偏好（发布前改 proposal）：并存补区分条件；待定在 governance 里标冲突。返回改后的 proposal。"""
    proposal = dict(proposal)
    gov = dict(proposal.get("governance") or {})
    marks = list(gov.get("conflicts_with") or [])
    for plan in plans:
        if plan["action"] == "coexist":
            proposal["applies_when"] = _append_condition(proposal.get("applies_when"), plan["new_condition"])
            marks.append({"id": plan["old_id"], "status": "coexist", "decided_at": plan["at"]})
        elif plan["action"] == "pending":
            marks.append({"id": plan["old_id"], "status": "pending", "decided_at": plan["at"]})
        elif plan["action"] == "supersede":
            marks.append({"id": plan["old_id"], "status": "supersedes", "decided_at": plan["at"]})
    if marks:
        gov["conflicts_with"] = marks
        proposal["governance"] = gov
    return proposal


def apply_to_old_units(repo, plans: list[dict], *, new_id: str, log_path: str | Path | None = None) -> list[dict]:
    """发布成功之后落到旧条目：并存补条件、待定标冲突（都是派生修订，可回退）；取代标 superseded。
    每一步写入日志（含回退所需的修订号）。"""
    from preference_write_guards import apply_supersede

    active = {u["id"]: u for u in repo.active_units()}
    receipts = []
    for plan in plans:
        old = active.get(plan["old_id"])
        if old is None:
            receipts.append({"pair_id": plan["pair_id"], "action": plan["action"], "skipped": "old_unit_not_active"})
            continue
        if plan["action"] == "supersede":
            receipt = apply_supersede(repo, {"action": "supersede", "old_id": old["id"], "old_revision": old["revision"],
                                             "reason": "preference_conflict:" + (plan.get("reason") or "")[:60]}, new_id=new_id)
            receipts.append({"pair_id": plan["pair_id"], "action": "supersede", **receipt})
            continue
        payload = {k: v for k, v in old.items() if k not in {"preference_audit", "status", "activated_at"}}
        gov = dict(payload.get("governance") or {})
        marks = list(gov.get("conflicts_with") or [])
        marks.append({"id": new_id, "status": "coexist" if plan["action"] == "coexist" else "pending", "decided_at": plan["at"]})
        gov["conflicts_with"] = marks
        payload["governance"] = gov
        if plan["action"] == "coexist":
            payload["applies_when"] = _append_condition(payload.get("applies_when"), plan["old_condition"])
        receipt = repo.write_derived_revision(old["id"], old["revision"], payload, reason="f4_conflict_" + plan["action"])
        receipts.append({"pair_id": plan["pair_id"], "action": plan["action"], "kind": "revision", **receipt})
    if log_path:
        path = Path(log_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for receipt in receipts:
                handle.write(json.dumps({"new_id": new_id, "at": dt.datetime.now(dt.timezone.utc).isoformat(), **receipt},
                                        ensure_ascii=False, default=str) + "\n")
    return receipts


def rollback_receipt(repo, receipt: dict) -> dict:
    """回退一条落地记录：派生修订停用并恢复上一修订；取代则恢复原审计。"""
    from preference_write_guards import rollback_supersede

    if receipt.get("action") == "supersede" and receipt.get("state") == "superseded":
        return rollback_supersede(repo, receipt)
    if receipt.get("kind") == "revision":
        return repo.restore_revision(receipt["unit_id"], from_revision=receipt["revision"],
                                     to_revision=receipt["previous_revision"],
                                     active_revision=receipt.get("previous_active_revision") or None)
    return {"skipped": True}


def queue_entries(plans: list[dict], new_id: str) -> dict[str, dict]:
    """待定冲突进复审队列（键 ``conflict:<新>:<旧>``）。"""
    entries = {}
    for plan in plans:
        if plan["action"] != "pending":
            continue
        entries[f"conflict:{new_id}:{plan['old_id']}"] = {
            "id": new_id, "status": CONFLICT_QUEUE_STATUS, "review_key": None, "text_sha256": None, "score": None, "scores": None,
            "reasons": [plan.get("reason") or "两条偏好互斥且证据不足以裁决", plan.get("note") or ""][:2],
            "missing": ["用户在两条之间的明确取舍，或能区分两者的适用条件（旧条目：" + str(plan["old_id"]) + "）"],
            "retryable": True, "queued_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    return entries


def check_new_candidate(new_unit: dict, existing: list[dict], cfg: dict, *, config: dict | None = None, auto_supersede: bool = False,
                        call=None, batch_size: int = 6) -> dict:
    """发布链路入口：预筛 → 模型裁决 → 计划。预筛没命中则不调模型。``BudgetPaused`` 原样抛出。"""
    config = config or load_config()
    pairs = candidate_pairs([new_unit], existing, config)
    if not pairs:
        return {"pairs": 0, "plans": []}
    cap = int(_cfg(config).get("max_pairs_per_candidate", 5))
    pairs = sorted(pairs, key=lambda p: -p["prefilter"]["shared_term_count"])[:cap]
    results = adjudicate(pairs, cfg, batch_size=batch_size, call=call)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    plans = []
    for pair in pairs:
        decision = results.get(pair["pair_id"]) or {"decision": "pending", "new_condition": "", "old_condition": "",
                                                    "reason": "model_returned_nothing"}
        if decision["decision"] == "no_conflict":
            continue
        plans.append({**plan_resolution(decision, auto_supersede=auto_supersede), "pair_id": pair["pair_id"],
                      "old_id": pair["old"]["id"], "at": now})
    return {"pairs": len(pairs), "plans": plans}


# ---- 只读回放 ------------------------------------------------------------------------------------

def replay(units: list[dict], config: dict | None = None, batch_size: int = 6) -> dict:
    """已生效偏好之间的预筛统计与词元估算。只读，不调模型。"""
    from collections import Counter

    config = config or load_config()
    pairs = all_pairs(units, config)
    stages = Counter()
    views = [view(u, config) for u in units]
    settings = _cfg(config)
    for i, a in enumerate(views):
        for b in views[i + 1:]:
            stages["all"] += 1
            if a["dimension"] != b["dimension"]:
                continue
            stages["same_dimension"] += 1
            if not _scope_intersects(a, b)[0]:
                continue
            stages["scope_ok"] += 1
            if len(a["terms"] & b["terms"]) < int(settings.get("min_shared_terms", 3)):
                continue
            stages["term_overlap"] += 1
            if _opposition(a, b, config):
                stages["opposition"] += 1
    per_unit = Counter()
    for p in pairs:
        per_unit[p["new"]["id"]] += 1
        per_unit[p["old"]["id"]] += 1
    kinds = Counter(h.split(":")[0] for p in pairs for h in p["prefilter"]["opposition"])
    return {"units": len(units), "stages": dict(stages), "pairs": len(pairs), "units_involved": len(per_unit),
            "max_pairs_one_unit": max(per_unit.values(), default=0), "opposition_kinds": dict(kinds),
            "model_estimate": estimate_tokens(pairs, batch_size),
            "pair_ids": [p["pair_id"] for p in pairs]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="已生效偏好之间的冲突预筛回放（只读，不调模型）")
    parser.add_argument("--db", required=True, help="guidance.sqlite3（只读打开；建议用副本）")
    parser.add_argument("--report", help="完整结果写到这个文件")
    args = parser.parse_args(argv)
    from preference_backfill import read_units

    units = read_units(args.db)
    result = replay(units)
    summary = {k: v for k, v in result.items() if k != "pair_ids"}
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    if args.report:
        Path(args.report).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
