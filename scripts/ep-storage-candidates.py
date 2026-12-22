#!/usr/bin/env python3
"""List old EP files that no retention rule covers yet. Read-only: this script never deletes anything.

Rules:
  context-bak-copies    context/*.bak-*                  older than 7 days; the newest copy of each file stays
  recall-trace-archive  audit/recall-trace-archive/...   objects and their manifests older than 30 days that no
                        audit_log row refers to (rows themselves live 14 days); needs the database, and lists
                        nothing when it cannot ask it
  unused-models         models/*                         older than 14 days, not one of the models EP loads by
                        default, named in no EP service setting and open in no process. The knowledge plane's
                        own settings are not read, so check there before removing a model

To act on the result, review it, then add the entries of --registry-entries to config/retention-registry.json:
ep-retention.py is the one place that removes files (it has its own --dry-run).

    ep-storage-candidates.py [--json] [--registry-entries]
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

EP = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile").expanduser()
DAY = 86400
CONTEXT_DAYS, TRACE_DAYS, MODEL_DAYS = 7, 30, 14
# Defaults of engine/search/head_rerank.py and engine/search/dense_v2.py: in use without any setting naming them.
MODELS_IN_USE = ("bge-reranker-v2-m3", "embeddinggemma-300M-Q8_0.gguf", "Qwen3-Embedding-0.6B-Q8_0.gguf")
SETTINGS = ("profiles/*.env", "config/*.env", "config/*.json", "bin/*.zsh")

REGISTRY_ENTRIES = [
    {"id": "context-bak-copies", "path": "context/*.bak-*", "owner": "copies made before an index rewrite", "class": "backup",
     "ttl_days": CONTEXT_DAYS, "keep_newest": 2, "max_bytes": None, "action": "compress", "unit": "children",
     "archive_dir": "backups/archive-oneoff", "reader_notes": "Never read back by code."},
    {"id": "recall-trace-objects", "path": "audit/recall-trace-archive/objects/*/*", "owner": "full recall traces", "class": "audit",
     "ttl_days": TRACE_DAYS, "max_bytes": None, "action": "delete", "unit": "children",
     "reader_notes": "audit_log rows that point here are deleted after 14 days."},
    {"id": "recall-trace-manifests", "path": "audit/recall-trace-archive/manifests/*", "owner": "receipts of the objects above",
     "class": "audit", "ttl_days": TRACE_DAYS, "max_bytes": None, "action": "delete", "unit": "children",
     "reader_notes": "Same age rule as the objects."},
    {"id": "models", "path": "models", "owner": "local models", "class": "data", "ttl_days": None, "max_bytes": 5 * 1024 ** 3,
     "action": "alert_only", "reader_notes": "Never deleted by a rule: see ep-storage-candidates.py for unused ones."},
]


def files_in(path: Path) -> list[Path]:
    return [p for p in path.rglob("*") if p.is_file() and not p.is_symlink()] if path.is_dir() else [path]


def _rule(rule_id, days):
    return {"id": rule_id, "ttl_days": days, "candidates": [], "kept": {}}


def _judge(rule, path, reason, now):
    """Put `path` under candidates, or count it under the reason it stays."""
    stats = [p.stat() for p in files_in(path)] or [path.stat()]
    age = (now - max(s.st_mtime for s in stats)) / DAY
    row = {"path": str(path.relative_to(EP)), "bytes": sum(s.st_size for s in stats), "age_days": round(age, 1)}
    if not reason and age < rule["ttl_days"]:
        reason = "younger_than_ttl"
    if reason:
        kept = rule["kept"].setdefault(reason, {"count": 0, "bytes": 0, "examples": []})
        kept["count"] += 1
        kept["bytes"] += row["bytes"]
        kept["examples"] = (kept["examples"] + [row["path"]])[:5]
    else:
        rule["candidates"].append(row)


def context_copies(now):
    rule, groups = _rule("context-bak-copies", CONTEXT_DAYS), {}
    for path in (EP / "context").glob("*.bak-*"):
        if path.is_file() and not path.is_symlink():
            groups.setdefault(path.name.split(".bak-")[0], []).append(path)
    for copies in groups.values():
        copies.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for i, path in enumerate(copies):
            _judge(rule, path, "newest_copy" if i == 0 else None, now)
    return rule


def referenced_traces():
    """sha256 of every archived trace an audit row still points to (read-only session)."""
    spec = importlib.util.spec_from_file_location("ep_health_watch", Path(__file__).with_name("ep-health-watch.py"))
    hw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hw)
    rows = hw.sql_json(hw.db_env(), "select distinct coalesce(metadata->'recall_trace_archive'->>'sha256', "
                                    "response->'trace_archive'->>'sha256') as sha from audit_log where action='recall'")
    return {r["sha"] for r in rows if r["sha"]}


def recall_traces(now, referenced=referenced_traces):
    rule, root = _rule("recall-trace-archive", TRACE_DAYS), EP / "audit" / "recall-trace-archive"
    if not root.is_dir():
        return rule
    try:
        used = referenced()
    except Exception as exc:
        rule["error"] = f"references not checked, nothing listed: {type(exc).__name__}"
        return rule
    for path in [*root.glob("objects/*/*"), *root.glob("manifests/*")]:
        if path.is_file() and not path.name.startswith("."):
            _judge(rule, path, "referenced" if path.name.split(".")[0] in used else None, now)
    return rule


def open_in_a_process(path):
    try:
        cmd = ["lsof", "-t", "+D", str(path)] if path.is_dir() else ["lsof", "-t", "--", str(path)]
        return bool(subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip())
    except Exception:
        return True  # cannot tell: treat as in use


def unused_models(now, is_open=open_in_a_process):
    rule = _rule("unused-models", MODEL_DAYS)
    settings = "\n".join(p.read_text(encoding="utf-8", errors="replace") for pattern in SETTINGS for p in EP.glob(pattern) if p.is_file())
    for path in sorted((EP / "models").glob("*")):
        if path.name.startswith(".") or path.is_symlink():
            continue
        reason = ("in_use_by_default" if path.name in MODELS_IN_USE else "named_in_settings" if path.name in settings
                  else "open_in_a_process" if is_open(path) else None)
        _judge(rule, path, reason, now)
    return rule


def report(now=None):
    now = now or time.time()
    rules = [context_copies(now), recall_traces(now), unused_models(now)]
    for rule in rules:
        rule["candidate_bytes"] = sum(c["bytes"] for c in rule["candidates"])
        rule["candidates"].sort(key=lambda c: -c["bytes"])
    return {"schema": "ep.storage-candidates.v1", "dry_run": True, "root": str(EP), "rules": rules,
            "total_bytes": sum(r["candidate_bytes"] for r in rules)}


def mb(n):
    return f"{n / 1024 ** 2:.0f} MB"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--registry-entries", action="store_true", help="print the entries to add to config/retention-registry.json")
    args = ap.parse_args(argv)
    if args.registry_entries:
        print(json.dumps(REGISTRY_ENTRIES, ensure_ascii=False, indent=2))
        return 0
    out = report()
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    for rule in out["rules"]:
        print(f"{rule['id']}: {len(rule['candidates'])} candidate(s), {mb(rule['candidate_bytes'])} (older than {rule['ttl_days']} days)"
              + (f" [{rule['error']}]" if rule.get("error") else ""))
        for row in rule["candidates"][:10]:
            print(f"  would go  {mb(row['bytes']):>8}  {row['age_days']:>6} d  {row['path']}")
        for reason, kept in rule["kept"].items():
            print(f"  stays     {mb(kept['bytes']):>8}  {reason}: {kept['count']} (e.g. {kept['examples'][0]})")
    print(f"total {mb(out['total_bytes'])}; nothing was deleted")
    return 0


if __name__ == "__main__":
    sys.exit(main())
