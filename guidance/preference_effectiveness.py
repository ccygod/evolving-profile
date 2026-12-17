"""偏好有效性验证的数据接口（EP 7.0.0 PRD F10 的只读部分）。

F10 的完整验收是“每条高频偏好有有它/没它的对照结果”，依赖离线配对重放（K1）；目前配对重放是 0 对，所以这里只做接口：
把“偏好被注入的轮次”与“该轮事后信号”关联起来，输出每条偏好被注入几次、其后被纠正几次。

数据来源（全部只读）：
- 注入记录：``audit/guidance-entry-receipts/*.json``（每次偏好入口检查一份，含 ``request.check_id``、``session_id``、
  实际给出的 ``result.stable_profile[].id`` 与 ``model_sections[].guidance_refs[].id``）。
  ``audit/turn-traces/*.jsonl`` 的 ``injected_ids`` 是记忆召回条目，不含偏好 id，只用来交叉核对该轮 check_id 存在。
- 事后信号：``eval/outcome-signals/signals.sqlite``。严格关联用 ``check_id`` 相等；宽松关联用同会话、
  信号时间落在该次注入到同会话下一次注入之间。两种分开报，结论只看严格关联。

样本不足（被注入轮次 < ``min_n``）时只给 n 与计数，``conclusion`` 为空，不出“有效/无效”的结论；
即使样本够，也只给描述性比率与整体基线，不做因果解释（没有“没它”的对照）。
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import glob
import json
import os
from pathlib import Path
import sqlite3
import sys

STATE_ROOT = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT", str(Path.home() / ".evolving-profile")))
CORRECTION_TYPES = ("correction", "explicit_correction", "user_edit")
SOFT_TYPES = ("suspected_correction", "reask", "edit_churn", "commit_reverted", "change_discarded")
DEFAULT_MIN_N = 20
ALWAYS_ON_SHARE = 0.9
SCHEMA = "ep.preference-effectiveness.v1"


def injected_ids(receipt: dict) -> set[str]:
    """这次入口检查实际给出的偏好 id：stable_profile 与 model_sections 的引用（不含只是候选的）。"""
    result = receipt.get("result") if isinstance(receipt.get("result"), dict) else {}
    ids = {str(x["id"]) for x in result.get("stable_profile") or [] if isinstance(x, dict) and x.get("id")}
    for section in result.get("model_sections") or []:
        for ref in (section.get("guidance_refs") if isinstance(section, dict) else None) or []:
            if isinstance(ref, dict) and ref.get("id"):
                ids.add(str(ref["id"]))
    return ids


def load_injections(receipts_dir: str | Path | None = None) -> list[dict]:
    """每个 check_id 一条（同一 check_id 多份回执合并 id）。读不了的文件跳过。"""
    root = Path(receipts_dir) if receipts_dir else STATE_ROOT / "audit" / "guidance-entry-receipts"
    merged: dict[str, dict] = {}
    for path in glob.glob(str(root / "*.json")):
        try:
            receipt = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        check = (receipt.get("request") or {}).get("check_id") or receipt.get("hook_invocation_id")
        if not check:
            continue
        row = merged.setdefault(str(check), {"check_id": str(check), "session_id": receipt.get("session_id"),
                                             "at": receipt.get("at"), "ids": set()})
        row["ids"] |= injected_ids(receipt)
        if receipt.get("at") and (not row["at"] or receipt["at"] < row["at"]):
            row["at"] = receipt["at"]
    return sorted(merged.values(), key=lambda r: (str(r["session_id"]), str(r["at"])))


def load_signals(db_path: str | Path | None = None) -> list[dict]:
    path = Path(db_path) if db_path else STATE_ROOT / "eval" / "outcome-signals" / "signals.sqlite"
    if not path.exists():
        return []
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        rows = db.execute("SELECT id, type, session_id, check_id, at FROM signals").fetchall()
        db.close()
    except sqlite3.Error:
        return []
    return [{"signal_id": r[0], "type": r[1], "session_id": r[2], "check_id": r[3], "at": r[4]} for r in rows]


def trace_check_ids(traces_dir: str | Path | None = None) -> set[str]:
    root = Path(traces_dir) if traces_dir else STATE_ROOT / "audit" / "turn-traces"
    out: set[str] = set()
    for path in glob.glob(str(root / "*.jsonl")):
        try:
            for line in Path(path).read_text(encoding="utf-8").splitlines():
                try:
                    check = json.loads(line).get("check_id")
                except ValueError:
                    continue
                if check:
                    out.add(str(check))
        except OSError:
            continue
    return out


def link(injections: list[dict], signals: list[dict]) -> dict[str, dict]:
    """check_id → {strict: [signal...], window: [signal...]}。窗口关联只收没有 check_id 的信号。"""
    by_check = {row["check_id"]: {"strict": [], "window": []} for row in injections}
    by_session: dict[str, list[dict]] = defaultdict(list)
    for row in injections:
        by_session[str(row["session_id"])].append(row)
    for signal in signals:
        if signal["check_id"] and signal["check_id"] in by_check:
            by_check[signal["check_id"]]["strict"].append(signal)
        elif not signal["check_id"] and signal["session_id"] and signal["at"]:
            turns = by_session.get(str(signal["session_id"]), [])
            earlier = [t for t in turns if t["at"] and t["at"] <= signal["at"]]
            if earlier:  # 落在该次注入之后、同会话下一次注入之前
                by_check[earlier[-1]["check_id"]]["window"].append(signal)
    return by_check


def _counts(signals: list[dict]) -> dict:
    kinds = Counter(s["type"] for s in signals)
    return {"corrected": sum(kinds[t] for t in CORRECTION_TYPES), "soft": sum(kinds[t] for t in SOFT_TYPES),
            "by_type": dict(kinds)}


def effectiveness(injections: list[dict], signals: list[dict], *, min_n: int = DEFAULT_MIN_N, trace_ids: set[str] | None = None) -> dict:
    """每条偏好：被注入几轮（n）、其中几轮事后被纠正（严格 / 宽松）。样本不足不出结论。"""
    linked = link(injections, signals)
    per: dict[str, dict] = {}
    all_turns = len(injections)
    base_corrected = sum(1 for row in injections if _counts(linked[row["check_id"]]["strict"])["corrected"])
    for row in injections:
        for unit_id in row["ids"]:
            slot = per.setdefault(unit_id, {"id": unit_id, "injected_turns": 0, "turns_with_strict_signal": 0, "strict_corrected_turns": 0,
                                            "window_corrected_turns": 0, "strict_by_type": Counter(), "sessions": set()})
            slot["injected_turns"] += 1
            slot["sessions"].add(row["session_id"])
            strict, window = _counts(linked[row["check_id"]]["strict"]), _counts(linked[row["check_id"]]["window"])
            slot["turns_with_strict_signal"] += bool(strict["by_type"])
            slot["strict_corrected_turns"] += bool(strict["corrected"])
            slot["window_corrected_turns"] += bool(window["corrected"])
            slot["strict_by_type"].update(strict["by_type"])
    baseline = round(base_corrected / all_turns, 4) if all_turns else None
    rows = []
    for slot in per.values():
        n = slot["injected_turns"]
        row = {"id": slot["id"], "n": n, "sessions": len(slot["sessions"]), "strict_corrected_turns": slot["strict_corrected_turns"],
               "window_corrected_turns": slot["window_corrected_turns"], "turns_with_strict_signal": slot["turns_with_strict_signal"],
               "strict_by_type": dict(slot["strict_by_type"]), "sufficient": n >= min_n,
               "turn_share": round(n / all_turns, 4) if all_turns else None, "always_on": bool(all_turns) and n / all_turns >= ALWAYS_ON_SHARE}
        if row["always_on"]:
            row["note_always_on"] = "几乎每轮都注入，没有“没注入”的轮次可对照，比率与整体基线必然接近"
        if n >= min_n:
            row["corrected_rate"] = round(slot["strict_corrected_turns"] / n, 4)
            row["baseline_rate_all_turns"] = baseline
            row["conclusion"] = None
            row["note"] = "只有描述性比率与整体基线；没有“没它”的配对对照，不能解释为这条偏好有效或无效"
        else:
            row["conclusion"] = None
            row["note"] = f"样本不足（n={n} < {min_n}），不出结论"
        rows.append(row)
    rows.sort(key=lambda r: (-r["n"], r["id"]))
    signals_with_check = [s for s in signals if s["check_id"]]
    matched = sum(1 for s in signals_with_check if s["check_id"] in linked)
    return {"schema": SCHEMA, "min_n": min_n, "injection_turns": all_turns,
            "turns_with_preferences": sum(1 for r in injections if r["ids"]),
            "units_injected": len(rows), "units_sufficient": sum(1 for r in rows if r["sufficient"]),
            "units_always_on": sum(1 for r in rows if r["always_on"]),
            "units_sufficient_and_not_always_on": sum(1 for r in rows if r["sufficient"] and not r["always_on"]),
            "signals": len(signals), "signals_with_check_id": len(signals_with_check), "signals_matched_strictly": matched,
            "baseline_corrected_rate_all_turns": baseline,
            "check_ids_also_in_turn_traces": (len({r["check_id"] for r in injections} & trace_ids) if trace_ids is not None else None),
            "paired_replay": {"pairs": 0, "note": "离线配对重放（K1）还没有数据，有它/没它的对照结果缺失；本接口只提供关联统计"},
            "units": rows}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="偏好有效性验证的数据接口（只读）：每条偏好被注入几轮、其后被纠正几轮")
    parser.add_argument("--receipts-dir")
    parser.add_argument("--signals-db")
    parser.add_argument("--traces-dir")
    parser.add_argument("--min-n", type=int, default=DEFAULT_MIN_N)
    parser.add_argument("--top", type=int, default=15, help="终端只列注入最多的前 N 条")
    parser.add_argument("--json", help="完整结果写到这个文件")
    args = parser.parse_args(argv)
    result = effectiveness(load_injections(args.receipts_dir), load_signals(args.signals_db), min_n=args.min_n,
                           trace_ids=trace_check_ids(args.traces_dir))
    print(json.dumps({**{k: v for k, v in result.items() if k != "units"}, "top_units": result["units"][:args.top]},
                     ensure_ascii=False, indent=1))
    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
