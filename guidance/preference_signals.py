"""结果信号按修复成本定权，合入偏好证据（EP 7.0.0 PRD F2）。

发布（及重评）一条偏好时，用它的来源会话去结果信号表（``eval/outcome-signals/signals.sqlite``，只读）
找对应信号：用户直接改稿（最强）> 明确纠正 > 返工（提交回退/改动丢弃）> 重问/同文件反复编辑 > 沉默接受（最弱）。
权重表在 ``preference_governance.json`` 的 ``signal_weights``，类型映射在 ``outcome_signal_map``。

只增加证据字段（``confidence_inputs.outcome_signals``），不改变通过与否的判定；信号表不存在或对不上时返回空、
行为与之前完全一致。开关 ``signal_evidence_merge``（默认开）；``signal_affects_promotion``（默认关）才会让这些信号参与
稳定层/情境层的独立信号打分（仍不影响通过与否）。

信号表里没有“用户直接改稿”类型的行（当前抽取器未产出）；映射表预留了 ``user_edit`` / ``explicit_correction``。
本模块只读 sqlite（``mode=ro``），不引用 host-adapter 代码，不调模型。
"""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3

from preference_governance import coerce_list, load_config

STATE_ROOT = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT", str(Path.home() / ".evolving-profile")))
SCHEMA = "ep.preference-outcome-signals.v1"
STRENGTH_ORDER = ("user_edit", "explicit_correction", "correction", "rework", "explicit_positive", "reask", "edit_churn",
                  "suspected_correction", "silent_acceptance")


def default_db_path() -> Path:
    return Path(os.environ.get("EP_OUTCOME_SIGNALS_DB") or (STATE_ROOT / "eval" / "outcome-signals" / "signals.sqlite"))


def session_ids_from_metadata(meta) -> list[str]:
    """记忆元数据里的 ``session_ids``（逗号分隔，或列表）与单个 ``session_id``。"""
    if not isinstance(meta, dict):
        return []
    out: list[str] = []
    for key in ("session_ids", "session_id"):
        raw = meta.get(key)
        parts = raw if isinstance(raw, list) else str(raw or "").split(",")
        out += [str(p).strip() for p in parts if str(p).strip() and str(p).strip() != "None"]
    return out


def session_ids_from_refs(refs) -> list[str]:
    out: list[str] = []
    for ref in coerce_list(refs):
        if isinstance(ref, dict):
            record = ref.get("source_record") if isinstance(ref.get("source_record"), dict) else {}
            if record.get("session_id"):
                out.append(str(record["session_id"]))
    return out


def _connect(db_path):
    path = Path(db_path) if db_path else default_db_path()
    if not path.exists():
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def read_signals(session_ids, db_path=None) -> dict:
    """这些会话在信号表里的信号行，以及“已抽取过、0 条信号”的会话（沉默接受）。表不存在/读失败返回空。"""
    ids = sorted({str(s) for s in session_ids if s})
    empty = {"rows": [], "silent_sessions": []}
    db = _connect(db_path)
    if db is None or not ids:
        return empty
    marks = ",".join("?" * len(ids))
    try:
        rows = db.execute(f"SELECT type, host, session_id, at, confidence, id FROM signals WHERE session_id IN ({marks})", ids).fetchall()
        processed = {r[0]: r[1] for r in db.execute(f"SELECT session_id, signals FROM sources WHERE session_id IN ({marks})", ids).fetchall()}
    except sqlite3.Error:
        return empty
    finally:
        db.close()
    with_signals = {r[2] for r in rows}
    return {"rows": [{"type": r[0], "host": r[1], "session_id": r[2], "day": str(r[3] or "")[:10] or None,
                      "confidence": r[4], "signal_id": r[5]} for r in rows],
            "silent_sessions": sorted(s for s, n in processed.items() if not n and s not in with_signals)}


def evidence_block(found: dict, config: dict | None = None) -> dict | None:
    """把读到的信号折成证据块：每类型计数与权重、最强信号、按（宿主，日期）分组取最高权重后的合计。没有任何可计权信号返回 None。"""
    config = config or load_config()
    mapping, weights = config.get("outcome_signal_map") or {}, config["signal_weights"]
    by_type: dict[str, dict] = {}
    groups: dict[tuple, dict] = {}
    ignored: dict[str, int] = {}

    def add(kind, host, day, sid):
        row = weights.get(kind)
        if not row:
            return
        entry = by_type.setdefault(kind, {"count": 0, "weight": float(row["weight"]), "label": row.get("label", kind)})
        entry["count"] += 1
        key = (host or "unknown", day or "unknown")
        if key not in groups or entry["weight"] > groups[key]["weight"]:
            groups[key] = {"type": kind, "weight": entry["weight"], "host": key[0], "day": key[1]}

    for row in found["rows"]:
        kind = mapping.get(row["type"])
        if kind is None:
            ignored[row["type"]] = ignored.get(row["type"], 0) + 1
            continue
        add(kind, row["host"], row["day"], row["session_id"])
    for sid in found["silent_sessions"]:
        add("silent_acceptance", None, None, sid)
    if not by_type:
        return None
    strongest = next(k for k in STRENGTH_ORDER if k in by_type)
    return {"schema": SCHEMA, "sessions_with_signals": len({r["session_id"] for r in found["rows"]}),
            "silent_sessions": len(found["silent_sessions"]),
            "by_type": by_type, "strongest": strongest, "strongest_weight": by_type[strongest]["weight"],
            "total_weight": round(sum(g["weight"] for g in groups.values()), 3), "groups": len(groups),
            "ignored_types": ignored, "effect_on_verdict": "none",
            "note": "按修复成本定权：用户改稿 > 明确纠正 > 返工 > 重问/反复编辑 > 沉默接受；只作证据，不改变通过与否"}


def signals_for_guard(found: dict, config: dict | None = None) -> list[dict]:
    """给 ``guard_candidate`` 的独立信号（只有开关 ``signal_affects_promotion`` 打开时才会被使用）。"""
    config = config or load_config()
    mapping = config.get("outcome_signal_map") or {}
    out = [{"type": mapping[r["type"]], "host": r["host"], "day": r["day"], "source": "outcome:" + str(r["signal_id"])}
           for r in found["rows"] if mapping.get(r["type"])]
    return out


def attach_to_proposal(proposal: dict, session_ids, *, db_path=None, config: dict | None = None) -> tuple[dict, dict | None]:
    """发布前把信号证据写进 proposal 的 ``confidence_inputs.outcome_signals``。对不上则原样返回。"""
    config = config or load_config()
    found = read_signals(session_ids, db_path)
    block = evidence_block(found, config)
    if block is None:
        return proposal, None
    merged = {**(proposal.get("confidence_inputs") or {}), "outcome_signals": block}
    return {**proposal, "confidence_inputs": merged}, block


def link_units(units: list[dict], memory_sessions: dict[str, list[str]], *, db_path=None, config: dict | None = None) -> dict:
    """只读回放：已生效偏好里有多少条能对上信号、各类型几条。``memory_sessions``：记忆 id → 会话 id 列表。"""
    from collections import Counter

    config = config or load_config()
    per_unit, by_type, strongest, rows = {}, Counter(), Counter(), []
    for unit in units:
        sessions = set(session_ids_from_refs(unit.get("evidence_refs")))
        for ref in coerce_list(unit.get("evidence_refs")):
            if isinstance(ref, dict):
                sessions |= set(memory_sessions.get(str(ref.get("memory_id")), []))
        block = evidence_block(read_signals(sessions, db_path), config)
        rows.append({"id": unit["id"], "sessions": len(sessions), "linked": block is not None})
        if block:
            per_unit[unit["id"]] = block
            strongest[block["strongest"]] += 1
            for kind, entry in block["by_type"].items():
                by_type[kind] += 1  # 含该类型的偏好条数
    return {"units": len(units), "with_sessions": sum(1 for r in rows if r["sessions"]), "linked": len(per_unit),
            "units_by_type": dict(by_type), "units_by_strongest": dict(strongest), "per_unit": per_unit}


def main(argv=None) -> int:
    """只读回放：已生效偏好里有多少条能对上结果信号。来源会话取自证据 source_record 与来源记忆的元数据（本机 API 只读 GET）。"""
    import argparse
    import json
    import urllib.parse

    import preference_backfill as bf

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--config", required=True, help="guidance-v1.json（取 registry 路径与 bank_id）")
    parser.add_argument("--db", help="覆盖 registry 路径（建议用副本）")
    parser.add_argument("--signals-db", help="结果信号表路径（默认状态目录里的 eval/outcome-signals/signals.sqlite）")
    parser.add_argument("--no-api", action="store_true", help="不取来源记忆元数据，只用证据里自带的会话号")
    parser.add_argument("--report", help="完整结果写到这个文件")
    args = parser.parse_args(argv)
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    units = bf.read_units(args.db or cfg["registry"])
    sessions: dict[str, list[str]] = {}
    if not args.no_api:
        for unit in units:
            for ref in coerce_list(unit.get("evidence_refs")):
                mid = ref.get("memory_id") if isinstance(ref, dict) else None
                if mid and mid != "None" and mid not in sessions:
                    memory = bf.http_get("/v1/default/banks/" + urllib.parse.quote(cfg["bank_id"], safe="") + "/memories/"
                                         + urllib.parse.quote(str(mid), safe=""))
                    sessions[mid] = session_ids_from_metadata((memory or {}).get("metadata"))
    result = link_units(units, sessions, db_path=args.signals_db)
    print(json.dumps({k: v for k, v in result.items() if k != "per_unit"}, ensure_ascii=False, indent=1))
    if args.report:
        Path(args.report).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
