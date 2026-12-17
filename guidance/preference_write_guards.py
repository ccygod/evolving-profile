"""偏好写入的三道防线、信号定权、冲突处理与分层落点（EP 7.0.0 M3，PRD F1/F2/F4/F9）。

- F1 三道防线：一次性指令不升格；带“暂时/这次/先这样”的不记成永久；推断型偏好（非用户明说）要两个独立信号才升格
  （同一宿主同一天只算一次，跨宿主加权）。
- F2 信号按修复成本定权：权重表在 ``preference_governance.json`` 的 ``signal_weights``，并写进偏好证据
  （``confidence_inputs.signal_weights``）里可见。对话类结果信号误报约 10%–20%，只当线索，不能单独作为升格依据。
- F4 冲突：先看能否条件并存（不同项目/媒介/领域各自成立），不能并存才取代；取代保留旧条目并标记，可回退。
- F9 拿不准的先落情境层（按项目），出现第二个独立信号再升稳定层；不弹确认、不阻塞。

这些都是确定性规则，不调模型；只影响今后新发布的偏好（开关 ``write_guards``，默认开，可关）。
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
import re
import sqlite3

from preference_governance import load_config, _hits

STABLE, SITUATIONAL = "stable", "situational"
REJECT_ONE_OFF, HOLD_TEMPORARY = "reject_one_off", "hold_temporary"


_CLAUSE_BREAK = re.compile(r"[，。,;；!！?？\n]")


def _enduring_hit(text: str, patterns: dict) -> bool:
    """持久词命中且不在否定里：“不是以后都这样”“并非一直如此”“not always”里的持久词不算持久信号。"""
    value = str(text or "").casefold()
    negations = [str(n).casefold() for n in patterns.get("negation_prefixes") or []]
    window = int(patterns.get("negation_window_chars", 4))
    for word in patterns["enduring"]:
        word = str(word)
        is_regex = any(ch in word for ch in "[]+*?")
        for match in re.finditer(word if is_regex else re.escape(word.casefold()), value, re.I):
            before = _CLAUSE_BREAK.split(value[max(0, match.start() - window):match.start()])[-1]
            if not (negations and any(n in before for n in negations)):
                return True
    return False


def assess_statement(text: str, config: dict | None = None) -> dict:
    config = config or load_config()
    patterns = config["statement_patterns"]
    return {"temporary": bool(_hits(text, patterns["temporary"])), "enduring": _enduring_hit(text, patterns),
            "one_off": bool(_hits(text, patterns["one_off"]))}


def signal_weight(signal_type: str, config: dict | None = None) -> dict:
    config = config or load_config()
    row = config["signal_weights"].get(signal_type) or config["signal_weights"]["inferred"]
    return {"type": signal_type, "weight": float(row["weight"]), "can_promote_alone": bool(row["can_promote_alone"]),
            "label": row.get("label", signal_type)}


def independence(signals: list[dict], config: dict | None = None) -> dict:
    """独立信号打分。``signals``：[{type, host, day, ...}]。同一 (宿主, 日期) 一组只取最高权重；跨宿主加权。"""
    config = config or load_config()
    rules = config["independence"]
    groups: dict[tuple, dict] = {}
    for signal in signals:
        weighted = signal_weight(str(signal.get("type") or "inferred"), config)
        key = (signal.get("host") or "unknown", signal.get("day") or "unknown")
        if key not in groups or weighted["weight"] > groups[key]["weight"]:
            groups[key] = {**weighted, "host": key[0], "day": key[1]}
    hosts = {key[0] for key in groups if key[0] != "unknown"}
    score = sum(row["weight"] for row in groups.values()) + float(rules["cross_host_bonus"]) * max(0, len(hosts) - 1)
    anchored = any(row["can_promote_alone"] for row in groups.values())
    return {"score": round(score, 3), "groups": len(groups), "hosts": sorted(hosts), "anchored": anchored,
            "promote": anchored and len(groups) >= 2 and score >= float(rules["promote_threshold"]),
            "signal_weights": sorted(groups.values(), key=lambda row: -row["weight"])}


def guard_candidate(*, explicit: bool, quotes: list[str], signals: list[dict], config: dict | None = None) -> dict:
    """新偏好的写入裁决：拒（一次性）/ 不记永久（临时）/ 情境层 / 稳定层。

    ``explicit``：用户明说的偏好（非推断）；``quotes``：支持它的用户原话；``signals``：独立信号。
    """
    config = config or load_config()
    assessed = [assess_statement(q, config) for q in quotes if q]
    enduring = any(a["enduring"] for a in assessed)
    if assessed and all(a["one_off"] for a in assessed) and not enduring:
        return {"action": REJECT_ONE_OFF, "reasons": ["来源原话都是一次性指令，不升格为偏好"], "independence": None}
    if assessed and any(a["temporary"] for a in assessed) and not enduring:
        return {"action": HOLD_TEMPORARY, "reasons": ["来源原话带“暂时/这次/先这样”，不记成永久偏好（只在当次会话有效）"],
                "independence": None}
    score = independence(signals, config)
    if explicit and enduring:
        return {"action": STABLE, "reasons": ["用户明说长期有效"], "independence": score}
    if score["promote"]:
        return {"action": STABLE, "reasons": ["有两个以上独立信号（同宿主同日只算一次）"], "independence": score}
    reason = "推断型偏好只有一个独立信号" if not explicit else "用户明说但未说明长期有效，且只有一个独立信号"
    return {"action": SITUATIONAL, "reasons": [reason + "，先落情境层，出现第二个独立信号再升稳定层"], "independence": score}


def signals_from_locators(locators: list[dict], explicit: bool) -> list[dict]:
    """把证据预检的来源定位转成信号：用户明说算 explicit_statement，推断来的用户原话算 inferred。"""
    kind = "explicit_statement" if explicit else "inferred"
    return [{"type": kind, "host": row.get("host"), "day": row.get("day"), "source": "evidence:" + str(row.get("memory_id"))}
            for row in locators if row.get("locatable") and row.get("role") == "user"]


def outcome_signals(db_path: str | Path, session_ids: list[str]) -> list[dict]:
    """只读读取结果信号表（``eval/outcome-signals/signals.sqlite``）里这些会话的信号，作线索用。"""
    path = Path(db_path)
    if not session_ids or not path.exists():
        return []
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = db.execute(
            "SELECT type, host, session_id, at, confidence FROM signals WHERE session_id IN (%s)" % ",".join("?" * len(session_ids)),
            tuple(session_ids)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        db.close()
    return [{"type": row[0], "host": row[1], "session_id": row[2], "day": str(row[3] or "")[:10] or None,
             "confidence": row[4], "source": "outcome_signals"} for row in rows]


# ---- 冲突：条件并存或取代 ----------------------------------------------------------------------

def _norm(text: str) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", str(text or "").casefold())


def _scope(unit: dict) -> dict:
    gov = unit.get("governance") if isinstance(unit.get("governance"), dict) else {}
    scope = gov.get("scope") or {}
    legacy = unit.get("scope") if isinstance(unit.get("scope"), dict) else {}
    return {key: set(scope.get(key) or legacy.get(key) or []) for key in ("project_ids", "media", "domains")}


def resolve_conflict(new: dict, old: dict) -> dict:
    """新旧偏好冲突的裁决。不是“最新的盖掉旧的”：能条件并存（项目/媒介/领域互不相交）就并存，
    不能并存才取代，取代保留旧条目并给出回退所需信息。"""
    if _norm(new.get("text")) == _norm(old.get("text")):
        return {"action": "duplicate", "reason": "正文相同", "old_id": old.get("id")}
    a, b = _scope(new), _scope(old)
    for key, label in (("project_ids", "不同项目"), ("media", "不同媒介"), ("domains", "不同领域")):
        if a[key] and b[key] and not a[key] & b[key]:
            return {"action": "coexist", "reason": label + "各自成立", "condition": key, "old_id": old.get("id"),
                    "new_scope": sorted(a[key]), "old_scope": sorted(b[key])}
    return {"action": "supersede", "reason": "作用域重叠且主张矛盾，新条目取代旧条目（旧条目保留并标记，可回退）",
            "old_id": old.get("id"), "old_revision": old.get("revision"),
            "rollback": {"unit_id": old.get("id"), "revision": old.get("revision"),
                         "previous_audit": (old.get("preference_audit") or {}).get("state")}}


def apply_supersede(repo, decision: dict, *, new_id: str) -> dict:
    """执行取代：只改旧条目的审计状态为 superseded（不删、不改正文），返回回退凭据。"""
    if decision.get("action") != "supersede":
        raise ValueError("not_a_supersede_decision")
    previous = next((row for row in repo.unit_audits()
                     if row["unit_id"] == decision["old_id"] and row["revision"] == decision["old_revision"]), None)
    result = repo.mark_unit_superseded(decision["old_id"], decision["old_revision"], superseded_by=new_id,
                                       reason="preference_conflict:" + decision["reason"][:80], authority="preference_write_guard")
    return {**result, "rollback_audit": previous["audit"] if previous else None,
            "at": dt.datetime.now(dt.timezone.utc).isoformat()}


def rollback_supersede(repo, receipt: dict) -> dict:
    """回退一次取代：恢复旧条目原审计（没有原审计则恢复为待复核，不会静默放行）。"""
    audit = receipt.get("rollback_audit") or {"state": "needs_review", "reason": "supersede_rolled_back_without_prior_audit"}
    repo.set_unit_audit(receipt["unit_id"], receipt["revision"], audit)
    return {"state": audit.get("state"), "unit_id": receipt["unit_id"], "revision": receipt["revision"]}
