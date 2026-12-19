"""禁令分档只读预演（WP-803）：读当前已生效偏好，列出每条禁令的档位与判定依据，不改任何东西。

用法（在 guidance 目录下，或带上本文件路径）：
    python prohibition_tiers_preview.py                       # 默认库 ~/.evolving-profile/guidance-v1/guidance.sqlite3
    python prohibition_tiers_preview.py --db <guidance.sqlite3> --with-wal
    python prohibition_tiers_preview.py --request "帮我把这份报告排版一下" --request "今天先聊聊下周的安排"
    python prohibition_tiers_preview.py --all --json > /tmp/tiers.json

只读保证：库以 SQLite ``mode=ro`` 打开（默认还加 ``immutable=1``，不读 WAL；``--with-wal`` 去掉 immutable 以看到最近写入，
仍是只读）。不经 GuidanceRepository（它打开时会建表、改 WAL 模式），不调模型、不联网、不写文件（除非显式给 ``--report``）。
不看开关：预演的就是“打开 prohibition_tiers 之后会怎样”。
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from preference_backfill import read_units, wal_pending  # noqa: E402
from preference_governance import governance_view, load_config as gov_config, short_statement  # noqa: E402
from prohibition_tiers import classify, load_config, select_prohibitions  # noqa: E402

DEFAULT_DB = Path.home() / ".evolving-profile/guidance-v1/guidance.sqlite3"


def _eligible(unit: dict) -> bool:
    return unit.get("inject_default") is not False and (unit.get("preference_audit") or {}).get("state") in {"approved", "restricted"}


def preview(units: list[dict], requests: list[str], *, include_all: bool = False) -> dict:
    gcfg, tcfg = gov_config(), load_config()
    views = {}

    def view_of(unit):
        if unit["id"] not in views:
            views[unit["id"]] = governance_view(unit, gcfg)
        return views[unit["id"]]

    eligible = [u for u in units if _eligible(u)]
    bans = [u for u in eligible if view_of(u).get("kind") == "hard_predicate"]
    ban_ids = {u["id"] for u in bans}
    rows = []
    for unit in (eligible if include_all else bans):
        c = classify(unit, view_of(unit), tcfg)
        rows.append({"id": unit["id"], "is_prohibition": unit["id"] in ban_ids, "tier": c["tier"], "action_tags": c["action_tags"],
                     "basis": c["basis"], "keyword_fallback": c["keyword_fallback"], "uncertain": c["uncertain"],
                     "last_confirmed_at": view_of(unit).get("last_confirmed_at"), "statement": short_statement(unit, 60)})
    ban_rows = [r for r in rows if r["is_prohibition"]]
    _, meta = select_prohibitions(bans, view_of, {}, tcfg)
    summary = {
        "active_units": len(units), "eligible_units": len(eligible), "prohibitions": len(bans),
        "global": sum(r["tier"] == "global" for r in ban_rows),
        "global_resident_after_cap": len(meta["global"]), "global_truncated": meta["global_truncated"],
        "action_bound": sum(r["tier"] == "action_bound" and not r["uncertain"] for r in ban_rows),
        "uncertain_not_resident": sum(r["uncertain"] for r in ban_rows),
        "keyword_fallback": sum(r["keyword_fallback"] for r in ban_rows),
        "by_action_tag": dict(Counter(t for r in ban_rows for t in r["action_tags"]).most_common()),
    }
    if include_all:
        summary["all_units_keyword_fallback"] = sum(r["keyword_fallback"] for r in rows)
        summary["all_units_classified"] = len(rows)
    simulations = []
    for text in requests:
        task = {"objective": text, "current_user_message": text}
        chosen, m = select_prohibitions(bans, view_of, task, tcfg)
        simulations.append({"request": text, "turn_actions": m["turn_actions"], "carried": [u["id"] for u, _ in chosen],
                            "global": m["global"], "action_bound_carried": m["action_bound_carried"]})
    return {"summary": summary, "rows": rows, "simulations": simulations}


def _print_text(out: dict, stale_wal: bool) -> None:
    s = out["summary"]
    if stale_wal:
        print("注意：库旁有未合并的 WAL，默认不读它，最近的写入可能没算进来；要看最新状态加 --with-wal。\n")
    print(f"生效偏好 {s['active_units']} 条，可注入 {s['eligible_units']} 条，其中禁令 {s['prohibitions']} 条")
    print(f"  全局红线 {s['global']} 条（常驻 {s['global_resident_after_cap']} 条，超上限截掉 {len(s['global_truncated'])} 条）")
    print(f"  动作边界类 {s['action_bound']} 条；拿不准、不常驻 {s['uncertain_not_resident']} 条；靠关键词兜底判的 {s['keyword_fallback']} 条")
    print(f"  按动作标签：{json.dumps(s['by_action_tag'], ensure_ascii=False)}")
    print()
    for r in out["rows"]:
        flags = "".join([" [关键词兜底]" if r["keyword_fallback"] else "", " [拿不准]" if r["uncertain"] else "",
                         "" if r["is_prohibition"] else " [非禁令]"])
        tags = ",".join(r["action_tags"]) or "-"
        print(f"{r['id']}  档位={r['tier']}  动作={tags}{flags}")
        print(f"    依据：{'; '.join(r['basis'])}")
        print(f"    正文：{r['statement']}")
    for sim in out["simulations"]:
        print(f"\n模拟请求：{sim['request']}")
        print(f"  识别动作：{', '.join(sim['turn_actions']) or '无（只带全局红线）'}")
        print(f"  将带出 {len(sim['carried'])} 条：{', '.join(sim['carried']) or '-'}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="禁令分档只读预演：列出每条禁令的档位与判定依据（不改任何东西）")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="guidance.sqlite3 路径（只读打开）")
    parser.add_argument("--with-wal", action="store_true", help="同时读未合并的 WAL（仍只读）")
    parser.add_argument("--request", action="append", default=[], help="模拟一条用户请求，看会带出哪些禁令；可重复")
    parser.add_argument("--all", action="store_true", help="对全部可注入偏好都判档（估计关键词兜底比例用）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--report", help="另把完整 JSON 写到这个文件")
    args = parser.parse_args(argv)
    db = Path(args.db).expanduser()
    if not db.exists():
        print(f"找不到库：{db}", file=sys.stderr)
        return 2
    units = read_units(db, immutable=not args.with_wal)
    out = preview(units, args.request, include_all=args.all)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        _print_text(out, wal_pending(db) and not args.with_wal)
    if args.report:
        Path(args.report).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
