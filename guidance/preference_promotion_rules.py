"""偏好升级与写入的三条确定性规则（WP-806，依据 7.0 后调研 R2）。每条挂独立开关，默认关；不调模型。

1. ``promotion_independent_evidence``：独立证据折算。同一会话的多次表达只算一次；两次证据间隔不足
   ``min_gap_hours`` 的只算一次；升“跨项目”要有至少两个不同项目的证据；升“全局”还要跨至少两类任务
   （证据里取不到任务类别字段，就不允许升全局）。不满足时不升，把“差什么”写进判定记录。
2. ``promotion_same_slot_check``：两条证据（或两条偏好）算同一条，必须槽位一致——约束对象相同、方向相同，
   两者都取自条目已有的结构化字段；字段缺失判“不确定”，不计作印证。方向相反的绝不合并、不互相印证，
   标为潜在冲突，交给 ``preference_conflicts`` 处理。向量相似度只可作粗筛，不在这里出现。
3. ``one_off_marker_scan``：原话含临时性指示词（或紧邻临时外因），而提取结果被标成长期/跨项目时，
   降为“仅本次/本会话”并记录命中词。原话含持久词时不降（与现有写入防线同一口径）。

本模块只放纯函数；接线在 ``preference_promotion``、``consolidate_units``、``publish_observation_guidance``。
"""
from __future__ import annotations

import datetime as dt
import re

from preference_governance import coerce_list, load_config
from preference_write_guards import HOLD_TEMPORARY, STABLE, _enduring_hit

SLOT_SAME, SLOT_OPPOSITE, SLOT_DIFFERENT, SLOT_UNCERTAIN = "same", "opposite", "different_object", "uncertain"


def _rules(config: dict | None) -> dict:
    return (config or load_config())["promotion_rules"]


# ---- 证据条目 ------------------------------------------------------------------------------------

def _first(sources: list[dict], fields: list[str]):
    for field in fields:
        for source in sources:
            value = source.get(field)
            if value not in (None, "", "unknown", [], {}):
                return value
    return None


def parse_time(value) -> dt.datetime | None:
    if value in (None, "", "unknown"):
        return None
    try:
        if isinstance(value, (int, float)):
            return dt.datetime.fromtimestamp(float(value), dt.timezone.utc)
        text = str(value).strip().replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(text)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def evidence_items(unit: dict, config: dict | None = None) -> list[dict]:
    """用户原话证据（assistant 说的不算）→ {session, project, task_class, at, host, memory_id, ref}。"""
    rules = _rules(config)
    items = []
    for ref in coerce_list(unit.get("evidence_refs")):
        if not isinstance(ref, dict) or ref.get("stored_role") not in (None, "user"):
            continue
        record = ref.get("source_record") if isinstance(ref.get("source_record"), dict) else {}
        sources = [record, ref]
        session = _first(sources, rules["session_fields"])
        items.append({
            "session": str(session) if session is not None else None,
            "project": _first(sources, rules["project_fields"]),
            "task_class": _first(sources, rules["task_class_fields"]),
            "at": parse_time(_first(sources, rules["time_fields"])),
            "memory_id": ref.get("memory_id") or ref.get("document_id"),
            "ref": ref,
        })
    return items


def count_independent(items: list[dict], config: dict | None = None) -> dict:
    """折算独立证据。返回 counted（算数的）与 collapsed（被合并掉的原因计数）。

    顺序：按时间升序；无时间的证据最后处理。一条要算数，必须 ①其会话此前没算过；②与上一条算数证据相隔
    不少于 ``min_gap_hours``。无时间的证据无法证明相隔足够，只在没有任何有时间的算数证据时算一次。
    """
    gap = dt.timedelta(hours=float(_rules(config)["min_gap_hours"]))
    ordered = sorted((i for i in items if i["at"]), key=lambda i: i["at"]) + [i for i in items if not i["at"]]
    counted: list[dict] = []
    seen_sessions: set[str] = set()
    collapsed = {"same_session": 0, "within_gap": 0, "unknown_time": 0}
    for item in ordered:
        if item["session"] and item["session"] in seen_sessions:
            collapsed["same_session"] += 1
            continue
        if item["at"] is None:
            if counted:
                collapsed["unknown_time"] += 1
                continue
        elif counted and counted[-1]["at"] is not None and item["at"] - counted[-1]["at"] < gap:
            collapsed["within_gap"] += 1
            continue
        counted.append(item)
        if item["session"]:
            seen_sessions.add(item["session"])
    return {"counted": counted, "collapsed": collapsed}


# ---- 槽位 ----------------------------------------------------------------------------------------

def _norm(value) -> str:
    return re.sub(r"[\s\W_]+", "", str(value or "").casefold())


def _scope_set(unit: dict, key: str) -> list[str]:
    gov = unit.get("governance") if isinstance(unit.get("governance"), dict) else {}
    scope = gov.get("scope") if isinstance(gov.get("scope"), dict) else {}
    legacy = unit.get("scope") if isinstance(unit.get("scope"), dict) else {}
    return sorted({_norm(v) for v in (scope.get(key) or legacy.get(key) or []) if _norm(v)})


def slot_of(item: dict, config: dict | None = None) -> dict:
    """条目的槽位 {object, direction, certain}。

    对象：优先取显式字段 ``slot_object``；没有时取 ``preference_kind`` 加作用域里的媒介/领域，且媒介与领域
    至少一个非空（只有 ``preference_kind`` 这种粗类别不足以说明“约束的是同一个东西”）。
    方向：``polarity`` 为 prefer/require → pos，avoid/forbid → neg；neutral 或缺失 → 不确定。
    """
    rules = _rules(config)
    obj = None
    explicit = _first([item], rules["slot_object_fields"])
    if explicit:
        obj = "slot:" + _norm(explicit)
    else:
        kind = _norm(item.get("preference_kind"))
        media, domains = _scope_set(item, "media"), _scope_set(item, "domains")
        if kind and (media or domains):
            obj = f"kind:{kind}|media:{','.join(media)}|domains:{','.join(domains)}"
    polarity = str(item.get("polarity") or "").casefold()
    direction = "pos" if polarity in rules["positive_polarities"] else "neg" if polarity in rules["negative_polarities"] else None
    return {"object": obj, "direction": direction, "certain": obj is not None and direction is not None}


def slot_relation(a: dict, b: dict, config: dict | None = None) -> str:
    """两条之间：same / opposite / different_object / uncertain。只看结构化字段，不看文字或向量相似度。"""
    sa, sb = slot_of(a, config), slot_of(b, config)
    if not (sa["certain"] and sb["certain"]):
        return SLOT_UNCERTAIN
    if sa["object"] != sb["object"]:
        return SLOT_DIFFERENT
    return SLOT_SAME if sa["direction"] == sb["direction"] else SLOT_OPPOSITE


def _evidence_slot_view(unit: dict, item: dict, config: dict | None) -> dict:
    """证据的槽位视图：证据引用自带的槽位字段优先，缺的沿用条目自身（提取器把它归在这条下）。"""
    ref = item["ref"]
    record = ref.get("source_record") if isinstance(ref.get("source_record"), dict) else {}
    view = dict(unit)
    for key in ("slot_object", "preference_kind", "polarity"):
        value = ref.get(key) or record.get(key)
        if value:
            view[key] = value
    return view


# ---- 升级判定 ------------------------------------------------------------------------------------

def evaluate_promotion(unit: dict, *, independent: bool, same_slot: bool, config: dict | None = None) -> dict:
    """返回 {counted, missing, potential_conflict, record}。``counted`` 是算数的证据条目；``missing`` 非空即不得升。"""
    config = config or load_config()
    rules = _rules(config)
    items = evidence_items(unit, config)
    missing: list[str] = []
    potential_conflict = False
    record: dict = {"rule": "wp806", "evidence_total": len(items)}
    eligible = items
    if same_slot:
        unit_slot = slot_of(unit, config)
        record["slot_certain"] = unit_slot["certain"]
        eligible, dropped = [], {SLOT_UNCERTAIN: 0, SLOT_DIFFERENT: 0, SLOT_OPPOSITE: 0}
        for item in items:
            relation = slot_relation(unit, _evidence_slot_view(unit, item, config), config)
            if relation == SLOT_SAME:
                eligible.append(item)
            else:
                dropped[relation] += 1
        record["slot_dropped"] = dropped
        if not unit_slot["certain"]:
            missing.append("slot_uncertain:object_or_direction_field_missing")
        if dropped[SLOT_OPPOSITE]:
            potential_conflict = True
            missing.append("potential_conflict:opposite_direction_evidence")
    counted = eligible
    if independent:
        result = count_independent(eligible, config)
        counted = result["counted"]
        record["collapsed"] = result["collapsed"]
        record["independent_count"] = len(counted)
        if len(counted) < 2:
            missing.append(f"need_two_independent_evidence:have_{len(counted)}")
        projects = sorted({str(i["project"]) for i in counted if i["project"]})
        record["projects"] = len(projects)
        if len(projects) < int(rules["min_projects"]):
            missing.append(f"need_cross_project:projects_{len(projects)}_of_{rules['min_projects']}")
        if unit.get("scope_level") == "global":
            classes = sorted({str(i["task_class"]) for i in counted if i["task_class"]})
            record["task_classes"] = len(classes)
            if len(classes) < int(rules["global_min_task_classes"]):
                missing.append(f"need_global_task_classes:classes_{len(classes)}_of_{rules['global_min_task_classes']}")
        record["target_level"] = "global" if unit.get("scope_level") == "global" else "cross_project"
    record["missing"] = list(missing)
    return {"counted": counted, "missing": missing, "potential_conflict": potential_conflict, "record": record}


def reason_category(missing_entry: str) -> str:
    """“need_cross_project:projects_1_of_2” → “need_cross_project”（回放脚本只输出这类类别）。"""
    return missing_entry.split(":", 1)[0]


# ---- 临时性指示词扫描 ----------------------------------------------------------------------------

def _scan_cfg(config: dict | None) -> dict:
    return (config or load_config())["one_off_scan"]


def scan_one_off(text: str, config: dict | None = None) -> dict:
    """扫描一句原话。返回 {hit, markers, kinds, suppressed}。

    原话含持久词（沿用 ``statement_patterns.enduring`` 与其否定窗口）时，整句不判临时（suppressed=enduring）。
    “先”类上下文词还要求没有惯常用语（``habit_words``）。
    """
    config = config or load_config()
    cfg = _scan_cfg(config)
    value = str(text or "")
    folded = value.casefold()
    markers: list[str] = []
    kinds: list[str] = []
    if _enduring_hit(value, config["statement_patterns"]):
        return {"hit": False, "markers": [], "kinds": [], "suppressed": "enduring"}
    for word in cfg["strong"]["plain_zh"]:
        if word.casefold() in folded:
            markers.append(word)
            kinds.append("strong")
    for pattern in cfg["strong"]["regex_en"]:
        found = re.search(pattern, value, re.I)
        if found:
            markers.append(found.group(0).casefold())
            kinds.append("strong")
    habit = any(word.casefold() in folded for word in cfg["context"]["habit_words"])
    if not habit:
        for pattern in cfg["context"]["regex_zh"] + cfg["context"]["regex_en"]:
            found = re.search(pattern, value, re.I)
            if found:
                markers.append(found.group(0))
                kinds.append("context")
    for pattern in cfg["cause"]["regex_zh"] + cfg["cause"]["regex_en"]:
        found = re.search(pattern, value, re.I)
        if found:
            markers.append(found.group(0))
            kinds.append("cause")
    return {"hit": bool(markers), "markers": markers, "kinds": sorted(set(kinds)),
            "suppressed": "habit_words" if habit and not markers else None}


def labeled_long_term(candidate: dict | None, guard: dict | None, config: dict | None = None) -> str | None:
    """提取结果是否被标成长期/跨项目；是则返回依据，否则 None。"""
    cfg = _scan_cfg(config)
    candidate = candidate or {}
    if guard and guard.get("action") == STABLE:
        return "guard_stable"
    if candidate.get("scope_level") in cfg["long_term_scope_levels"]:
        return "scope_level:" + str(candidate["scope_level"])
    if candidate.get("validity_kind") in cfg["long_term_validity_kinds"]:
        return "validity_kind:" + str(candidate["validity_kind"])
    return None


def downgrade_if_one_off(candidate: dict | None, guard: dict | None, quotes: list[str], config: dict | None = None) -> dict | None:
    """命中临时性指示词且提取结果标成长期/跨项目 → 返回降级后的裁决（仅本次/本会话），否则 None。

    多条原话时，只有“全部原话都带临时指示词”才降：只要有一条不带，说明有非临时的依据，不降。
    """
    config = config or load_config()
    label = labeled_long_term(candidate, guard, config)
    if not label or not quotes:
        return None
    scans = [scan_one_off(q, config) for q in quotes if q]
    if not scans or not all(s["hit"] for s in scans):
        return None
    markers = sorted({m for s in scans for m in s["markers"]})
    return {"action": HOLD_TEMPORARY, "scope": "session_only", "independence": None,
            "reasons": ["原话带临时性指示词，不记成长期/跨项目，降为仅本次/本会话：" + "、".join(markers[:6])],
            "one_off_scan": {"markers": markers, "kinds": sorted({k for s in scans for k in s["kinds"]}), "labeled_as": label}}
