#!/usr/bin/env python3
"""按处置清单整理偏好库：预览、执行、整体撤销。

    python3 scripts/apply-preference-dispositions.py plan  --file 清单.json            # 默认只看不写
    python3 scripts/apply-preference-dispositions.py apply --file 清单.json            # 先备份整库，再写
    python3 scripts/apply-preference-dispositions.py undo  --log  <执行时打印的日志路径>  # 一条命令撤回整批

清单格式（``ep.preference-dispositions.v1``，含私人内容，不要放进仓库）::

    {"schema": "...", "items": [{
        "unit_id": "...", "revision": "写清单时的修订号", "action": "keep|rewrite|rescope|merge|withdraw", "reason": "...",
        "into": "合并到哪条（merge 用）",
        "changes": {"text": "...", "applies_when": [], "exceptions": [], "enforcement": "...", "scope_level": "..."},
        "audit": {"state": "approved"},
        "evidence": {"drop": ["引文片段"], "move": [{"to": "unit_id", "match": "引文片段"}], "add": [引文对象], "replace": false}}]}

- 只走 ``GuidanceRepository`` 的正规接口：改写写派生修订，合并把旧条目标成被取代，撤下保留全部历史。
- 合并时引文连同日期一起并过去；``drop`` 只是不带进新修订，旧修订里原样还在。片段以 ``=`` 开头表示整句相等。
- 条目在写清单之后又被别处改过（修订号对不上）时跳过该条和依赖它的合并，并列出来，不强行覆盖。
- 重复执行不会重复写：已处理过的条目修订号对不上，会被跳过。
"""
from __future__ import annotations

import argparse
from collections import Counter
import datetime as dt
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "guidance"))

import ep_platform_lock as platform_lock  # noqa: E402
from evidence_gate import NOT_OWN, OWN, own_words  # noqa: E402
from preference_backfill import read_units  # noqa: E402
from preference_governance import derive_governance  # noqa: E402

SCHEMA = "ep.preference-dispositions.v1"
LOG_SCHEMA = "ep.preference-dispositions-log.v1"
ACTIONS = {"keep", "rewrite", "rescope", "merge", "withdraw"}
CHANGEABLE = {"text", "applies_when", "exceptions", "effect_on_action", "enforcement", "nature", "primary_category",
              "scope_level", "inject_default"}
REASON = "preference_disposition"
NEUTRAL_EFFECT = "在适用范围内作为参考，不扩大授权。"
STATE_ROOT = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT", str(Path.home() / ".evolving-profile")))
DEFAULT_CONFIG = STATE_ROOT / "guidance-v1" / "guidance-v1.json"


def _norm(text) -> str:
    return re.sub(r"[^0-9a-z一-鿿]+", "", str(text or "").casefold())


def _matches(ref: dict, fragment: str) -> bool:
    quote = str(ref.get("quote") or "")
    return quote.strip() == fragment[1:].strip() if fragment.startswith("=") else fragment in quote


def _split_evidence(unit: dict, rules: dict) -> tuple[list[dict], dict[str, list[dict]]]:
    """(留给自己或合并目标的引文, {目标条目: 分给它的引文})。"""
    keep, moved = [], {}
    for ref in [] if rules.get("replace") else unit.get("evidence_refs") or []:
        target = next((move["to"] for move in rules.get("move") or [] if _matches(ref, move["match"])), None)
        if target:
            moved.setdefault(target, []).append(ref)
        elif not any(_matches(ref, fragment) for fragment in rules.get("drop") or []):
            keep.append(ref)
    return keep, moved


def _dedupe(refs: list[dict]) -> list[dict]:
    seen, out = set(), []
    for ref in refs:
        key = (ref.get("memory_id") or ref.get("document_id"), _norm(ref.get("quote")))
        if key not in seen:
            seen.add(key)
            out.append(ref)
    return out


def _families(refs: list[dict]) -> list[str]:
    """独立来源按原话算：同一句话被几份文档转存，只算一个。"""
    families: dict[str, str] = {}
    for ref in refs:
        quote = _norm(ref.get("quote"))
        families.setdefault(quote, str(ref.get("evidence_group_id") or "quote:" + sha256(quote.encode()).hexdigest()[:16]))
    return sorted(set(families.values()))


def _governance(old: dict, payload: dict, changes: dict) -> dict:
    stored = old.get("governance") if isinstance(old.get("governance"), dict) else {}
    fresh = derive_governance(payload)
    stored_scope = stored.get("scope") or {}
    fresh["scope"] = {**fresh["scope"], "project_ids": stored_scope.get("project_ids") or [],
                      "project_labels": stored_scope.get("project_labels") or []}
    if "scope_level" not in changes and stored.get("tier"):
        fresh.update(tier=stored["tier"], tier_basis=stored.get("tier_basis"))
    if payload.get("scope_level") == "global":
        fresh["scope"]["project_ids"] = []
    return {**fresh, **({"conflicts_with": stored["conflicts_with"]} if stored.get("conflicts_with") else {})}


def validate(document: dict) -> list[dict]:
    if document.get("schema") != SCHEMA or not isinstance(document.get("items"), list):
        raise ValueError("dispositions_schema")
    items = document["items"]
    by_id = {item.get("unit_id"): item for item in items}
    if len(by_id) != len(items):
        raise ValueError("duplicate_unit_id")
    for item in items:
        if item.get("action") not in ACTIONS or not item.get("revision") or not str(item.get("reason") or "").strip():
            raise ValueError("invalid_item:" + str(item.get("unit_id")))
        unknown = set(item.get("changes") or {}) - CHANGEABLE
        if unknown:
            raise ValueError("unsupported_change:" + ",".join(sorted(unknown)))
        targets = [item["into"]] if item["action"] == "merge" else []
        targets += [move["to"] for move in (item.get("evidence") or {}).get("move") or []]
        for target in targets:
            if target == item["unit_id"] or by_id.get(target, {}).get("action") not in {"keep", "rewrite", "rescope"}:
                raise ValueError("merge_target_not_kept:" + str(target))
    return items


def build_plan(units: list[dict], items: list[dict]) -> dict:
    """纯计算，不碰数据库。返回 {writes, supersede, withdraw, skipped, untouched}。"""
    live = {unit["id"]: unit for unit in units
            if (unit.get("preference_audit") or {}).get("state") not in {"superseded", "stale"}}
    skipped = {item["unit_id"]: "not_active" if item["unit_id"] not in live else "changed_since_review"
               for item in items if live.get(item["unit_id"], {}).get("revision") != item["revision"]}
    for item in items:
        targets = {item.get("into"), *(move["to"] for move in (item.get("evidence") or {}).get("move") or [])} - {None}
        if item["unit_id"] not in skipped and targets & set(skipped):
            skipped[item["unit_id"]] = "target_skipped"
    active = [item for item in items if item["unit_id"] not in skipped]

    own, incoming = {}, {}
    for item in active:
        keep, moved = _split_evidence(live[item["unit_id"]], item.get("evidence") or {})
        own[item["unit_id"]] = keep + list((item.get("evidence") or {}).get("add") or [])
        if item["action"] == "merge":
            moved.setdefault(item["into"], []).extend(own.pop(item["unit_id"]))
        for target, refs in moved.items():
            incoming.setdefault(target, []).extend(refs)

    writes, supersede, withdraw, untouched = [], [], [], []
    for item in active:
        unit = live[item["unit_id"]]
        if item["action"] == "withdraw":
            withdraw.append({"unit": unit, "reason": item["reason"]})
            continue
        if item["action"] == "merge":
            supersede.append({"unit": unit, "into": item["into"], "reason": item["reason"]})
            continue
        changes = dict(item.get("changes") or {})
        refs = _dedupe(own[item["unit_id"]] + incoming.get(item["unit_id"], []))
        if not refs:
            raise ValueError("kept_unit_without_evidence:" + item["unit_id"])
        before = _dedupe(unit.get("evidence_refs") or [])
        if not changes and not item.get("audit") and [_norm(r.get("quote")) for r in refs] == [_norm(r.get("quote")) for r in before]:
            untouched.append(item["unit_id"])
            continue
        if "text" in changes:
            changes.setdefault("effect_on_action", NEUTRAL_EFFECT)
        if changes.get("scope_level") == "task_local":
            changes.setdefault("inject_default", False)
        payload = {key: value for key, value in unit.items() if key not in {"preference_audit", "_needs_review_history_rows"}}
        payload.update(changes, evidence_refs=refs, source_family_ids=_families(refs))
        payload["governance"] = _governance(unit, payload, changes)
        payload["disposition"] = {"action": item["action"], "reason": item["reason"], "at": dt.datetime.now(dt.timezone.utc).isoformat()}
        writes.append({"unit": unit, "payload": payload, "changes": changes, "audit": item.get("audit"),
                       "evidence": [len(before), len(refs)]})
    return {"writes": writes, "supersede": supersede, "withdraw": withdraw, "skipped": skipped, "untouched": untouched}


def summary(units: list[dict], plan: dict) -> dict:
    live = [u for u in units if (u.get("preference_audit") or {}).get("state") not in {"superseded", "stale"}]
    after = [w["payload"] for w in plan["writes"]]
    changed = {w["unit"]["id"] for w in plan["writes"]} | {s["unit"]["id"] for s in plan["supersede"] + plan["withdraw"]}
    after += [u for u in live if u["id"] not in changed]

    def stats(rows: list[dict]) -> dict:
        quotes = [own_words(ref.get("quote"))[0] for row in rows for ref in row.get("evidence_refs") or []]
        return {"units": len(rows), "injected_by_default": sum(row.get("inject_default") is not False for row in rows),
                "enforcement": dict(Counter(str(row.get("enforcement")) for row in rows)),
                "hard_predicates": sum((row.get("governance") or {}).get("kind") == "hard_predicate" for row in rows),
                "quotes_not_user_words": quotes.count(NOT_OWN), "quotes_unsure": len(quotes) - quotes.count(OWN) - quotes.count(NOT_OWN)}
    return {"before": stats(live), "after": stats(after),
            "actions": {"rewrite": len(plan["writes"]), "merge": len(plan["supersede"]), "withdraw": len(plan["withdraw"]),
                        "untouched": len(plan["untouched"]), "skipped": len(plan["skipped"])}}


def render(plan: dict) -> str:
    lines = []
    for write in plan["writes"]:
        unit = write["unit"]
        lines.append(f"改写 {unit['id']}（引文 {write['evidence'][0]}→{write['evidence'][1]}）：{write['payload']['disposition']['reason']}")
        for key, value in write["changes"].items():
            if key != "effect_on_action" and unit.get(key) != value:
                lines.append(f"    {key}: {unit.get(key)!r}\n      → {value!r}")
    lines += [f"合并 {row['unit']['id']} → {row['into']}：{row['reason']}\n    {row['unit'].get('text')}" for row in plan["supersede"]]
    lines += [f"撤下 {row['unit']['id']}：{row['reason']}\n    {row['unit'].get('text')}" for row in plan["withdraw"]]
    lines += [f"跳过 {unit_id}：{why}" for unit_id, why in plan["skipped"].items()]
    return "\n".join(lines)


# ---- 写入与撤销 ----------------------------------------------------------------------------------

def _worker_lock(repo_path: Path):
    """和提炼任务互斥：它正在跑就不动手，免得两边交错写。"""
    handle = open(repo_path.parent / "worker.lock", "a+")
    try:
        platform_lock.flock(handle.fileno(), platform_lock.LOCK_EX | platform_lock.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise SystemExit("偏好提炼任务正在运行，请等它结束再执行") from None
    return handle


def backup(repo_path: Path, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb"):
        pass
    with sqlite3.connect(repo_path) as source, sqlite3.connect(target) as copy:
        source.backup(copy)
        if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("backup_integrity_check_failed")
    return target


def _full_audit(unit: dict) -> dict:
    row = unit.get("preference_audit") or {}
    return {**(row.get("audit") or {}), **{key: row.get(key) for key in ("state", "scope_level", "validity_kind", "reason", "superseded_by")}}


def execute(repo, plan: dict, log: Path) -> int:
    """先写改写，再标合并，最后撤下。每一步写完立刻记日志，中途断了也能整体撤回。"""
    count = 0
    with log.open("a", encoding="utf-8") as handle:
        def record(entry: dict) -> None:
            nonlocal count
            count += 1
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

        for write in plan["writes"]:
            unit = write["unit"]
            receipt = repo.write_derived_revision(unit["id"], unit["revision"], write["payload"], reason=REASON)
            record({"op": "revision", "unit_id": unit["id"], "from": unit["revision"], "to": receipt["revision"]})
            if write["audit"]:
                repo.set_unit_audit(unit["id"], receipt["revision"], {**_full_audit(unit), "reason": "人工整理后重新认定", **write["audit"]})
        for row in plan["supersede"]:
            unit = row["unit"]
            # 前缀是既有约定：依赖被并入条目的心智模型段落，凭它继续认合并后的条目。
            repo.mark_unit_superseded(unit["id"], unit["revision"], superseded_by=row["into"],
                                      reason=f"semantic_duplicate_of_{row['into']}：{row['reason']}", authority=REASON)
            record({"op": "supersede", "unit_id": unit["id"], "revision": unit["revision"], "previous_audit": _full_audit(unit)})
        for row in plan["withdraw"]:
            unit = row["unit"]
            repo.withdraw_unit(unit["id"], unit["revision"], row["reason"])
            record({"op": "withdraw", "unit_id": unit["id"], "revision": unit["revision"]})
    return count


def undo(repo, log: Path) -> dict:
    """倒序撤回一批。某条之后又被改过就留着不动并列出来，其余照常撤回；可以重复执行。"""
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not rows or rows[0].get("schema") != LOG_SCHEMA:
        raise SystemExit("不是本脚本的执行日志：" + str(log))
    if rows[0]["database"] != str(repo.path):
        raise SystemExit("日志属于另一个数据库：" + rows[0]["database"])
    done, conflicts = 0, []
    for row in reversed(rows[1:]):
        try:
            if row["op"] == "revision":
                repo.restore_revision(row["unit_id"], from_revision=row["to"], to_revision=row["from"])
            elif row["op"] == "supersede":
                current = next((u for u in repo.active_units() if u["id"] == row["unit_id"]), {})
                if (current.get("revision") != row["revision"]
                        or ((current.get("preference_audit") or {}).get("audit") or {}).get("authority") != REASON):
                    raise RuntimeError("audit_changed_since")
                repo.set_unit_audit(row["unit_id"], row["revision"], row["previous_audit"])
            else:
                repo.restore_withdrawn(row["unit_id"], row["revision"])
            done += 1
        except (RuntimeError, KeyError, ValueError) as error:
            conflicts.append({"unit_id": row["unit_id"], "op": row["op"], "why": str(error)})
    return {"restored": done, "left_alone": conflicts}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("plan", "apply", "undo"), nargs="?", default="plan")
    parser.add_argument("--file", type=Path, help="处置清单")
    parser.add_argument("--log", type=Path, help="undo 用：执行时打印的日志路径")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="偏好库配置（含数据库路径）")
    parser.add_argument("--brief", action="store_true", help="只看统计，不逐条列出")
    args = parser.parse_args(argv)

    from mcp_runtime import load_repository
    config = json.loads(args.config.read_text(encoding="utf-8"))
    database = Path(config["registry"]).expanduser()
    if args.command == "undo":
        if not args.log:
            parser.error("undo 需要 --log")
        with _worker_lock(database):
            result = undo(load_repository(args.config), args.log)
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 1 if result["left_alone"] else 0

    if not args.file:
        parser.error("需要 --file")
    items = validate(json.loads(args.file.read_text(encoding="utf-8")))
    if args.command == "plan":
        units = read_units(database, immutable=False)
        plan = build_plan(units, items)
        if not args.brief:
            print(render(plan))
        print(json.dumps(summary(units, plan), ensure_ascii=False, indent=1))
        print("（预览，没有写入。执行：把 plan 换成 apply）")
        return 0
    with _worker_lock(database):
        repo = load_repository(args.config)
        units = repo.active_units()
        plan = build_plan(units, items)
        if not (plan["writes"] or plan["supersede"] or plan["withdraw"]):
            print(json.dumps({"status": "nothing_to_do", "skipped": plan["skipped"]}, ensure_ascii=False, indent=1))
            return 0
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        folder = database.parent / "preference-dispositions"
        saved = backup(database, folder / f"{stamp}-before.sqlite3")
        log = folder / f"{stamp}-log.jsonl"
        with log.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps({"schema": LOG_SCHEMA, "at": stamp, "database": str(repo.path), "backup": str(saved)}, ensure_ascii=False) + "\n")
        report = summary(units, plan)
        print(f"备份：{saved}\n日志：{log}（中途出错也用它撤销）", file=sys.stderr, flush=True)
        count = execute(repo, plan, log)
    print(json.dumps({"status": "applied", "steps": count, "backup": str(saved), "log": str(log), **report,
                      "skipped": plan["skipped"]}, ensure_ascii=False, indent=1))
    print(f"撤销整批：python3 {Path(__file__).name} undo --config {args.config} --log {log}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
