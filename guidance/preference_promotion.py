"""情境层偏好的升级路径（EP 7.0.0 PRD F9 的后半句：出现第二个独立信号再升级；不弹确认）。

发布时拿不准的偏好先落情境层（``governance.tier=situational``）。这里提供“再来一个独立信号就升稳定层”的确定性判定：
用该偏好的用户原话证据（同一宿主同一天只算一次，跨宿主加权，规则同 ``preference_write_guards.independence``）；
开关 ``signal_affects_promotion`` 打开时，再把结果信号表里来源会话的信号也算进来。
升级只改 ``governance.tier``（派生修订，旧修订保留，按批日志可回退）；任何一步都不向用户提问、不阻塞。
任务局部（``task_local``）的偏好不升级。
"""
from __future__ import annotations

import datetime as dt
import json

import preference_promotion_rules as rules_mod
from preference_governance import coerce_list, load_config, switch
from preference_write_guards import independence, signals_from_locators
try:  # 机制触发计数（只记账）；桥没装到位时照常工作
    from mechanism_fire_bridge import fire as _fire
except ImportError:
    def _fire(*_args, **_kwargs):
        return None

PROMOTABLE_BASES = {"write_guard", "single_source_project", "legacy_project_scoped"}


def _host_from_path(path: str | None) -> str | None:
    value = str(path or "")
    for marker, host in (("/.codex/", "codex"), ("/.claude/", "claude-code"), ("antigravity", "antigravity"), (".gemini", "antigravity")):
        if marker in value:
            return host
    return None


def evidence_locators(unit: dict) -> list[dict]:
    """从偏好自带的证据引用里取（宿主，日期）：用户原话才算。"""
    out = []
    for ref in coerce_list(unit.get("evidence_refs")):
        if not isinstance(ref, dict) or ref.get("stored_role") not in (None, "user"):
            continue
        record = ref.get("source_record") if isinstance(ref.get("source_record"), dict) else {}
        host = ref.get("host") or _host_from_path(record.get("transcript_path") or ref.get("origin_witness_ref"))
        stamp = record.get("recorded_at") or ref.get("event_at") or ref.get("stored_at")
        out.append({"locatable": True, "role": "user", "host": host, "day": str(stamp)[:10] if stamp not in (None, "", "unknown") else None,
                    "memory_id": ref.get("memory_id") or ref.get("document_id")})
    return out


def _host_of(ref: dict) -> str | None:
    record = ref.get("source_record") if isinstance(ref.get("source_record"), dict) else {}
    return ref.get("host") or _host_from_path(record.get("transcript_path") or ref.get("origin_witness_ref"))


def _day_of(item: dict) -> str | None:
    return item["at"].date().isoformat() if item.get("at") else None


def plan_promotions(units: list[dict], *, extra_signals: dict[str, list[dict]] | None = None, config: dict | None = None) -> list[dict]:
    """情境层条目里，现在已有第二个独立信号的，给出升级计划。``extra_signals``：条目 id → 额外信号（结果信号）。"""
    config = config or load_config()
    independent_on = switch("promotion_independent_evidence", config)
    slot_on = switch("promotion_same_slot_check", config)
    plan = []
    for unit in units:
        gov = unit.get("governance") if isinstance(unit.get("governance"), dict) else {}
        if gov.get("tier") != "situational" or gov.get("tier_basis") not in PROMOTABLE_BASES or unit.get("nature") == "task_local":
            continue
        explicit = unit.get("nature") in {"explicit_requirement", "declared_preference"}
        locators = evidence_locators(unit)
        rules = None
        if independent_on or slot_on:  # WP-806：独立证据折算 / 同槽位检查（默认关；关着时这一段完全不执行）
            rules = rules_mod.evaluate_promotion(unit, independent=independent_on, same_slot=slot_on, config=config)
            locators = [{"locatable": True, "role": "user", "host": _host_of(item["ref"]), "day": _day_of(item),
                         "memory_id": item["memory_id"]} for item in rules["counted"]]
        signals = signals_from_locators(locators, explicit) + list((extra_signals or {}).get(unit["id"], []))
        verdict = independence(signals, config)
        # A preference still tied to named projects stays situational however many signals it has:
        # two requests inside the same line of project work are not evidence that it holds everywhere.
        project_bound = bool(((gov.get("scope") or {}).get("project_ids")) or [])
        row = {"id": unit["id"], "revision": unit["revision"], "promote": verdict["promote"] and not project_bound,
               "score": verdict["score"], "groups": verdict["groups"], "hosts": verdict["hosts"],
               "anchored": verdict["anchored"], "from_basis": gov.get("tier_basis"),
               "held_back": "project_bound" if (verdict["promote"] and project_bound) else None}
        if rules is not None:
            row["rules"] = rules["record"]
            row["potential_conflict"] = rules["potential_conflict"]
            blocked = bool(rules["missing"] and row["promote"])
            if independent_on:
                _fire("pref_promotion_independent_evidence", blocked, host="background")
            if slot_on:
                _fire("pref_promotion_same_slot_check", blocked or bool(rules["potential_conflict"]), host="background")
            if rules["missing"]:
                row["promote"] = False
                row["held_back"] = row["held_back"] or ("rules:" + rules["missing"][0])
        plan.append(row)
    return plan


def apply_promotions(repo, units_by_id: dict, plan: list[dict], work, *, batch_size: int = 20) -> dict:
    """只升级 ``promote`` 为真的条目：写派生修订，tier=stable，旧层级留在 ``tier_history``。"""
    state = work.load()
    done = set(state["done"])
    todo = [row for row in plan if row["promote"] and row["id"] not in done]
    applied = []
    held = [row for row in plan if row.get("rules") and row.get("rules", {}).get("missing") and row["id"] not in done]
    if held:  # WP-806：不升的条目也留一份“差什么”的判定记录（只记 id 与原因类别，不含偏好原文）
        work.root.mkdir(parents=True, exist_ok=True)  # 单独的文件，不进批日志（批日志是回退清单，只放真正写了库的修订）
        with (work.root / "promotion-held.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": dt.datetime.now(dt.timezone.utc).isoformat(),
                                     "items": [{"id": r["id"], "missing": r["rules"]["missing"]} for r in held]}, ensure_ascii=False) + "\n")
    for index in range(0, len(todo), batch_size):
        batch = todo[index:index + batch_size]
        batch_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + f"-promote-{index // batch_size:03d}"
        records = []
        for row in batch:
            unit = units_by_id[row["id"]]
            payload = {k: v for k, v in unit.items() if not k.startswith("_")}
            gov = dict(payload.get("governance") or {})
            gov["tier_history"] = list(gov.get("tier_history") or []) + [{"tier": gov.get("tier"), "basis": gov.get("tier_basis"),
                                                                           "until": dt.datetime.now(dt.timezone.utc).isoformat()}]
            gov.update(tier="stable", tier_basis="second_independent_signal", promotion={"score": row["score"], "groups": row["groups"], "hosts": row["hosts"]})
            if row.get("rules"):  # WP-806：规则打开时，把算数证据与折算情况写进判定记录
                gov["promotion"]["rules"] = row["rules"]
            payload["governance"] = gov
            receipt = repo.write_derived_revision(row["id"], row["revision"], payload, reason="f9_promote_second_signal")
            records.append({"kind": "revision", **receipt})
            done.add(row["id"])
            work.append_record(batch_id, records[-1])
            state["done"] = sorted(done)
            work.save(state)
        state["done"] = sorted(done)
        work.save(state)
        applied.append({"batch_id": batch_id, "count": len(records)})
    return {"applied_batches": applied}


def outcome_extra_signals(units: list[dict], config: dict | None = None) -> dict[str, list[dict]]:
    """开关 ``signal_affects_promotion`` 打开时：来源会话在结果信号表里的信号也算独立信号。关着返回空。"""
    config = config or load_config()
    if not switch("signal_affects_promotion", config):
        return {}
    import preference_signals as outcome

    out = {}
    for unit in units:
        found = outcome.read_signals(outcome.session_ids_from_refs(unit.get("evidence_refs")))
        extra = outcome.signals_for_guard(found, config)
        if extra:
            out[unit["id"]] = extra
    return out
