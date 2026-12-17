"""EP 7.0 T7 对照评测的准备：让记忆侧评测能"经 ep_find"跑题，并给一个旧工具直调 vs 经 ep_find 的对比运行器。

lib/memory_eval.py 不改。接法（调度者在 memory-eval.py 的 run/noise 里加一行）：

    from lib.tool_facade_eval import facade_readers
    readers = facade_readers(env) if args.via == "ep_find" else env.readers()

facade_readers(env) 返回与 env.readers() 同签名的字典（工具名 -> reader(q) -> {candidates, payload_text, full_chars,
error, discovered_count}）；每题不看 q["tool"]，一律只把问题交给 ep_find（不指定 kinds，由路由器决定）。

对比运行器（只读，0 模型 token；按 memory-eval 的约定在临时目录里放研究工作区并标记合成流量）：
    python -m lib.tool_facade_eval --group dev [--group holdout] [--ids a,b] [--out 结果.json]
输出：路由器选对率、漏查率、两边命中率、返回体积、耗时；逐题明细只写 --out 指定的文件（题目原文不写）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from lib import tool_facade

# 题库 kind -> 路由器选到哪些类算"选对"（timeline/task 由事实通道回答，也接受纪要/偏好）
KIND_ACCEPT = {"fact": {"fact"}, "preference": {"preference"}, "process": {"process"},
               "timeline": {"fact", "scenario"}, "task": {"fact", "preference"}}
# 旧工具直调覆盖的类（题库 tool 字段代表的现状选择）
TOOL_KIND = {"user_recall": {"fact"}, "user_research": {"fact"}, "user_preference": {"preference"},
             "agent_recall": {"process"}, "kb_search": {"kb"}}


def eval_backend(mcp) -> dict:
    """评测用后端：知识库检索不写审计、偏好入口按 entry_adapter（不记投递回执），其余同线上。"""
    backend = mcp._facade_backend()

    def kb_search(args):
        from lib import knowledge_plane as kp
        return kp.search(str(args.get("query") or ""), mounts=args.get("mounts"), type=args.get("type"),
                         limit=int(args.get("limit") or 8), host="eval", record=False)

    def preference(args):
        return mcp._unwrap_tool_reply(mcp.preference({k: v for k, v in args.items() if k in ("task", "check_id")} | {"entry_adapter": True}))

    backend["kb_search"] = kb_search
    backend["user_preference"] = preference
    return backend


def _candidates(value: dict, shown: dict | None = None) -> list[dict]:
    """ep_find 的 verbose 结果 -> memory_eval.judge 要的候选（id、出处、正文、时间、置信度）。顺序与 items 一致。

    正文：记忆行用召回原文（与直调同一份），其余用宿主实际看到的预览（shown = compact_for_host 的结果）；
    history[] 里已被取代的旧值也算返回给宿主的候选，带上取代信息交给判分（不藏）。"""
    out = []
    raw_text = {}
    for run in value.get("backend_results") or []:
        v = run.get("value") or {}
        for m in v.get("memories") or []:
            if isinstance(m, dict) and m.get("id"):
                raw_text[m["id"]] = m
    visible = tool_facade.expand_rows(shown) if shown else []
    rows = list(value.get("items") or [])
    for i, item in enumerate(rows + list(value.get("history") or [])):
        m = raw_text.get(item.get("id")) or {}
        seen = visible[i] if i < len(visible) and i < len(rows) else item
        cand = {"id": item.get("id", "").split(":", 1)[1] if str(item.get("id", "")).startswith(("pref:", "chunk:")) else item.get("id"),
                "document_id": item.get("document_id") or m.get("document_id"),
                "chunk_id": item.get("chunk_id") or m.get("chunk_id") or (item["id"][6:] if str(item.get("id", "")).startswith("chunk:") else None),
                "refs": [*(item.get("source_memory_ids") or m.get("source_memory_ids") or [])],
                "text": m.get("text") or seen.get("preview") or item.get("preview"), "mentioned_at": m.get("mentioned_at") or item.get("time"),
                "superseded_by": m.get("superseded_by") or item.get("superseded_by"), "confidence": item.get("confidence"),
                "relevance_level": m.get("relevance_level"), "kind": item.get("kind"), "via": item.get("via")}
        if item.get("status") == "superseded":
            cand.update(lifecycle_checked=True, superseded=True, superseded_at=item.get("superseded_at"))
        out.append(cand)
    return out


def host_text(value: dict, query: str = "") -> str:
    """宿主实际收到的文本：四入口紧凑形态再过一遍 MCP 的宿主投影（与直调口径一致）。"""
    from lib.host_projection import project
    shown = tool_facade.compact_for_host(value, query=query)
    return json.dumps(project("ep_find", shown), ensure_ascii=False, separators=(",", ":")), shown


def make_reader(env, *, kinds=None, backend=None):
    from lib.memory_eval import as_of_mode
    backend = backend or eval_backend(env.mcp)

    def reader(q: dict) -> dict:
        args = {"query": q["question"]}
        if kinds:
            args["kinds"] = kinds
        if q.get("as_of") and as_of_mode() == "native":
            args["as_of"] = q["as_of"]
        value = tool_facade.ep_find(args, backend, verbose=True)
        text, shown = host_text(value, q["question"])
        failed = value["coverage"].get("failed") or []
        read = {"candidates": _candidates(value, shown), "payload_text": text, "full_chars": len(text),
                "error": None if len(failed) < len(value["coverage"].get("by_source") or [1]) else "all_sources_failed",
                "discovered_count": None, "as_of_native": bool(args.get("as_of")), "route": value.get("route"),
                "coverage": value.get("coverage"), "outcome": value.get("outcome")}
        # 与直调同一口径：带 as_of 且有 must_not 的题，给含旧值字面的候选补查库里的取代时刻（只读）。
        # 第一轮没有这一步，17 道题因此被误判为"返回了被取代的旧值"（见第二轮报告）。
        mark = getattr(env, "_mark_lifecycle", None)
        return mark(read, q) if mark else read
    reader.reader_name = "ep_find"
    return reader


def facade_readers(env, *, kinds=None) -> dict:
    """与 LiveEnvironment.readers() 同签名：每个工具名都映射到"经 ep_find"的 reader。"""
    from lib.memory_eval import TOOLS
    reader = make_reader(env, kinds=kinds)
    return {tool: reader for tool in TOOLS}


def _route_metrics(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {}
    chosen_ok = sum(1 for r in rows if r["route_ok"])
    status_quo_ok = sum(1 for r in rows if r["status_quo_ok"])
    hook_ok = sum(1 for r in rows if r["hook_ok"])
    return {"questions": n, "router_correct": chosen_ok, "router_correct_rate": round(chosen_ok / n, 4),
            "router_miss_rate": round(1 - chosen_ok / n, 4),
            "status_quo_tool_correct_rate": round(status_quo_ok / n, 4), "hook_route_correct_rate": round(hook_ok / n, 4),
            "avg_kinds": round(sum(len(r["kinds"]) for r in rows) / n, 2),
            "fallback_used": sum(1 for r in rows if r["fallback_used"])}


def _hits(rows, key):
    scored = [r for r in rows if r[key] is not None]
    return {"scored": len(scored), "hit": sum(1 for r in scored if r[key]), "rate": round(sum(1 for r in scored if r[key]) / len(scored), 4) if scored else None}


def _median(values):
    values = sorted(v for v in values if v is not None)
    return values[len(values) // 2] if values else None


def summarize(rows: list[dict]) -> dict:
    out = {}
    for group in sorted({r["group"] for r in rows}):
        g = [r for r in rows if r["group"] == group]
        out[group] = {"route": _route_metrics(g), "legacy_direct": _hits(g, "old_ok"), "via_ep_find": _hits(g, "new_ok"),
                      "fixed": sum(1 for r in g if r["old_ok"] is False and r["new_ok"]),
                      "broken": sum(1 for r in g if r["old_ok"] and r["new_ok"] is False),
                      "chars_median": {"legacy": _median([r["old_chars"] for r in g]), "ep_find": _median([r["new_chars"] for r in g])},
                      "chars_total": {"legacy": sum(r["old_chars"] or 0 for r in g), "ep_find": sum(r["new_chars"] or 0 for r in g)},
                      "latency_ms_median": {"legacy": _median([r["old_ms"] for r in g]), "ep_find": _median([r["new_ms"] for r in g])},
                      "by_kind": {k: {"n": len([r for r in g if r["kind"] == k]),
                                      "router_correct": sum(1 for r in g if r["kind"] == k and r["route_ok"]),
                                      "legacy_hit": sum(1 for r in g if r["kind"] == k and r["old_ok"]),
                                      "ep_find_hit": sum(1 for r in g if r["kind"] == k and r["new_ok"])}
                                  for k in sorted({r["kind"] for r in g})}}
    return out


def compare(questions, env, *, progress=None) -> list[dict]:
    from lib import memory_eval as me
    from lib.tool_router import route
    from system_probe import plan_history
    legacy = env.readers()
    new_reader = make_reader(env)
    hook_kind = {"recall": {"fact"}, "research": {"fact"}, "get_preference": {"preference"},
                 "multi_route": {"fact", "process"}, "live_audit": set(), "skip": set()}
    rows = []
    for i, q in enumerate(questions, 1):
        t = time.time()
        old = me._timed_read(legacy.get(q["tool"]), q)
        old_ms = int((time.time() - t) * 1000)
        t = time.time()
        try:
            new = new_reader(q)
        except Exception as error:  # noqa: BLE001
            new = {"candidates": [], "payload_text": "", "error": f"{type(error).__name__}:{str(error)[:200]}"}
        new_ms = int((time.time() - t) * 1000)
        sids = list((q.get("expected") or {}).get("source_ids") or [])
        aliases, derived = env.source_aliases(sids), env.derived_aliases(sids)
        jo = me.judge(q, old, source_aliases=aliases, derived_aliases=derived)
        jn = me.judge(q, new, source_aliases=aliases, derived_aliases=derived)
        kinds = (new.get("route") or {}).get("kinds") or route(q["question"])["kinds"]
        accept = KIND_ACCEPT.get(q["kind"], {"fact"})
        hook = plan_history(q["question"]).get("recommended_route")
        rows.append({"id": q["id"], "group": q["group"], "kind": q["kind"], "tool": q["tool"], "check": q["check"],
                     "kinds": kinds, "route_ok": bool(set(kinds) & accept),
                     "status_quo_ok": bool(TOOL_KIND.get(q["tool"], set()) & accept),
                     "hook_route": hook, "hook_ok": bool(hook_kind.get(hook, {"fact"}) & accept),
                     "fallback_used": bool((new.get("route") or {}).get("fallback_used")),
                     "old_ok": jo.get("outcome"), "new_ok": jn.get("outcome"), "old_reason": jo.get("reason"), "new_reason": jn.get("reason"),
                     "old_chars": jo.get("chars"), "new_chars": jn.get("chars"), "old_ms": old_ms, "new_ms": new_ms,
                     "new_outcome": new.get("outcome"), "new_error": new.get("error"),
                     "new_by_source": [{k: s.get(k) for k in ("via", "returned", "error", "fallback")} for s in (new.get("coverage") or {}).get("by_source") or []]})
        if progress:
            progress(i, len(questions), rows[-1])
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description="旧工具直调 vs 经 ep_find 的对照（只读）")
    parser.add_argument("--group", action="append", default=None)
    parser.add_argument("--ids")
    parser.add_argument("--out")
    parser.add_argument("--limit", type=int)
    ns = parser.parse_args(argv)
    from lib import memory_eval as me
    questions, _ = me.load_bank(me.default_bank_path())
    chosen = me.select_questions(questions, groups=ns.group or ["dev"], ids=ns.ids.split(",") if ns.ids else None)
    if ns.limit:
        chosen = chosen[:ns.limit]
    env = me.LiveEnvironment()
    started = time.time()

    def progress(i, n, row):
        sys.stderr.write(f"\r{i}/{n} old={row['old_ok']} new={row['new_ok']} kinds={','.join(row['kinds'])}      ")
        sys.stderr.flush()
    try:
        rows = compare(chosen, env, progress=progress)
    finally:
        env.close()
    result = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "seconds": round(time.time() - started, 1),
              "summary": summarize(rows)}
    if ns.out:
        Path(ns.out).write_text(json.dumps({**result, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
