#!/usr/bin/env python3
"""Apply config/retention-registry.json to ~/.evolving-profile.

Only paths named by a registry entry are ever examined. Guard rails:
  * symlinks are never followed and never acted on; every target must resolve inside ~/.evolving-profile
  * anything (file, or any file inside a directory) modified within the last hour is skipped
  * files that a process has open (lsof) are skipped
  * protected prefixes (registry.global.protected_prefixes) are never touched
  * entries with "delegate" are run through bin/<delegate> (with --dry-run passed through) when it exists;
    their own logic is not duplicated here
  * action alert_only only measures; compress archives to <name>.tar.zst, verifies the archive lists back
    with the same member count, and only then removes the original

    ep-retention.py [--dry-run] [--registry PATH] [--only ID ...] [--no-delegate]

Report: control-plane/retention-report.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

EP = Path.home() / ".evolving-profile"
EPR = os.path.realpath(EP)
REGISTRY = EP / "config" / "retention-registry.json"
REPORT = EP / "control-plane" / "retention-report.json"
LOCK = EP / "control-plane" / ".retention.lock"
ZSTD = "/opt/homebrew/bin/zstd"
DELEGATE_TIMEOUT = 1800


def rel(path) -> str:
    return os.path.relpath(path, EP)


def inside(path: str) -> bool:
    real = os.path.realpath(path)
    return real == EPR or real.startswith(EPR + os.sep)


def protected(path: str, prefixes) -> bool:
    r = rel(path)
    return any(r == p or r.startswith(p.rstrip("/") + "/") or (p.endswith("sqlite3") and r.startswith(p)) for p in prefixes)


def tree_stats(path: str):
    """(bytes, newest_mtime, member_count) without following symlinks."""
    st = os.lstat(path)
    if not os.path.isdir(path) or os.path.islink(path):
        return st.st_size, st.st_mtime, 1
    total, newest, count = 0, st.st_mtime, 1
    for dp, dns, fns in os.walk(path, followlinks=False):
        for name in dns + fns:
            full = os.path.join(dp, name)
            try:
                s = os.lstat(full)
            except OSError:
                continue
            count += 1
            newest = max(newest, s.st_mtime)
            if not os.path.isdir(full) or os.path.islink(full):
                total += s.st_size
    return total, newest, count


def du_bytes(path: str) -> int:
    try:
        p = subprocess.run(["du", "-sk", path], capture_output=True, text=True, timeout=300)
        return int(p.stdout.split()[0]) * 1024
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return -1  # run_entry reports it as size_unknown


def open_by_process(paths) -> set:
    """Return the subset of paths (files) that some process has open; on lsof failure treat all as open."""
    busy = set()
    for i in range(0, len(paths), 100):
        chunk = paths[i:i + 100]
        try:
            p = subprocess.run(["lsof", "-F", "n", "--", *chunk], capture_output=True, text=True, timeout=120)
        except Exception:
            return set(paths)
        for line in p.stdout.splitlines():
            if line.startswith("n"):
                busy.add(line[1:])
        if p.returncode not in (0, 1):
            return set(paths)
    return busy


def excluded(name: str, patterns) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in patterns or [])


def candidates_children(entry, root: Path):
    import glob
    out = []
    for m in sorted(glob.glob(str(root / entry["path"]))):
        if excluded(os.path.basename(m), entry.get("exclude")):
            continue
        if entry.get("only_dirs") and not (os.path.isdir(m) and not os.path.islink(m)):
            continue
        out.append(m)
    return out


def candidates_walk(entry, root: Path):
    out = []
    skip = [str(root / s) for s in entry.get("walk_exclude", [])]
    pattern = entry["walk_glob"]
    for dp, dns, fns in os.walk(root, followlinks=False):
        dns[:] = [d for d in dns if not os.path.islink(os.path.join(dp, d))
                  and not any(os.path.join(dp, d) == s or os.path.join(dp, d).startswith(s + os.sep) for s in skip)]
        for f in fns:
            if fnmatch.fnmatch(f, pattern):
                full = os.path.join(dp, f)
                if not os.path.islink(full):
                    out.append(full)
    return sorted(out)


def compress(path: str, archive_dir: Path) -> tuple[str, int]:
    """Create archive_dir/<name>.tar.zst; verify member count; return (archive path, bytes)."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    name = os.path.basename(path)
    out = archive_dir / f"{name}.tar.zst"
    if out.exists():
        out = archive_dir / f"{name}.{dt.datetime.now().strftime('%Y%m%dT%H%M%S')}.tar.zst"
    tmp = out.with_name(out.name + ".partial")
    parent = os.path.dirname(path)
    with open(tmp, "wb") as fh:
        tar = subprocess.Popen(["tar", "-C", parent, "-cf", "-", name], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        z = subprocess.Popen([ZSTD, "-q", "-T0", "-9", "-c"], stdin=tar.stdout, stdout=fh)
        tar.stdout.close()
        zrc = z.wait()
        trc = tar.wait()
    if zrc != 0 or trc != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"archive failed tar={trc} zstd={zrc}")
    listing = subprocess.run(f"{ZSTD} -dc '{tmp}' | tar -tf -", shell=True, capture_output=True, text=True)
    members = [l for l in listing.stdout.splitlines() if l]
    expected = tree_stats(path)[2]
    # tar lists directories with a trailing slash; tree_stats counts the root and every member
    if listing.returncode != 0 or len(members) != expected:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"archive verification failed ({len(members)} listed, {expected} expected)")
    os.chmod(tmp, 0o600)
    os.replace(tmp, out)
    return str(out), out.stat().st_size


def remove(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def run_entry(entry, root: Path, glob_cfg, dry: bool, now: float) -> dict:
    eid = entry["id"]
    action = entry.get("action")
    res = {"id": eid, "path": entry["path"], "class": entry.get("class"), "action": action, "status": "ok",
           "matched": 0, "acted": 0, "bytes_before": 0, "bytes_freed": 0, "skipped": {}, "items": []}
    min_age = float(entry.get("min_age_hours", glob_cfg.get("min_age_hours", 1))) * 3600
    ttl = entry.get("ttl_days")
    prefixes = glob_cfg.get("protected_prefixes", [])

    if action == "alert_only" or entry.get("unit") is None:
        base = entry["path"]
        for suffix in ("/**", "/*"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
        p = str(root / base)
        if "*" in p:
            res["status"] = "alert_only"
            return res
        if os.path.exists(p):
            res["bytes_before"] = du_bytes(p)
            if res["bytes_before"] < 0:
                res["bytes_before"], res["status"] = 0, "size_unknown"  # not "within budget": nobody measured it
            elif entry.get("max_bytes") and res["bytes_before"] > entry["max_bytes"]:
                res["status"] = "over_budget"
            else:
                res["status"] = "alert_only"
        else:
            res["status"] = "absent"
        return res

    cands = candidates_walk(entry, root) if entry.get("unit") == "walk" else candidates_children(entry, root)
    res["matched"] = len(cands)
    keep_newest = int(entry.get("keep_newest", 0))
    stats = {}
    for c in cands:
        try:
            stats[c] = tree_stats(c)
        except OSError:
            res["skipped"]["stat_error"] = res["skipped"].get("stat_error", 0) + 1
    ordered = sorted(stats, key=lambda c: stats[c][1], reverse=True)
    kept = set(ordered[:keep_newest])

    def skip(reason):
        res["skipped"][reason] = res["skipped"].get(reason, 0) + 1

    todo = []
    for c in ordered:
        size, newest, _ = stats[c]
        res["bytes_before"] += size
        if os.path.islink(c) or not inside(c):
            skip("symlink_or_outside"); continue
        if protected(c, prefixes):
            skip("protected"); continue
        if c in kept:
            skip("keep_newest"); continue
        if now - newest < min_age:
            skip("modified_within_guard"); continue
        if ttl is not None and now - newest < ttl * 86400:
            skip("younger_than_ttl"); continue
        todo.append(c)
    files = [c for c in todo if not os.path.isdir(c)]
    busy = open_by_process(files) if files else set()
    archive_dir = root / entry["archive_dir"] if entry.get("archive_dir") else None
    for c in todo:
        size = stats[c][0]
        if c in busy:
            skip("open_by_process"); continue
        item = {"path": rel(c), "bytes": size, "age_days": round((now - stats[c][1]) / 86400, 1)}
        try:
            if action == "delete":
                if not dry:
                    remove(c)
                res["bytes_freed"] += size
            elif action == "compress":
                if archive_dir is None:
                    skip("no_archive_dir"); continue
                if dry:
                    res["bytes_freed"] += size
                else:
                    out, osize = compress(c, archive_dir)
                    remove(c)
                    item["archive"] = rel(out)
                    res["bytes_freed"] += size - osize
            else:
                skip("unknown_action"); continue
            res["acted"] += 1
        except Exception as exc:
            item["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
            res["status"] = "error"
        if len(res["items"]) < 50:
            res["items"].append(item)
    return res


def run_pg_truncate(entry, dry: bool) -> dict:
    """Shrink big jsonb columns of old rows (never deletes rows).

    Entry fields: db_table, db_database, where (fixed SQL filter), time_column, ttl_days, columns, keep_chars,
    min_chars, batch_size (<=500). Truncated value follows llm_trace.py: {"_truncated":true,"_original_chars":N,"preview":...}.
    """
    import re
    res = {"id": entry["id"], "path": entry["path"], "class": entry.get("class"), "action": entry["action"],
           "status": "ok", "matched": 0, "acted": 0, "bytes_before": 0, "bytes_freed": 0, "skipped": {}, "items": []}
    ident = re.compile(r"^[a-z_][a-z0-9_]*$")
    table, tcol = entry["db_table"], entry["time_column"]
    cols = entry["columns"]
    if not (re.fullmatch(r"[a-z_]+\.[a-z_]+", table) and ident.match(tcol) and all(ident.match(c) for c in cols)):
        res["status"] = "error"; res["error"] = "invalid identifier in registry entry"; return res
    action_value = entry["action_value"]
    days = int(entry["ttl_days"])
    keep = int(entry.get("keep_chars", 500))
    min_chars = int(entry.get("min_chars", 1200))
    batch = min(int(entry.get("batch_size", 500)), 500)
    needs = " OR ".join(f"({c} IS NOT NULL AND NOT ({c} ? '_truncated') AND length({c}::text) > %(minc)s)" for c in cols)
    base_where = f"action = %(act)s AND {tcol} < now() - make_interval(days => %(days)s) AND ({needs})"
    params = {"act": action_value, "days": days, "minc": min_chars, "keep": keep, "batch": batch}
    sets = ", ".join(
        f"{c} = CASE WHEN t.{c} IS NOT NULL AND NOT (t.{c} ? '_truncated') AND length(t.{c}::text) > %(minc)s "
        f"THEN jsonb_build_object('_truncated', true, '_original_chars', length(t.{c}::text), 'preview', left(t.{c}::text, %(keep)s)) "
        f"ELSE t.{c} END" for c in cols)
    sys.path.insert(0, str(EP / "runtime" / "host-adapter"))
    from lib.exhaustive_query import _connect
    conn = _connect()
    try:
        conn.rollback()
        conn.set_session(autocommit=True)
        with conn.cursor() as cur:
            cur.execute("select current_database()")
            dbname = cur.fetchone()[0]
            if dbname != entry.get("db_database", "evolving_profile"):
                res["status"] = "error"; res["error"] = f"unexpected database {dbname}"; return res
            cur.execute(f"SELECT count(*), coalesce(sum({'+'.join(f'coalesce(pg_column_size({c}),0)' for c in cols)}),0) "
                        f"FROM {table} WHERE {base_where}", params)
            n, size = cur.fetchone()
            res["matched"], res["bytes_before"] = n, int(size)
            est_after = n * (len(cols) * (keep + 80))
            if dry:
                res["bytes_freed"] = max(0, int(size) - est_after)
                return res
            while True:
                cur.execute(
                    f"WITH b AS (SELECT id FROM {table} WHERE {base_where} ORDER BY {tcol} LIMIT %(batch)s FOR UPDATE SKIP LOCKED) "
                    f"UPDATE {table} t SET {sets}, metadata = coalesce(t.metadata,'{{}}'::jsonb) || "
                    f"jsonb_build_object('retention_truncated_at', to_char(now(),'YYYY-MM-DD\"T\"HH24:MI:SSOF')) "
                    f"FROM b WHERE t.id = b.id", params)
                if cur.rowcount == 0:
                    break
                res["acted"] += cur.rowcount
                time.sleep(0.2)
            res["bytes_freed"] = max(0, res["bytes_before"] - res["acted"] * len(cols) * (keep + 80))
            res["note"] = "dead tuples are reclaimed by autovacuum/VACUUM; disk is returned only by VACUUM FULL"
    except Exception as exc:
        res["status"] = "error"; res["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    finally:
        conn.close()
    return res


def run_delegate(name: str, dry: bool) -> dict:
    script = EP / "bin" / name
    if not script.exists():
        return {"delegate": name, "status": "missing"}
    py = EP / "runtime" / "python-3.11" / "bin" / "python"
    cmd = [str(py if py.exists() else sys.executable), str(script)] + (["--dry-run"] if dry else [])
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=DELEGATE_TIMEOUT)
        tail = (p.stdout.strip().splitlines() or [""])[-1][:300]
        return {"delegate": name, "status": "ok" if p.returncode == 0 else "error", "returncode": p.returncode,
                "last_line": tail, "stderr_tail": (p.stderr.strip().splitlines() or [""])[-1][:200]}
    except Exception as exc:
        return {"delegate": name, "status": "error", "error": f"{type(exc).__name__}: {str(exc)[:160]}"}


def run(dry_run: bool = False, registry: Path = REGISTRY, only=None, delegate: bool = True) -> dict:
    now = time.time()
    doc = json.loads(registry.read_text())
    glob_cfg = doc.get("global", {})
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    lockfh = open(LOCK, "w")
    try:
        fcntl.flock(lockfh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return {"status": "skipped_locked"}
    report = {"schema": "ep.retention-report.v1", "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
              "dry_run": dry_run, "registry": rel(registry), "entries": [], "delegates": {}, "totals": {}}
    delegates_done = {}
    for entry in doc["entries"]:
        if only and entry["id"] not in only:
            continue
        if entry.get("delegate"):
            name = entry["delegate"]
            if delegate and name not in delegates_done:
                delegates_done[name] = run_delegate(name, dry_run)
                report["delegates"][name] = delegates_done[name]
            status = "delegated" if delegates_done.get(name, {}).get("status") == "ok" else f"delegate_{delegates_done.get(name, {}).get('status', 'skipped')}"
            if entry.get("delegate_covers") is False:
                status = "delegate_not_covering"
            report["entries"].append({"id": entry["id"], "path": entry["path"], "class": entry.get("class"),
                                      "action": entry.get("action"), "status": status, "delegate": name})
            continue
        try:
            if entry.get("action") == "truncate_pg_columns":
                report["entries"].append(run_pg_truncate(entry, dry_run))
                continue
            report["entries"].append(run_entry(entry, EP, glob_cfg, dry_run, now))
        except Exception as exc:
            report["entries"].append({"id": entry["id"], "status": "error", "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
    own = [e for e in report["entries"] if "acted" in e]
    report["totals"] = {"entries": len(report["entries"]), "acted": sum(e["acted"] for e in own),
                        "bytes_freed" if not dry_run else "bytes_would_free": sum(e["bytes_freed"] for e in own),
                        "errors": sum(1 for e in report["entries"] if e.get("status") == "error"),
                        "over_budget": [e["id"] for e in own if e.get("status") == "over_budget"],
                        "size_unknown": [e["id"] for e in own if e.get("status") == "size_unknown"]}
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    tmp = REPORT.with_name(REPORT.name + ".part")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, REPORT)
    lockfh.close()
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--registry", default=str(REGISTRY))
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--no-delegate", action="store_true")
    a = ap.parse_args()
    r = run(a.dry_run, Path(a.registry), set(a.only) if a.only else None, not a.no_delegate)
    print(("dry-run " if a.dry_run else "") + json.dumps(r.get("totals", r), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
