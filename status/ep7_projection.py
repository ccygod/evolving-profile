# -*- coding: utf-8 -*-
"""EP 7.0 只读投影：把评测、回执轨迹、结果信号、取代链、偏好治理、知识库治理、机制登记、
模型分档、纪要与预算用量整理成控制台可直接渲染的小 JSON。

约定（PRD 工作流 U3、K9、I11）：
- 只读。不写状态目录、不调模型、不调 API 写接口。
- 每个投影都有体积上限 ``MAX_BYTES``；超出时按最长的列表逐步折半并带 ``truncated: true``。
- 读不到数据时不抛错，返回 ``{"available": false, "reason": ...}``，其余字段尽量保留。
- 不外带个人内容原文：题目与记忆只给 id、计数、分数。需要文字的地方（偏好陈述、知识库文档标题）
  只给截断的一句话，环境变量 ``EP_STATUS_PROJECTION_TEXT=off`` 可整体关闭，关闭后只剩 id。
- 能复用的现成只读函数直接 import（host-adapter ``lib.*``、guidance ``preference_governance``、
  events ``episode_stats``），不复制逻辑。导入路径沿用状态服务启动脚本设好的并列目录。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import plistlib
import re
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
import time
from collections import Counter
from pathlib import Path

SCHEMA = "ep.status.ep7-projection.v1"
MAX_BYTES = int(os.environ.get("EP_STATUS_PROJECTION_MAX_BYTES", str(96 * 1024)))
TEXT_LIMIT = 48
CACHE_TTL = 30.0
EVOLUTION_MAX_BYTES = MAX_BYTES * 4  # 机制登记表一行一个机制，要给全：超限会把列表砍掉一半

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
HOME = Path.home()


def state_root() -> Path:
    return Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT", str(HOME / ".evolving-profile")))


def runtime_root() -> Path:
    return Path(os.environ.get("EVOLVING_PROFILE_RUNTIME_ROOT", str(state_root() / "runtime")))


def _first_dir(*candidates: Path) -> Path | None:
    for path in candidates:
        if path.is_dir():
            return path
    return None


def host_adapter_root() -> Path | None:
    return _first_dir(ROOT / "host-adapter", runtime_root() / "host-adapter")


def guidance_root() -> Path | None:
    return _first_dir(ROOT / "guidance", runtime_root() / "guidance")


def events_root() -> Path | None:
    return _first_dir(ROOT / "events", runtime_root() / "events")


def _ensure_path(path: Path | None) -> None:
    if path and str(path) not in sys.path:
        sys.path.insert(0, str(path))


def show_text() -> bool:
    return os.environ.get("EP_STATUS_PROJECTION_TEXT", "on").strip().lower() not in {"off", "0", "false", "no"}


def one_line(value, limit: int = TEXT_LIMIT) -> str | None:
    """截断的一句话；文字关闭时返回 None。"""
    if not show_text() or value is None:
        return None
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def unavailable(reason: str, **extra) -> dict:
    return {"schema": SCHEMA, "available": False, "reason": reason, "at": _now(), **extra}


def ok(**fields) -> dict:
    return {"schema": SCHEMA, "available": True, "at": _now(), **fields}


# --------------------------------------------------------------------------- 体积上限

def _size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _longest_list(value, path=()):
    best = (0, None)
    if isinstance(value, list):
        best = (len(value), path)
        for index, item in enumerate(value[:200]):
            candidate = _longest_list(item, path + (index,))
            if candidate[0] > best[0]:
                best = candidate
    elif isinstance(value, dict):
        for key, item in value.items():
            candidate = _longest_list(item, path + (key,))
            if candidate[0] > best[0]:
                best = candidate
    return best


def _at(value, path):
    for key in path:
        value = value[key]
    return value


def cap(payload: dict, limit: int | None = None) -> dict:
    """超过体积上限就把最长的列表折半（保留靠前的项），直到放得下。"""
    limit = limit or MAX_BYTES
    truncated = False
    for _ in range(64):
        if _size(payload) <= limit:
            break
        length, path = _longest_list(payload)
        if not path and length <= 1 or length <= 1:
            break
        target = _at(payload, path)
        del target[max(1, length // 2):]
        truncated = True
    if truncated:
        payload["truncated"] = True
    return payload


# --------------------------------------------------------------------------- 小缓存

_CACHE: dict[str, tuple[float, dict]] = {}
_LOCK = threading.Lock()
_BUILDING: dict[str, threading.Lock] = {}


def cached(key: str, builder, ttl: float = CACHE_TTL, limit: int | None = None) -> dict:
    def fresh():
        with _LOCK:
            hit = _CACHE.get(key)
            return hit[1] if hit and time.monotonic() - hit[0] < ttl else None

    value = fresh()
    if value is not None:
        return value
    with _LOCK:
        building = _BUILDING.setdefault(key, threading.Lock())
    with building:  # 同一项同时只算一次，后到的等结果
        value = fresh()
        if value is not None:
            return value
        started = time.monotonic()
        try:
            value = cap(builder(), limit)
        except Exception as error:  # 投影永远不让状态服务返回 500
            value = unavailable(f"{type(error).__name__}: {str(error)[:200]}")
        with _LOCK:
            _CACHE[key] = (started, value)
        return value


def cached_or_last(key: str, builder, ttl: float = CACHE_TTL, keep: float = 86400.0) -> dict:
    """过期时先给上次的结果（带 refreshing），后台重算；页面看到标记会再取一次。没有上次结果才原地等。"""
    with _LOCK:
        hit = _CACHE.get(key)
        building = _BUILDING.get(key)
    age = time.monotonic() - hit[0] if hit else None
    if age is None or age < ttl or age > keep or not hit[1].get("available"):
        return cached(key, builder, ttl)
    if not (building and building.locked()):
        threading.Thread(target=cached, args=(key, builder, ttl), daemon=True).start()
    return {**hit[1], "refreshing": True}


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()


def _read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _rate(value):
    return None if value is None else round(float(value), 4)


# --------------------------------------------------------------------------- 评测

_EVAL_FILE_CACHE: dict[tuple[str, int, int], dict] = {}


def _dist(block: dict | None) -> dict:
    block = block or {}
    return {key: block.get(key) for key in ("n", "p50", "p95", "max", "mean")}


def compact_eval_run(result: dict, file_name: str) -> dict:
    summary = result.get("summary") or {}
    matrix = summary.get("matrix") or {}
    hit = matrix.get("hit_rate") or {}
    groups = {}
    for name, row in (hit.get("by_group") or {}).items():
        groups[name] = {"cases": row.get("cases"), "pass": row.get("pass"), "rate": _rate(row.get("rate")),
                        "ci95": row.get("ci95")}
    overall = hit.get("overall") or {}
    baseline = summary.get("baseline") or {}
    meta = result.get("meta") or {}
    repeats = summary.get("repeats") or {}
    previous = summary.get("vs_previous") or {}
    return {
        "file": file_name,
        "at": result.get("at"),
        "label": result.get("label"),
        "commit": (meta.get("commit") or "")[:10] or None,
        "code_hash": meta.get("code_hash"),
        "seconds": result.get("seconds") or meta.get("seconds"),
        "questions": len(result.get("questions") or []),
        "conclusion": summary.get("conclusion"),
        "overall": {"cases": overall.get("cases"), "pass": overall.get("pass"), "rate": _rate(overall.get("rate")),
                    "ci95": overall.get("ci95")} if overall else None,
        "groups": groups,
        "baseline": {"system_rate": _rate(baseline.get("system_rate")), "baseline_rate": _rate(baseline.get("baseline_rate")),
                     "net": baseline.get("net"), "paired": baseline.get("paired"), "verdict": baseline.get("verdict"),
                     "system_only": len(baseline.get("system_only") or []),
                     "baseline_only": len(baseline.get("baseline_only") or [])} if baseline else None,
        "payload_chars": _dist(matrix.get("payload_chars")),
        "payload_tokens_est": _dist(matrix.get("payload_tokens_est")),
        "latency_ms": _dist(matrix.get("latency_ms")),
        "candidate_count": _dist(matrix.get("candidate_count")),
        "superseded_rate": matrix.get("superseded_rate"),
        "anchors_failed": list(summary.get("anchors_failed") or []),
        "anchors_unverified": list(summary.get("anchors_unverified") or []),
        "trap_alarms": len(summary.get("trap_alarms") or []),
        "errors": matrix.get("errors"),
        "noise_floor": repeats.get("noise_floor"),
        "stable_regressions": repeats.get("stable_regression"),
        "vs_previous": {"decision": previous.get("decision"), "b_fixed": previous.get("b_fixed"),
                        "c_broken": previous.get("c_broken")} if previous else None,
        "comparable": len(result.get("questions") or []) >= 100,
    }


def eval_projection(root: Path | None = None, limit: int = 30) -> dict:
    results = (root or state_root()) / "eval/memory-golden/results"
    if not results.is_dir():
        return unavailable("评测结果目录不存在", runs=[])
    runs, skipped = [], 0
    for path in sorted(results.glob("2*.json"))[-limit:]:
        try:
            stat = path.stat()
            key = (str(path), stat.st_mtime_ns, stat.st_size)
            row = _EVAL_FILE_CACHE.get(key)
            if row is None:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.get("kind") != "run":
                    skipped += 1
                    continue
                row = compact_eval_run(data, path.name)
                if len(_EVAL_FILE_CACHE) > 256:
                    _EVAL_FILE_CACHE.clear()
                _EVAL_FILE_CACHE[key] = row
            runs.append(row)
        except (OSError, ValueError):
            skipped += 1
    if not runs:
        return unavailable("没有可读的评测运行", runs=[], skipped=skipped)
    comparable = [run for run in runs if run["comparable"]]
    latest = (comparable or runs)[-1]
    previous = comparable[-2] if len(comparable) >= 2 else None
    anchor_history = Counter()
    for run in comparable:
        anchor_history.update(run["anchors_failed"])
    # Anchor failures come from the newest run that actually ran the anchor group. The newest
    # comparable run is often a dev-only run with no anchors in it, which read as "0 failed".
    # A smoke or --ids run touches only a few anchors, so it does not count: the run has to be
    # comparable, or cover (nearly) the largest anchor group seen with at least that many questions.
    def _anchor_cases(run):
        return ((run.get("groups") or {}).get("anchor") or {}).get("cases") or 0
    most = max((_anchor_cases(run) for run in runs), default=0)
    with_anchors = [run for run in runs if _anchor_cases(run) and (
        run["comparable"] or (_anchor_cases(run) >= 0.8 * most and (run.get("questions") or 0) >= _anchor_cases(run)))]
    anchor_run = with_anchors[-1] if with_anchors else None
    return ok(runs=runs, latest=latest["file"], previous=previous["file"] if previous else None,
              anchors_failed=anchor_run["anchors_failed"] if anchor_run else [],
              anchors_run={"file": anchor_run["file"], "at": anchor_run.get("at"),
                           "cases": anchor_run["groups"]["anchor"].get("cases")} if anchor_run else None,
              anchor_failure_runs=[{"id": key, "runs": count, "of": len(comparable)}
                                   for key, count in sorted(anchor_history.items())],
              group_order=["dev", "holdout", "anchor", "out_of_bank", "trap"], skipped=skipped,
              note="comparable=true 表示题量不少于 100 的全量运行；小样本冒烟运行只在趋势里淡显。")


# --------------------------------------------------------------------------- 回执轨迹

def _iter_trace_files(root: Path, days: int):
    files = sorted(root.glob("*.jsonl"))
    return files[-days:]


def trace_projection(root: Path | None = None, days: int = 7, recent: int = 12) -> dict:
    base = (root or state_root()) / "audit/turn-traces"
    if not base.is_dir():
        return unavailable("回执轨迹目录不存在")
    kinds, hosts, models, actions, origins, per_day = Counter(), Counter(), Counter(), Counter(), Counter(), {}
    injected, candidates, rows = [], [], []
    probes = 0
    for path in _iter_trace_files(base, days):
        day = path.stem
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            kind = record.get("kind") or "unknown"
            if kind == "injection" and record.get("prompt_origin") == "test_probe":
                probes += 1  # 测试探针不代表真实使用，混进来会把平均投递条数压低近一半
                continue
            kinds[kind] += 1
            per_day.setdefault(day, Counter())[kind] += 1
            state = record.get("retrieval_state") or {}
            if kind == "injection":
                hosts[state.get("host_id") or "unknown"] += 1
                models[state.get("model_id") or "unknown"] += 1
                actions[state.get("memory_action") or "unknown"] += 1
                origins[record.get("prompt_origin") or "unknown"] += 1
                injected.append(len(record.get("injected_ids") or []))
                total = (state.get("candidates") or {}).get("total")
                if isinstance(total, int):
                    candidates.append(total)
                rows.append({"at": record.get("at"), "check": str(record.get("check_id") or "")[:8],
                             "host": state.get("host_id"), "model": state.get("model_id"),
                             "action": state.get("memory_action"), "injected": len(record.get("injected_ids") or []),
                             "candidates": total, "origin": record.get("prompt_origin")})
    if not kinds:
        return unavailable("窗口内没有回执记录", days=days, probe_injections=probes)

    def avg(values):
        return round(sum(values) / len(values), 2) if values else None
    rows.sort(key=lambda row: row.get("at") or "", reverse=True)
    return ok(window_days=days, totals=dict(kinds), probe_injections=probes, by_host=dict(hosts.most_common(12)), by_model=dict(models.most_common(12)),
              by_action=dict(actions.most_common(12)), by_origin=dict(origins.most_common(8)),
              per_day=[{"day": day, **dict(counter)} for day, counter in sorted(per_day.items())],
              injected_avg=avg(injected), candidates_avg=avg(candidates),
              injected_zero=sum(1 for value in injected if value == 0), recent=rows[:recent])


# --------------------------------------------------------------------------- 结果信号

def outcome_projection(root: Path | None = None, days: int = 30) -> dict:
    db = (root or state_root()) / "eval/outcome-signals/signals.sqlite"
    if not db.is_file():
        return unavailable("结果信号库不存在")
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat()
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as error:
        return unavailable(f"打开失败：{error}")
    try:
        total = conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0]
        bound = conn.execute("SELECT COUNT(*) FROM signals WHERE check_id IS NOT NULL").fetchone()[0]
        by_type = [dict(type=r["type"], category=r["category"], n=r["n"]) for r in conn.execute(
            "SELECT type, category, COUNT(*) n FROM signals WHERE at >= ? GROUP BY type, category ORDER BY n DESC", (since,))]
        by_host = {r["host"] or "unknown": r["n"] for r in conn.execute(
            "SELECT host, COUNT(*) n FROM signals WHERE at >= ? GROUP BY host ORDER BY n DESC", (since,))}
        per_day = [dict(day=r["day"], n=r["n"]) for r in conn.execute(
            "SELECT substr(at,1,10) day, COUNT(*) n FROM signals WHERE at >= ? GROUP BY day ORDER BY day", (since,))]
        causes = {(r["root_cause"] or "未标注"): r["n"] for r in conn.execute(
            "SELECT root_cause, COUNT(*) n FROM signals WHERE at >= ? GROUP BY root_cause", (since,))}
        last = conn.execute("SELECT MAX(at) FROM signals").fetchone()[0]
    except sqlite3.Error as error:
        return unavailable(f"查询失败：{error}")
    finally:
        conn.close()
    recent_total = sum(row["n"] for row in by_type)
    return ok(window_days=days, total_all_time=total, with_check_id=bound, last_signal_at=last,
              window_total=recent_total, by_type=by_type, by_host=by_host, per_day=per_day, root_causes=causes)


# --------------------------------------------------------------------------- 取代链（Postgres 只读）

def _dsn(root: Path) -> str | None:
    env = os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL")
    if env:
        return env
    try:
        for line in (root / "profiles/evolving-profile-api.env").read_text(encoding="utf-8").splitlines():
            if line.startswith("EVOLVING_PROFILE_API_DATABASE_URL="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def _bank_id(root: Path) -> str | None:
    data = _read_json(root / "guidance-v1/guidance-v1.json", {}) or {}
    return data.get("bank_id")


SUPERSESSION_SQL = {
    "scopes": "SELECT COALESCE(supersession_scope,'(现行)') s, COUNT(*) FROM memory_units WHERE bank_id=%s GROUP BY 1 ORDER BY 2 DESC",
    "flags": "SELECT COUNT(*) FILTER (WHERE metadata ? 'ep_conflict_with'), COUNT(*) FILTER (WHERE metadata ? 'ep_needs_review'), "
             "COUNT(*) FILTER (WHERE superseded_by_id IS NULL) FROM memory_units WHERE bank_id=%s",
    "roles": "SELECT COALESCE(metadata->>'source_role','(无)') r, COUNT(*) FROM memory_units WHERE bank_id=%s AND superseded_by_id IS NULL GROUP BY 1 ORDER BY 2 DESC",
    "obs_authority": "SELECT COALESCE(metadata->'supporting_source_authority'->>'independent_user_origin_count','0')::int > 0, COUNT(*) "
                     "FROM memory_units WHERE bank_id=%s AND metadata ? 'supporting_source_authority' AND superseded_by_id IS NULL GROUP BY 1",
    "recent": "SELECT left(id::text,8), supersession_scope, metadata->>'ep_supersession_recorded_at', "
              "left(COALESCE(metadata->>'ep_supersession_batch',''),24) FROM memory_units WHERE bank_id=%s AND supersession_scope IS NOT NULL "
              "ORDER BY metadata->>'ep_supersession_recorded_at' DESC NULLS LAST LIMIT 10",
    "recent_conflicts": "SELECT left(id::text,8), left(COALESCE(metadata->>'ep_conflict_with',''),8), left(COALESCE(metadata->>'ep_conflict_reason',''),48) "
                        "FROM memory_units WHERE bank_id=%s AND metadata ? 'ep_conflict_with' ORDER BY updated_at DESC LIMIT 10",
    "review_reasons": "SELECT left(COALESCE(metadata->>'ep_needs_review_reason','(未写原因)'),48), COUNT(*) FROM memory_units "
                      "WHERE bank_id=%s AND metadata ? 'ep_needs_review' GROUP BY 1 ORDER BY 2 DESC LIMIT 8",
}

SCOPE_LABELS = {"value": "数值取代", "duplicate": "重复", "merged": "观察合并", "retracted": "撤回"}


def run_supersession_queries(root: Path, connect=None) -> dict:
    dsn = _dsn(root)
    bank = _bank_id(root)
    if not dsn or not bank:
        return unavailable("缺少库连接串或 bank id")
    if connect is None:
        try:
            import psycopg2  # type: ignore
        except ImportError:
            return unavailable("状态服务环境没有 psycopg2")
        connect = psycopg2.connect
    conn = connect(dsn, connect_timeout=3)
    try:
        conn.set_session(readonly=True, autocommit=True) if hasattr(conn, "set_session") else None
        cur = conn.cursor()
        cur.execute("select current_database()")
        database = cur.fetchone()[0]
        if os.environ.get("EP_STATUS_EXPECT_DB", "evolving_profile") and database != os.environ.get("EP_STATUS_EXPECT_DB", "evolving_profile"):
            return unavailable(f"库名不符：{database}")
        out = {}
        for key, sql in SUPERSESSION_SQL.items():
            cur.execute(sql, (bank,))
            out[key] = cur.fetchall()
        return {"database": database, **out}
    finally:
        conn.close()


def supersession_projection(root: Path | None = None, connect=None) -> dict:
    root = root or state_root()
    try:
        raw = run_supersession_queries(root, connect)
    except Exception as error:
        return unavailable(f"查询失败：{type(error).__name__}: {str(error)[:160]}")
    if raw.get("available") is False:
        return raw
    scopes = {row[0]: int(row[1]) for row in raw["scopes"]}
    conflicts, needs_review, active = (int(v) for v in raw["flags"][0])
    total = sum(scopes.values())
    superseded = sum(count for name, count in scopes.items() if name != "(现行)")
    authority = {("独立用户来源" if row[0] else "仅助手/转述来源"): int(row[1]) for row in raw["obs_authority"]}
    return ok(total=total, active=active, superseded=superseded,
              by_scope=[{"scope": name, "label": SCOPE_LABELS.get(name, name), "count": count} for name, count in scopes.items()],
              conflicts=conflicts, needs_review=needs_review,
              source_roles={row[0]: int(row[1]) for row in raw["roles"]}, observation_authority=authority,
              recent_supersessions=[{"id": r[0], "scope": r[1], "recorded_at": r[2], "batch": r[3]} for r in raw["recent"]],
              recent_conflicts=[{"id": r[0], "with": r[1], "reason": one_line(r[2], 48)} for r in raw["recent_conflicts"]],
              review_reasons=[{"reason": one_line(r[0], 48), "count": int(r[1])} for r in raw["review_reasons"]])


# --------------------------------------------------------------------------- 偏好治理

def _import_guidance():
    _ensure_path(guidance_root())
    import preference_governance as pg  # type: ignore
    return pg


def preference_projection(root: Path | None = None, units: list | None = None, hard_limit: int = 20) -> dict:
    root = root or state_root()
    try:
        pg = _import_guidance()
    except Exception as error:
        return unavailable(f"偏好治理模块不可用：{type(error).__name__}")
    if units is None:
        try:
            from mcp_runtime import load_repository  # type: ignore
            units = load_repository(root / "guidance-v1/guidance-v1.json").active_units()
        except Exception as error:
            return unavailable(f"读不到现行偏好：{type(error).__name__}: {str(error)[:120]}")
    config = pg.load_config()
    views = [(unit, pg.governance_view(unit, config)) for unit in units]
    n = len(views)

    def share(count):
        return {"count": count, "of": n, "rate": round(count / n, 4) if n else None}
    tiers, kinds, dims, strengths, derived = Counter(), Counter(), Counter(), Counter(), Counter()
    with_domain = with_media = with_project = with_applies = with_exceptions = 0
    hard = []
    for unit, view in views:
        tiers[view.get("tier") or "unknown"] += 1
        kinds[view.get("kind") or "unknown"] += 1
        dims[view.get("dimension") or "unknown"] += 1
        strengths[view.get("evidence_strength") or "unknown"] += 1
        derived[view.get("derived_by") or "unknown"] += 1
        scope = view.get("scope") or {}
        with_domain += bool(scope.get("domains"))
        with_media += bool(scope.get("media"))
        with_project += bool(scope.get("project_ids"))
        with_applies += bool(view.get("applies_when"))
        with_exceptions += bool(view.get("exceptions"))
        if view.get("hard_predicate") or view.get("kind") == "hard_predicate":
            predicate = view.get("hard_predicate") or {}
            hard.append({"id": str(unit.get("id") or "")[:40], "type": predicate.get("type"), "basis": predicate.get("basis"),
                         "tier": view.get("tier"), "domains": (scope.get("domains") or [])[:3],
                         "statement": one_line(view.get("statement"))})
    queue = _read_json(root / "guidance-v1/preference-review-queue.json", None)
    review = {"published": n, "queue_available": isinstance(queue, dict)}
    if isinstance(queue, dict):
        statuses = Counter((item.get("status") or "unknown") for item in (queue.get("items") or {}).values()
                           if isinstance(item, dict))
        retry = sum(1 for item in (queue.get("items") or {}).values() if isinstance(item, dict) and item.get("retryable"))
        review.update(queue_status=dict(statuses), retryable=retry, queue_total=sum(statuses.values()),
                      queue_updated_at=queue.get("updated_at"))
    backlog = _read_json(root / "guidance-v1/codex-consolidation.json", None)
    if isinstance(backlog, dict):
        review["unreviewed_candidates"] = (backlog.get("state_counts") or {}).get("needs_semantic_review")
        review["candidate_states"] = backlog.get("state_counts")
        review["candidates_at"] = backlog.get("at")
    review["pass_line"] = (config.get("review") or {}).get("pass_line")
    return ok(units=n, tiers=dict(tiers), kinds=dict(kinds), dimensions=dict(dims.most_common(12)),
              evidence_strength=dict(strengths), derived_by=dict(derived),
              coverage={"domains": share(with_domain), "media": share(with_media), "projects": share(with_project),
                        "applies_when": share(with_applies), "exceptions": share(with_exceptions)},
              hard_predicates=hard[:hard_limit], hard_predicate_count=len(hard), review=review,
              switches=dict(config.get("switches") or {}))


# --------------------------------------------------------------------------- 知识库治理

def _kb_modules():
    _ensure_path(host_adapter_root())
    from lib import knowledge_plane as kp  # type: ignore
    from lib import kb_governance as gov  # type: ignore
    return kp, gov


def _doc_ref(path) -> str:
    """文档引用：文字开启时给挂载点加路径（截断），关闭时只给挂载点加短哈希。"""
    text = str(path or "")
    if show_text():
        return text[:96]
    mount, _, rest = text.partition(":")
    digest = hashlib.sha1(rest.encode("utf-8")).hexdigest()[:8] if rest else ""
    return f"{mount}:{digest}" if rest else (hashlib.sha1(text.encode("utf-8")).hexdigest()[:8] if text else "")


def kb_projection(days: int = 30, modules=None) -> dict:
    try:
        kp, gov = modules or _kb_modules()
    except Exception as error:
        return unavailable(f"知识库治理模块不可用：{type(error).__name__}: {str(error)[:120]}")
    out: dict = {}
    errors = []

    def part(name, fn):
        try:
            return fn()
        except Exception as error:
            errors.append(f"{name}:{type(error).__name__}")
            return None
    drift = part("drift", lambda: gov.drift_check(kp))
    deps = part("dependencies", lambda: gov.dependency_review(kp, False))
    zero = part("zero_triage", lambda: gov.zero_triage(kp, days))
    ledger = part("merge_ledger", lambda: gov.merge_ledger(kp, 20))
    cadence = part("cadence", lambda: gov.review_cadence(kp))
    method = part("method_quality", lambda: gov.method_quality(kp, 90))
    rules = part("rule_ledger", lambda: kp.rule_ledger(180))
    if drift is not None:
        out["drift"] = {"docs": drift.get("docs"), "retired": drift.get("retired"), "count": len(drift.get("items") or []),
                        "items": [{"path": _doc_ref(i.get("path")), "line_no": i.get("line_no"), "token": i.get("token"),
                                   "kind": i.get("kind"), "superseded_by": _doc_ref(i.get("superseded_by")) or None}
                                  for i in (drift.get("items") or [])[:30]]}
    if deps is not None:
        pending = deps.get("pending") or []
        out["pending_review"] = {"docs": deps.get("docs"), "edges": deps.get("edges"), "count": len(pending),
                                 "items": [{k: (_doc_ref(v) if isinstance(v, str) else v) for k, v in dict(p).items()
                                            if k in ("path", "doc", "upstream", "upstream_changed_at", "reason", "since")}
                                           for p in pending[:30] if isinstance(p, dict)]}
    if zero is not None:
        def zero_rows(key):
            return [{"at": r.get("at"), "host": r.get("host"), "type": r.get("type"), "how": r.get("how"),
                     "query": one_line(r.get("query"), 40),
                     "target": _doc_ref((r.get("suggest_alias") or {}).get("path")) or None}
                    for r in (zero.get(key) or [])[:15]]
        out["zero_triage"] = {"counts": zero.get("counts"), "missing_alias": zero_rows("missing_alias"),
                              "missing_content": zero_rows("missing_content"), "soft_zero": zero_rows("soft_zero")}
    if ledger is not None:
        out["merge_ledger"] = {"counts": ledger.get("counts"), "undone": ledger.get("undone"),
                               "pending_routes": ledger.get("pending_routes"),
                               "items": [{k: (_doc_ref(v) if isinstance(v, str) else v) for k, v in dict(i).items()
                                          if k in ("id", "at", "route", "branch", "host", "target", "target_kb_id", "supersedes", "undone", "status")}
                                         for i in (ledger.get("items") or [])[:20] if isinstance(i, dict)],
                               "undo_note": "撤销入口：kb_ledger 工具的 merge_undo（按账本 id 一步还原）；控制台只读，不提供按钮。"}
    if cadence is not None:
        out["cadence"] = {"mode": cadence.get("mode"), "levels": cadence.get("levels"), "unlabeled": cadence.get("unlabeled"),
                          "overdue": cadence.get("overdue"),
                          "top": [{"path": _doc_ref(t.get("path")), "title": one_line(t.get("title"), 40), "level": t.get("level"),
                                   "age_days": t.get("age_days"), "overdue_ratio": t.get("overdue_ratio"), "reads": t.get("reads")}
                                  for t in (cadence.get("top") or [])[:5]]}
    if method is not None:
        out["method_quality"] = {key: value for key, value in method.items() if isinstance(value, (dict, int, float, str))}
    if rules is not None:
        out["rule_ledger"] = {"window_days": rules.get("window_days"), "counts": rules.get("counts"),
                              "workarounds": (rules.get("workarounds") or [])[:30],
                              "retire_candidates": (rules.get("retire_candidates") or [])[:20], "budget": rules.get("budget"),
                              "top_harmful": [{k: r.get(k) for k in ("rule", "doc", "kind", "harmful", "helpful", "replay_cases", "replay_verified")}
                                              for r in (rules.get("items") or []) if r.get("harmful")][:8],
                              "rules": len(rules.get("items") or [])}
    if not out:
        return unavailable("知识库治理全部取数失败", errors=errors)
    return ok(errors=errors, **out)


# --------------------------------------------------------------------------- 进化与约束

def _registry_mod():
    _ensure_path(host_adapter_root())
    from lib import mechanism_registry as mr  # type: ignore
    from lib import model_tiers as mt  # type: ignore
    return mr, mt


def evolution_projection(root: Path | None = None, modules=None, rules: dict | None = None) -> dict:
    root = root or state_root()
    try:
        mr, mt = modules or _registry_mod()
    except Exception as error:
        return unavailable(f"机制登记模块不可用：{type(error).__name__}: {str(error)[:120]}")
    registry = mr.load_registry()
    rows = {row["id"]: row for row in mr.list_rows(registry, root=root)}
    sunset = {}
    try:
        sunset = {item["id"]: item for item in mr.sunset_report(registry, root=root, write=False).get("items", [])}
    except Exception:
        pass
    mechanisms = []
    for mech in registry.get("mechanisms", []):
        row = rows.get(mech["id"], {})
        advice = sunset.get(mech["id"])
        mechanisms.append({
            "id": mech["id"], "name": mech.get("name"), "category": mech.get("category"), "kind": mech.get("kind"),
            "class": "补偿类" if mech.get("kind") == "model_workaround" else "不变类",
            "judgement": mech.get("judgement"), "compensates": mech.get("compensates"), "does": mech.get("does"),
            "switch": {"type": (mech.get("switch") or {}).get("type"),
                       "key": (mech.get("switch") or {}).get("key") or (mech.get("switch") or {}).get("marker"),
                       "off": (mech.get("switch") or {}).get("off")},
            "default_on_tiers": mech.get("default_on_tiers") or [], "last_verified": row.get("last_verified"),
            "verified_basis": mech.get("verified_basis"), "expires": row.get("expires"), "expired": bool(row.get("expired")),
            "dormant": bool(row.get("dormant")),
            "sunset_advice": {"action": advice["suggested_action"], "reason": advice["reason"]} if advice else None,
        })
    kinds = Counter(m["kind"] for m in mechanisms)
    tiers = []
    try:
        tiers = [{"match": row.get("match"), "mode": row.get("mode"), "tier": row.get("tier"), "layer": row.get("layer"),
                  "decided_at": row.get("decided_at"), "basis": str(row.get("basis") or "")[:120] or row.get("layer")}
                 for row in mt.model_tiers_section()]
    except Exception:
        pass
    config = {}
    try:
        config = mt.load_config()
    except Exception:
        pass
    passive = None
    try:
        passive = mt.passive_stats(root)
    except Exception:
        pass
    observed = []
    if passive:
        for model, info in sorted((passive.get("models") or {}).items(), key=lambda kv: -kv[1].get("turns", 0))[:12]:
            try:
                resolved = mt.tier_for(model, root=root)
            except Exception:
                resolved = {}
            observed.append({"model": model, "turns": info.get("turns"), "tier": resolved.get("tier"), "layer": resolved.get("layer"),
                             "basis": str(resolved.get("basis") or "")[:120] or None,
                             "arms": {arm: {"turns": cell.get("turns"), "bad_rate": cell.get("bad_rate")}
                                      for arm, cell in (info.get("arms") or {}).items()}})
    return ok(mechanisms=mechanisms, counts={"total": len(mechanisms), **dict(kinds),
                                              "compensating": kinds.get("model_workaround", 0),
                                              "expired": sum(1 for m in mechanisms if m["expired"]),
                                              "dormant": sum(1 for m in mechanisms if m["dormant"]),
                                              "sunset_advice": len(sunset)},
              sunset={"review_days": (registry.get("sunset") or {}).get("review_days"),
                      "auto_dormant": (registry.get("sunset") or {}).get("auto_dormant")},
              tier_rules=tiers, observed_models=observed,
              tier_sample={"turn_traces": (passive or {}).get("turn_traces"), "signals_total": (passive or {}).get("signals_total")},
              tier_review=(config.get("review") or {}), calibration_min=(config.get("calibration") or {}).get("min_turns"),
              rule_ledger=rules)


# --------------------------------------------------------------------------- 纪要与交接卡

def episode_projection(root: Path | None = None) -> dict:
    base = (root or state_root()) / "summaries"
    if not base.is_dir():
        return unavailable("纪要目录不存在")
    by: dict[str, list[int]] = {}
    mapped: Counter = Counter()
    source = "builtin"
    try:
        _ensure_path(events_root())
        if events_root() is None:
            raise ImportError("events 目录不在状态服务可见路径内")
        import episode_stats  # type: ignore
        by_lists, mapped_counter = episode_stats.collect(str(base))
        by = {level: list(values) for level, values in by_lists.items()}
        mapped = Counter(mapped_counter)
        source = "events.episode_stats"
    except Exception:
        for path in base.rglob("*.md"):
            if ".git" in path.parts:
                continue
            level = path.relative_to(base).parts[0]
            try:
                by.setdefault(level, []).append(path.stat().st_size)
            except OSError:
                pass
    levels = {}
    for level, sizes in sorted(by.items()):
        ordered = sorted(sizes)
        levels[level] = {"docs": len(ordered), "chars_p50": ordered[len(ordered) // 2], "chars_max": ordered[-1]}
    handoff_cap = None
    try:
        import handoff  # type: ignore
        handoff_cap = handoff.max_chars_default()
    except Exception:
        pass
    return ok(source=source, levels=levels, session_mapping=dict(mapped) or None, handoff_card_max_chars=handoff_cap,
              note="交接卡由 events/handoff.py 按会话现场生成，这里只给纪要篇数与长度分布。")


# --------------------------------------------------------------------------- 预算与离账用量

def _ledger_total(value):
    if isinstance(value, dict):
        return sum(v for v in value.values() if isinstance(v, (int, float)))
    return value


_REVIEW_CALLER = re.compile(r"(review|adjudicat|judge|verdict|audit)", re.I)


def _safe(builder) -> dict:
    try:
        return builder()
    except Exception as error:  # noqa: BLE001 - 用量汇总出错不能拖垮整个预算接口
        return unavailable(f"汇总失败：{type(error).__name__}: {str(error)[:120]}")


def budget_projection(root: Path | None = None, days: int = 14) -> dict:
    base = root or state_root()
    path = base / "state/offledger-llm-usage.jsonl"
    member_usage = _safe(lambda: member_usage_projection(base))
    if not path.is_file():
        return unavailable("离账用量文件不存在", member_usage=member_usage)
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat()
    callers: dict[str, dict] = {}
    per_day: dict[str, int] = {}
    day_callers: dict[str, dict[str, dict]] = {}
    entry_rows = {"unified_entry": 0, "no_priority_field": 0}
    models: Counter = Counter()
    rows = bad = 0
    try:
        with path.open(encoding="utf-8", errors="ignore") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                at = str(record.get("at") or "")
                if at < cutoff:
                    continue
                rows += 1
                name = record.get("caller") or record.get("scope") or "unknown"
                slot = callers.setdefault(name, {"caller": name, "calls": 0, "tokens": 0, "failed": 0})
                slot["calls"] += 1
                slot["tokens"] += int(record.get("total_tokens") or 0)
                if record.get("status") not in (None, "ok"):
                    slot["failed"] += 1
                    bad += 1
                per_day[at[:10]] = per_day.get(at[:10], 0) + int(record.get("total_tokens") or 0)
                cell = day_callers.setdefault(at[:10], {}).setdefault(name, {"calls": 0, "tokens": 0})
                cell["calls"] += 1
                cell["tokens"] += int(record.get("total_tokens") or 0)
                slot["review"] = bool(_REVIEW_CALLER.search(str(name)))
                # 统一入口（llm_budget_guard.call_model）写的记录带 priority；没有的是更早的记账方式
                entry_rows["unified_entry" if record.get("priority") else "no_priority_field"] += 1
                models[record.get("model") or "（未记录模型名）"] += 1
    except OSError as error:
        return unavailable(f"读取失败：{error}")
    ledger = _read_json(base / "state/llm-token-ledger.json", {}) or {}
    total_tokens = sum(c["tokens"] for c in callers.values())
    top = [c["caller"] for c in sorted(callers.values(), key=lambda c: -c["tokens"])[:12]]
    per_day_by_caller = []
    for day, cells in sorted(day_callers.items()):
        shown = {n: v for n, v in cells.items() if n in top}
        rest = [v for n, v in cells.items() if n not in top]
        if rest:
            shown["（其他调用方）"] = {"calls": sum(v["calls"] for v in rest), "tokens": sum(v["tokens"] for v in rest)}
        per_day_by_caller.append({"day": day, "tokens": per_day.get(day, 0), "callers": shown})
    return ok(window_days=days, calls=rows, failed=bad, tokens=total_tokens,
              by_caller=[{**c, "share": round(c["tokens"] / total_tokens, 4) if total_tokens else None}
                         for c in sorted(callers.values(), key=lambda c: -c["tokens"])[:20]],
              per_day_by_caller=per_day_by_caller, entry_rows=entry_rows,
              review_callers=[n for n, c in callers.items() if c.get("review")],
              per_day=[{"day": d, "tokens": t} for d, t in sorted(per_day.items())], by_model=dict(models.most_common(8)),
              today_ledger={"day": ledger.get("day"), "tokens": _ledger_total(ledger.get("tokens"))}, member_usage=member_usage)


# --------------------------------------------------------------------------- 主/备用模型 token 用量

USAGE_WINDOWS = (("today", 1), ("d7", 7), ("d14", 14))
UNCLASSIFIED_KEY, FALLBACK_ANY_KEY, OTHER_KEY = "legacy_unclassified", "fallback_unspecified", "other"
UNCLASSIFIED_LABEL = "未归类（旧记录）"
_DOC_HOST_PREFIXES = ("docs.", "doc.", "help.", "support.")
_DOC_PATH_HINTS = ("get-api-key", "/docs", "/doc/", "/help", "/guide", "/zh/", "/en/", "/model-studio")
USAGE_SQL = (
    "SELECT (started_at AT TIME ZONE %s)::date::text, COALESCE(model,''), status = 'error', metadata->>'member_slot', "
    "metadata->>'via_fallback', COALESCE(metadata->>'usage_estimated','') = 'true', COUNT(*), "
    "COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0) "
    "FROM llm_requests WHERE started_at >= %s GROUP BY 1,2,3,4,5,6"
)


def _usage_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(os.environ.get("EVOLVING_PROFILE_TZ") or "Asia/Shanghai")
    except Exception:  # noqa: BLE001
        return dt.timezone(dt.timedelta(hours=8))


def endpoint_problem(base_url) -> str | None:
    """地址明显是网页而不是接口时给出原因（与 API 启动时停用备用供应商的判断同一规则，只读副本）。"""
    from urllib.parse import urlparse
    text = str(base_url or "").strip()
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "地址不是 http(s) 地址"
    host, path = parsed.hostname.lower(), (parsed.path or "").lower()
    if host.startswith(_DOC_HOST_PREFIXES) or path.endswith((".html", ".htm", ".php")) or any(h in path for h in _DOC_PATH_HINTS):
        return "地址不是接口地址"
    return None


def provider_chain(root: Path) -> list[dict]:
    """设置里的供应商链：槽位 0 是主，之后是备用。只取名称、模型、状态，不带地址与密钥。"""
    settings = _read_json(root / "config/runtime-settings.json", {}) or {}
    providers = settings.get("providers") if isinstance(settings, dict) else None
    providers = providers if isinstance(providers, dict) else {}
    entries = [providers.get("primary")] + list(providers.get("fallbacks") or [])
    chain = []
    for slot, entry in enumerate(entries):
        if not isinstance(entry, dict) or not entry.get("model"):
            continue
        problem = endpoint_problem(entry.get("base_url")) if slot > 0 else None
        chain.append({"slot": slot, "role": "primary" if slot == 0 else "fallback", "name": str(entry.get("name") or "").strip() or None,
                      "model": str(entry["model"]), "status": "disabled" if problem else "active",
                      "disabled_reason": f"已停用（{problem}）" if problem else None})
    return chain


def _usage_events_offledger(root: Path, first_day: str, tz) -> list[dict]:
    path = root / "state/offledger-llm-usage.jsonl"
    if not path.is_file():
        return []
    events = []
    with path.open(encoding="utf-8", errors="ignore") as stream:
        for line in stream:
            try:
                row = json.loads(line)
                when = dt.datetime.fromisoformat(str(row["at"]).replace("Z", "+00:00"))
            except (ValueError, KeyError, TypeError):
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=dt.timezone.utc)
            day = when.astimezone(tz).date().isoformat()
            if day < first_day:
                continue
            slot = row.get("slot")
            events.append({"day": day, "model": str(row.get("model") or ""), "failed": row.get("status") not in (None, "ok"), "n": 1,
                           "inp": int(row.get("prompt_tokens") or 0), "out": int(row.get("completion_tokens") or 0),
                           "slot": slot if isinstance(slot, int) else None, "other": row.get("role") == "other",
                           "via": bool(row.get("via_fallback")), "est": bool(row.get("estimated"))})
    return events


def _usage_events_db(root: Path, since_utc: dt.datetime, tz_name: str, connect=None) -> tuple[list[dict], dict]:
    dsn = _dsn(root)
    if not dsn:
        return [], {"available": False, "reason": "缺少库连接串"}
    if connect is None:
        try:
            import psycopg2  # type: ignore
        except ImportError:
            return [], {"available": False, "reason": "状态服务环境没有 psycopg2"}
        connect = psycopg2.connect
    try:
        conn = connect(dsn, connect_timeout=3)
    except Exception as error:  # noqa: BLE001
        return [], {"available": False, "reason": f"连接失败：{type(error).__name__}"}
    try:
        conn.set_session(readonly=True, autocommit=True) if hasattr(conn, "set_session") else None
        cur = conn.cursor()
        cur.execute("select current_database()")
        database = cur.fetchone()[0]
        expect = os.environ.get("EP_STATUS_EXPECT_DB", "evolving_profile")
        if expect and database != expect:
            return [], {"available": False, "reason": f"库名不符：{database}"}
        cur.execute(USAGE_SQL, (tz_name, since_utc))
        events = []
        for day, model, failed, slot, via, est, n, inp, out in cur.fetchall():
            events.append({"day": str(day), "model": model or "", "failed": bool(failed), "n": int(n), "inp": int(inp or 0), "out": int(out or 0),
                           "slot": int(slot) if slot not in (None, "") and str(slot).lstrip("-").isdigit() else None, "other": False,
                           "via": str(via).lower() == "true", "est": bool(est)})
        return events, {"available": True}
    except Exception as error:  # noqa: BLE001
        return [], {"available": False, "reason": f"查询失败：{type(error).__name__}: {str(error)[:120]}"}
    finally:
        conn.close()


def _classify_usage(event: dict, chain: list[dict]) -> str:
    """调用归到哪一组。新记录自带槽位就直接用；旧记录只有模型名，按当前供应商链对照，对不上的单列，不并进主模型。"""
    slot = event["slot"]
    if slot is not None:
        return "primary" if slot == 0 else f"fallback_{slot}"
    if event["other"]:
        return OTHER_KEY
    hits = [m["slot"] for m in chain if m["model"] == event["model"]]
    if len(hits) == 1:
        return "primary" if hits[0] == 0 else f"fallback_{hits[0]}"
    if len(hits) > 1 and all(h > 0 for h in hits):
        return FALLBACK_ANY_KEY
    return UNCLASSIFIED_KEY


def _usage_group(key: str, chain: list[dict]) -> dict:
    base = {"key": key, "slot": None, "role": "other", "label": key, "name": None, "model": None, "status": None, "disabled_reason": None}
    member = next((m for m in chain if (key == "primary" and m["slot"] == 0) or key == f"fallback_{m['slot']}"), None)
    if member:
        base.update(slot=member["slot"], role=member["role"], name=member["name"], model=member["model"], status=member["status"],
                    disabled_reason=member["disabled_reason"],
                    label="主模型" if member["slot"] == 0 else f"备用 {member['slot']}")
    elif key == FALLBACK_ANY_KEY:
        base.update(role="fallback", label="备用（旧记录，分不出第几个）")
    elif key.startswith("fallback_") or key == "primary":
        # 新记录里出现、但现在的设置里已经没有这个槽位（供应商被删了）
        base.update(role="primary" if key == "primary" else "fallback", label="主模型" if key == "primary" else key.replace("fallback_", "备用 "), status="removed")
    elif key == OTHER_KEY:
        base.update(label="链外模型（场景覆盖等）")
    elif key == UNCLASSIFIED_KEY:
        base.update(label=UNCLASSIFIED_LABEL)
    return {**base, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "calls": 0, "failed": 0, "fallback_calls": 0, "estimated_calls": 0}


def _add_usage(slot: dict, event: dict) -> None:
    slot["input_tokens"] += event["inp"]
    slot["output_tokens"] += event["out"]
    slot["total_tokens"] += event["inp"] + event["out"]
    slot["calls"] += event["n"]
    if event["failed"]:
        slot["failed"] += event["n"]
    if event["via"]:
        slot["fallback_calls"] += event["n"]
    if event["est"]:
        slot["estimated_calls"] += event["n"]


def member_usage_projection(root: Path | None = None, now: dt.datetime | None = None, connect=None, top_models: int = 12) -> dict:
    """今天、近 7 天、近 14 天（按 Asia/Shanghai 的自然日）里主模型与每个备用模型各用了多少 token。
    账本来源两处：API 自己的 llm_requests（只读查询）和脚本侧的离账用量文件。任何一处读不到都如实写进 sources 并把 complete 设为 false。"""
    base = root or state_root()
    tz = _usage_tz()
    local_now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(tz)
    today = local_now.date()
    first_day = (today - dt.timedelta(days=max(d for _, d in USAGE_WINDOWS) - 1)).isoformat()
    since_utc = dt.datetime.combine(today - dt.timedelta(days=max(d for _, d in USAGE_WINDOWS) - 1), dt.time.min, tzinfo=tz).astimezone(dt.timezone.utc)
    chain = provider_chain(base)
    sources = {}
    events: list[dict] = []
    try:
        offledger = _usage_events_offledger(base, first_day, tz)
        sources["offledger"] = {"available": (base / "state/offledger-llm-usage.jsonl").is_file(), **({} if (base / "state/offledger-llm-usage.jsonl").is_file() else {"reason": "离账用量文件不存在"})}
        events += offledger
    except OSError as error:
        sources["offledger"] = {"available": False, "reason": f"读取失败：{type(error).__name__}"}
    db_events, sources["db"] = _usage_events_db(base, since_utc, getattr(tz, "key", "Asia/Shanghai"), connect)
    events += db_events
    if not chain:
        return unavailable("设置里没有供应商链，无法区分主与备用", sources=sources)
    windows = {}
    for name, days in USAGE_WINDOWS:
        start = (today - dt.timedelta(days=days - 1)).isoformat()
        groups: dict[str, dict] = {}
        for member in chain:
            key = "primary" if member["slot"] == 0 else f"fallback_{member['slot']}"
            groups[key] = _usage_group(key, chain)
        models: dict[str, dict] = {}
        for event in events:
            if event["day"] < start:
                continue
            key = _classify_usage(event, chain)
            _add_usage(groups.setdefault(key, _usage_group(key, chain)), event)
            label = event["model"] or "（未记录模型名）"
            row = models.setdefault(label, {"model": label, "roles": [], "input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "calls": 0, "failed": 0, "fallback_calls": 0, "estimated_calls": 0})
            _add_usage(row, event)
            if key not in row["roles"]:
                row["roles"].append(key)
        ordered = [groups[k] for k in sorted(groups, key=lambda k: (0 if k == "primary" else 1 if k.startswith("fallback_") and k != FALLBACK_ANY_KEY else 2 if k == FALLBACK_ANY_KEY else 3 if k == OTHER_KEY else 4, k))]
        total = {f: sum(g[f] for g in ordered) for f in ("input_tokens", "output_tokens", "total_tokens", "calls", "failed", "fallback_calls", "estimated_calls")}
        windows[name] = {"start_day": start, "end_day": today.isoformat(), "groups": ordered, "total": total,
                         "by_model": sorted(models.values(), key=lambda r: -r["total_tokens"])[:top_models]}
    complete = all(s.get("available") for s in sources.values())
    return ok(timezone=getattr(tz, "key", "Asia/Shanghai"), today=today.isoformat(), complete=complete, sources=sources, chain=chain, windows=windows,
              note="每组的输入、输出、合计是 token；失败的调用若账上记了消耗也计入。旧记录没有槽位字段，按模型名对照当前设置归类，对不上的单列为“未归类（旧记录）”，不并进主模型；脚本侧离账文件只保留近两天，更早的只有 API 库里的部分。")


# --------------------------------------------------------------------------- 用量告警（出错词元、供应商欠费类错误）

ALERT_ERROR_SHARE = 0.2                 # 出错词元（或出错调用）占今日用量超过这个比例就告警
ALERT_MIN_CALLS = 20                    # 按调用数判断时的最小样本，避免个位数调用凑出高比例
ALERT_CONSECUTIVE_403 = 3
ALERT_WINDOW_SECONDS = 3600
ALERT_USAGE_TAIL_BYTES = 6 * 1024 * 1024
ALERT_LOG_TAIL_BYTES = 4 * 1024 * 1024
ALERT_LOG_FILE_CAP = 40
_QUOTA_ERROR = re.compile(r"insufficient_user_quota|Arrearage", re.I)
_FORBIDDEN_ERROR = re.compile(r"HTTP Error 403|status(?:_code)?[\"': =]+403\b|\b403 Forbidden|[\"']code[\"']\s*:\s*[\"']?403\b", re.I)
_LOG_TIME = re.compile(r"(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)(?:[.,]\d+)?(Z|[+-]\d\d:?\d\d)?")


def _parse_time(text: str) -> float | None:
    try:
        value = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.astimezone()          # 没带时区的日志时间按本机时区理解
    return value.timestamp()


def _line_time(line: str) -> float | None:
    m = _LOG_TIME.search(line[:200])
    if not m:
        return None
    tz = m.group(3) or ""
    if tz and tz != "Z" and ":" not in tz:
        tz = tz[:3] + ":" + tz[3:]
    return _parse_time(f"{m.group(1)}T{m.group(2)}{tz}")


def _utc(epoch: float | None) -> str | None:
    return None if epoch is None else dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat(timespec="seconds")


def usage_alert(root: Path | None = None, now: float | None = None) -> dict:
    """今日出错词元占比、最近一小时日志里的供应商欠费类错误，合成一个显式告警对象。只读，只看文件尾部。
    level：none / warn / critical。欠费类（insufficient_user_quota、Arrearage）是 critical；出错占比高、连续 403 是 warn。
    注意：统一入口目前给出错调用记 0 词元，所以按词元算出错占比常为 0；同时按调用数算一遍（样本不少于 20 次）。"""
    base = root or state_root()
    now = time.time() if now is None else now
    day = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%d")
    window_start = now - ALERT_WINDOW_SECONDS
    today = {"day": day, "calls": 0, "tokens": 0, "error_calls": 0, "error_tokens": 0}
    recent_errors: dict[str, dict] = {}
    usage = base / "state/offledger-llm-usage.jsonl"
    reasons, evidence_times = [], []
    usage_ok = usage.is_file()
    for line in _tail_text(usage, ALERT_USAGE_TAIL_BYTES).splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        at = str(record.get("at") or "")
        failed = record.get("status") not in (None, "ok")
        tokens = int(record.get("total_tokens") or 0)
        if at[:10] == day:
            today["calls"] += 1
            today["tokens"] += tokens
            if failed:
                today["error_calls"] += 1
                today["error_tokens"] += tokens
        when = _parse_time(at) if failed else None
        if failed and when is not None and when >= window_start:
            slot = recent_errors.setdefault(str(record.get("caller") or record.get("scope") or "unknown"), {"errors": 0, "first_at": when})
            slot["errors"] += 1
            slot["first_at"] = min(slot["first_at"], when)
    level = "none"
    token_share = today["error_tokens"] / today["tokens"] if today["tokens"] else 0.0
    call_share = today["error_calls"] / today["calls"] if today["calls"] else 0.0
    if today["error_tokens"] and token_share > ALERT_ERROR_SHARE:
        reasons.append(f"今日出错词元占 {token_share * 100:.0f}%（{today['error_tokens']} / {today['tokens']}），超过 {ALERT_ERROR_SHARE * 100:.0f}%")
        level = "warn"
    elif today["calls"] >= ALERT_MIN_CALLS and call_share > ALERT_ERROR_SHARE:
        reasons.append(f"今日出错调用占 {call_share * 100:.0f}%（{today['error_calls']} / {today['calls']} 次），超过 {ALERT_ERROR_SHARE * 100:.0f}%")
        level = "warn"
    if level == "warn" and recent_errors:
        evidence_times.append(min(v["first_at"] for v in recent_errors.values()))
    log_hits: list[dict] = []
    logs_dir = base / "logs"
    try:
        logs = sorted((p for p in logs_dir.glob("*.log") if p.is_file() and p.stat().st_mtime >= window_start),
                      key=lambda p: -p.stat().st_mtime)[:ALERT_LOG_FILE_CAP]
    except OSError:
        logs = []
    for path in logs:
        file_time = path.stat().st_mtime
        counts = {"quota": [0, None], "forbidden": [0, None]}
        carried = None                 # 堆栈行本身没有时间：沿用它上面最近一条带时间的日志行
        for line in _tail_text(path, ALERT_LOG_TAIL_BYTES).splitlines():
            stamp = _line_time(line)
            if stamp is not None:
                carried = stamp
            kind = "quota" if _QUOTA_ERROR.search(line) else "forbidden" if _FORBIDDEN_ERROR.search(line) else None
            if not kind:
                continue
            when = stamp if stamp is not None else carried
            if when is None:
                when = file_time           # 上面一直没有带时间的行：只能按文件最后写入时间计
            if when < window_start:
                continue
            counts[kind][0] += 1
            counts[kind][1] = when if counts[kind][1] is None else min(counts[kind][1], when)
        for kind, (n, first) in counts.items():
            if n:
                log_hits.append({"log": path.stem, "kind": kind, "count": n, "earliest_at": _utc(first)})
    quota = [h for h in log_hits if h["kind"] == "quota"]
    forbidden = [h for h in log_hits if h["kind"] == "forbidden" and h["count"] >= ALERT_CONSECUTIVE_403]
    if quota:
        reasons.append("最近一小时日志里出现供应商欠费类错误（insufficient_user_quota / Arrearage）：" + "、".join(f"{h['log']} {h['count']} 次" for h in quota))
        level = "critical"
    if forbidden:
        reasons.append(f"最近一小时日志里连续出现 403（至少 {ALERT_CONSECUTIVE_403} 次）：" + "、".join(f"{h['log']} {h['count']} 次" for h in forbidden))
        level = level if level == "critical" else "warn"
    for h in quota + forbidden:
        evidence_times.append(_parse_time(h["earliest_at"]))
    evidence_times = [t for t in evidence_times if t is not None]
    callers = [{"caller": c, "errors": v["errors"]} for c, v in sorted(recent_errors.items(), key=lambda kv: -kv[1]["errors"])][:10]
    return ok(level=level, active=level != "none", reasons=reasons, earliest_at=_utc(min(evidence_times)) if evidence_times else None,
              affected_callers=callers, log_hits=[h for h in log_hits if h in quota + forbidden],
              today={**today, "error_token_share": round(token_share, 4), "error_call_share": round(call_share, 4)},
              window_seconds=ALERT_WINDOW_SECONDS, usage_file_present=usage_ok,
              note="出错词元占比超过 20%，或最近一小时日志出现欠费类错误（insufficient_user_quota、Arrearage）或连续 403 时告警；日志只读尾部若干兆。")


# --------------------------------------------------------------------------- 进程生效（常驻进程是否加载了最新代码与配置）

def freshness_projection() -> dict:
    """调用 process_freshness（与 scripts/process-freshness.py 同一份逻辑）。只读，不重启任何进程。"""
    try:
        import process_freshness  # type: ignore
    except Exception as error:
        return unavailable(f"process_freshness 模块不可用：{type(error).__name__}: {str(error)[:120]}")
    report = process_freshness.collect(state_root=state_root())
    if not report.get("checked"):
        return unavailable("没有找到运行中的常驻进程（LaunchAgents 或 launchctl 不可读）", services_not_running=report.get("services_not_running"))
    return ok(**{k: v for k, v in report.items() if k not in ("schema", "generated_at")}, generated_at=report.get("generated_at"),
              headline=f"有 {report['stale']} 个进程未加载最新代码或配置" if report["stale"] else "所有进程都已加载最新代码与配置")


# --------------------------------------------------------------------------- 效用看板（K9）

# 样本量低于这个数就只给“样本不足”，页面不画占比条
UTILITY_MIN_PAIRS = 30


def _utility_modules():
    _ensure_path(host_adapter_root())
    from lib import utility_config as cfg_mod  # type: ignore
    from lib import utility_data as data_mod  # type: ignore
    from lib import utility_report as report_mod  # type: ignore
    from lib.utility_credits import CreditStore  # type: ignore
    return cfg_mod, data_mod, report_mod, CreditStore


def _readonly_credit_store(CreditStore, db: Path):
    """信用库不存在时用内存空库，保证只读；存在时用只读连接。"""
    if not Path(db).exists():
        return CreditStore(":memory:"), False
    store = CreditStore.__new__(CreditStore)
    store.path = Path(db)
    store.conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    store.conn.row_factory = sqlite3.Row
    return store, True


def _utility_nightly(cfg: dict, pairs_total, nightly_module=None) -> dict:
    """K1 夜间调度的进度（lib/utility_nightly.progress_view）：最近一晚的结果、累计配对、离门槛还差多少、预计哪天到。

    字段：available, switch_env, window{timezone,start,end}, state_present,
    last_night{night,status,skip_reason,stopped_by,pairs_ingested,tokens{probe,run,judge,total},planned_turns,started_at,finished_at,executor,judge,detail,limits}|null,
    progress{pairs_total,target_pairs,pairs_remaining,reached,pace_window_nights,nights_recorded_in_window,pairs_in_window,pace_pairs_per_night,eta_nights,eta_date}。
    读不到模块或状态文件时 available=false 或 last_night=null，不报错。"""
    try:
        if nightly_module is None:
            _ensure_path(host_adapter_root())
            from lib import utility_nightly as nightly_module  # type: ignore
        view = nightly_module.progress_view(state_root(), cfg, pairs_total=int(pairs_total or 0))
        return {"available": True, **view}
    except Exception as error:  # noqa: BLE001
        return {"available": False, "reason": f"{type(error).__name__}: {str(error)[:120]}", "last_night": None, "progress": None}


def utility_projection(root: Path | None = None, modules=None) -> dict:
    """K9 效用看板：主动版（重放的配对结果，可谈因果）与被动版（回执+结果信号，只是相关）。

    每个数字都带样本量；样本不足时 ``sample_insufficient`` 为真，页面只写“样本不足（n=…）”。
    只读：不创建信用库，不写任何状态文件。"""
    try:
        C, D, U, CreditStore = modules or _utility_modules()
    except Exception as error:
        return unavailable(f"效用模块不可用：{type(error).__name__}: {str(error)[:120]}")
    cfg = C.load_config()
    days = int(cfg["data"]["window_days"])
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    turns = D.load_turns(since=since)
    signals = D.load_signals()
    covered = D.covered_sessions()
    store, present = _readonly_credit_store(CreditStore, C.resolve_path(cfg, "credits_db"))
    try:
        active = U.active_report(store, cfg)
    finally:
        try:
            store.conn.close()
        except Exception:
            pass
    passive = U.passive_report(turns, D.signals_by_check(signals), covered, cfg)
    hosts = [{"family": family, **{k: v for k, v in row.items()}} for family, row in (active.get("hosts") or {}).items()]
    inventory = {"turns_with_receipt": len(turns), "turns_with_injection": sum(1 for t in turns.values() if t.get("injected_ids")),
                 "signals_total": len(signals), "signals_with_check_id": sum(1 for s in signals if s.get("check_id")),
                 "sessions_covered": len(covered)}
    return ok(window_days=days, credits_db_present=present, inventory=inventory,
              nightly=_utility_nightly(cfg, active.get("replayed_pairs", 0)),
              active={"causal": True, "replayed_pairs": active.get("replayed_pairs", 0), "hosts": hosts,
                      "memory_tier_counts": active.get("memory_tier_counts_zh") or {}, "memory_events": active.get("memory_events", 0),
                      "memories_with_credit": active.get("memories_with_credit", 0), "top_harmful": active.get("top_harmful") or [],
                      "min_pairs_per_host": int(cfg["report"]["min_samples_per_host"]), "note": active.get("note")},
              passive={"causal": False, "by_family": [{"family": f, **row} for f, row in (passive.get("by_family") or {}).items()],
                       "overall": passive.get("overall"), "dropped_turns": passive.get("dropped_turns"), "caveat": passive.get("caveat")})


# --------------------------------------------------------------------------- 7.0 开关与机制（U4，只读）


# 名字里带这些词的键不出值；值像连接串或过长的也不出
_SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSW|DSN|CREDENTIAL|URL|URI|CONNECTION|AUTH)", re.I)
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{3,}$")
_DEFAULT_IN_TEXT = re.compile(r"默认\s*([^）)，,;；\s]+)")


def _safe_value(name: str, value) -> str | None:
    """能公开的值：开关值、数字、短字符串。密钥、连接串、过长的一律返回占位。"""
    if value is None:
        return None
    if _SECRET_NAME.search(name or ""):
        return "（已隐藏）"
    if isinstance(value, (dict, list)):
        return f"{'对象' if isinstance(value, dict) else '列表'}（{len(value)} 项）"
    text = str(value if not isinstance(value, bool) else str(value).lower())
    if "://" in text or len(text) > 80:
        return "（已隐藏）"
    return text


def _parse_env_file(path: Path) -> dict:
    values: dict = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip().removeprefix("export ").strip()] = value.strip().strip("'\"")
    return values


_SCRIPT_ASSIGN = re.compile(r"^(\s*)(?:export\s+)?([A-Z][A-Z0-9_]{3,})=(.*)$")
_SCRIPT_DEFAULT = re.compile(r"^\"?\$\{([A-Z][A-Z0-9_]{3,}):-([^}\"]*)\}\"?$")


def _parse_script_exports(root: Path, names: set) -> tuple[dict, dict, dict]:
    """启动脚本里的赋值（只认调用方点名的键）。返回 (字面赋值, `${NAME:-默认}` 形式的默认值, 附注)。
    字面赋值会盖过环境；`:-` 形式只在变量没设时生效，单独成层。缩进的行在 if 块里，附注 conditional=True（只在某些宿主/条件下执行）。
    值里带别的 $ 引用的算不出来，记为 None（命中但值未知）。目录读不到时抛 OSError。"""
    bin_dir = root / "bin"
    if not bin_dir.is_dir():
        raise FileNotFoundError(str(bin_dir))
    literal: dict = {}
    defaults: dict = {}
    meta: dict = {}
    for path in sorted(list(bin_dir.glob("*.zsh")) + list(bin_dir.glob("*.sh"))):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            hit = _SCRIPT_ASSIGN.match(line)
            if not hit or hit.group(2) not in names:
                continue
            name, raw = hit.group(2), hit.group(3).split(" #", 1)[0].strip()
            note = meta.setdefault(name, {"files": [], "conditional": False})
            note["files"].append(path.name)
            note["conditional"] = note["conditional"] or bool(hit.group(1))
            fallback = _SCRIPT_DEFAULT.match(raw)
            if fallback and fallback.group(1) == name:
                defaults[name] = fallback.group(2)
            else:
                value = raw.strip("'\"")
                literal[name] = None if "$" in value else value
    return literal, defaults, meta


# 优先级由高到低：启动脚本 export > 脚本 source 进来的环境文件（后 source 的覆盖先 source 的：本地模型设置 > 检索模型 > API 环境文件）> LaunchAgent plist 的环境变量
# > EP 自有开关文件（<状态根>/config/switches.env，只补进程环境里没有的键）> 启动脚本的 `${X:-默认}`
# > 状态服务自己的进程环境（只作参考，不是被控进程的环境）。配置文件与出厂默认在环境层之后。
LAYER_ORDER = ("launch_script", "local_models_env_file", "retrieval_env_file", "api_env_file", "launchagent", "ep_switch_file", "launch_script_default", "process_env")
SWITCH_FILE_LABEL = "EP 开关文件"


def _switch_file_layer(root: Path) -> dict:
    """EP 自有开关文件层。与钩子同一份解析（host-adapter/lib/ep_switch_file.py，按路径加载）：
    键名校验、密钥类拒绝都一致。文件不存在 = 该层未设置；模块取不到或文件读不了 = unknown。不抛错。"""
    layer = {"id": "ep_switch_file", "label": SWITCH_FILE_LABEL, "status": "unknown", "values": {}}
    try:
        base = host_adapter_root()
        if base is None:
            return layer
        import importlib.util
        spec = importlib.util.spec_from_file_location("ep_switch_file_status", base / "lib" / "ep_switch_file.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        report = module.read_switch_file(module.switch_file_path(root=root))
    except Exception:
        return layer
    layer["file"] = {"path_hint": "config/switches.env", "status": report.get("status"),
                     "skipped": len(report.get("skipped") or []), "keys": len(report.get("values") or {})}
    if report.get("status") in ("read", "missing", "disabled"):
        layer["status"], layer["values"] = "read", dict(report.get("values") or {})
    return layer


def _env_layers(root: Path, names: set | None = None) -> list[dict]:
    """每层：{id, label, status: read|unknown, values}。读不到的层 status=unknown、values 为空，不猜。"""
    layers: list[dict] = []
    try:
        literal, defaults, meta = _parse_script_exports(root, names or set())
        layers.append({"id": "launch_script", "label": "启动脚本", "status": "read", "values": literal, "meta": meta})
        layers.append({"id": "launch_script_default", "label": "启动脚本的默认值（变量没设时才生效）", "status": "read", "values": defaults, "meta": meta})
    except OSError:
        layers.append({"id": "launch_script", "label": "启动脚本", "status": "unknown", "values": {}})
        layers.append({"id": "launch_script_default", "label": "启动脚本的默认值（变量没设时才生效）", "status": "unknown", "values": {}})
    for layer_id, label, path in (("local_models_env_file", "本地模型设置（控制台）", root / "config" / "local-models.env"),
                                  ("retrieval_env_file", "检索模型环境文件", root / "config" / "retrieval-models.env"),
                                  ("api_env_file", "API 环境文件", root / "profiles" / "evolving-profile-api.env")):
        try:
            layers.append({"id": layer_id, "label": label, "status": "read", "values": _parse_env_file(path)})
        except FileNotFoundError if layer_id != "api_env_file" else ():  # optional: the launchers read them only if present
            layers.append({"id": layer_id, "label": label, "status": "read", "values": {}})
        except OSError:
            layers.append({"id": layer_id, "label": label, "status": "unknown", "values": {}})
    agents = Path(os.environ.get("EP_STATUS_LAUNCHAGENTS_DIR") or (HOME / "Library" / "LaunchAgents"))
    try:
        for plist in sorted(agents.glob("com.evolving-profile.*.plist")):
            try:
                env = (plistlib.loads(plist.read_bytes()).get("EnvironmentVariables") or {})
            except Exception:
                continue
            layers.append({"id": "launchagent", "label": f"LaunchAgent {plist.stem.removeprefix('com.evolving-profile.')}", "status": "read",
                           "values": {str(k): str(v) for k, v in env.items()}})
        if not any(l["id"] == "launchagent" for l in layers):
            if not agents.is_dir():
                raise OSError
            layers.append({"id": "launchagent", "label": "LaunchAgent", "status": "read", "values": {}})
    except OSError:
        layers.append({"id": "launchagent", "label": "LaunchAgent", "status": "unknown", "values": {}})
    layers.append(_switch_file_layer(root))
    layers.append({"id": "process_env", "label": "状态服务进程环境", "status": "read", "values": dict(os.environ)})
    return layers


def _env_sources(root: Path) -> list[tuple[str, dict]]:
    """兼容旧接口：(标签, 值) 列表，次序即优先级（不含启动脚本层与读不到的层）。"""
    order = {key: i for i, key in enumerate(LAYER_ORDER)}
    layers = [l for l in _env_layers(root) if l["status"] == "read" and l["id"] not in ("launch_script", "launch_script_default")]
    layers.sort(key=lambda l: order.get(l["id"], 99))
    return [(l["label"], l["values"]) for l in layers]


def _effective(names: list, layers: list[dict], fallback: dict | None = None) -> dict:
    """按优先级算同一开关的实际生效值与来源层。
    layers_seen：每层是 set / not_set / unknown；certain=False 表示有更高优先级的层读不到，结论可能被它改写。"""
    order = {key: i for i, key in enumerate(LAYER_ORDER)}
    ranked = sorted(layers, key=lambda l: order.get(l["id"], 99))
    seen, hits, unknown_above = [], [], []
    for layer in ranked:
        if layer["status"] != "read":
            state = "unknown"
        else:
            name = next((n for n in names if n in layer["values"]), None)
            state = "set" if name else "not_set"
        entry = {"layer": layer["id"], "label": layer["label"], "state": state}
        if state == "not_set" and layer["id"] == "launchagent":
            if any(e["layer"] == "launchagent" and e["state"] == "not_set" for e in seen):
                continue  # 十几个 LaunchAgent 没设的只留一条
            entry["label"] = "LaunchAgent（未设置的各项）"
        if state == "set":
            entry["name"] = name
            note = (layer.get("meta") or {}).get(name)
            if note:
                entry["files"], entry["conditional"] = sorted(set(note["files"])), note["conditional"]
            entry["value"] = _safe_value(name, layer["values"][name]) if layer["values"][name] is not None else "（脚本里由变量计算，读不出）"
            hits.append(entry)
        seen.append(entry)
    out = {"layers": seen}
    if hits:
        top = hits[0]
        unknown_above = [e["label"] for e in seen[:seen.index(top)] if e["state"] == "unknown"]
        out.update(value=top["value"], layer=top["layer"], layer_label=top["label"], shadowed=[h["layer"] for h in hits[1:]])
    else:
        unknown_above = [e["label"] for e in seen if e["state"] == "unknown"]
        out.update(value=(fallback or {}).get("value"), layer=(fallback or {}).get("layer"), layer_label=(fallback or {}).get("label"), shadowed=[])
    out["conditional"] = bool(hits) and bool(hits[0].get("conditional"))
    out["ambiguous"] = bool(hits) and len({h["value"] for h in hits if h["layer"] == hits[0]["layer"]}) > 1
    out["certain"] = not unknown_above and not out["ambiguous"] and not out["conditional"]
    out["unknown_layers"] = unknown_above
    return out


def _dotted_get(obj, path: str):
    for part in str(path).split("."):
        if isinstance(obj, dict) and part in obj:
            obj = obj[part]
        else:
            return False, None
    return True, obj


def _config_files(root: Path, rel: str) -> tuple[Path | None, Path | None]:
    """(部署中的文件, 仓库随附的默认文件)。两者是同一个文件时默认文件为 None。"""
    deployed = next((p for p in (runtime_root() / rel, ROOT / rel) if p.is_file()), None)
    shipped = ROOT / rel
    shipped = shipped if shipped.is_file() and (deployed is None or shipped.resolve() != deployed.resolve()) else None
    return deployed, shipped


def _bool_like(text: str | None) -> bool:
    return bool(text) and bool(re.search(r"(^|[^a-z])(false|off|0|关)", str(text), re.I))


def _count_lines(path: Path) -> int | None:
    try:
        with open(path, "rb") as handle:
            return sum(1 for line in handle if line.strip())
    except OSError:
        return None


def _count_pairs(db: Path) -> int | None:
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            return int(conn.execute("select count(*) from pair_results").fetchone()[0])
    except Exception:
        return None


def data_gates_projection(root: Path) -> list[dict]:
    """数据门进度：需要攒够样本才启用的机制，当前样本数 / 门槛。读不到时 current 为 None（页面写“无数据文件”）。"""
    try:
        C, *_ = _utility_modules()
        cfg = C.load_config()
    except Exception:
        return []
    paths = {key: Path(C.resolve_path(cfg, key)) for key in ("credits_db", "shadow_log", "arbiter_export")}
    router = cfg.get("policy_router") or {}
    arbiter = cfg.get("arbiter") or {}
    thompson = cfg.get("thompson_ranking") or {}
    gates = [
        {"id": "utility_replay_pairs", "name": "效用重放配对（每宿主）", "current": _count_pairs(paths["credits_db"]) if paths["credits_db"].exists() else None,
         "threshold": int((cfg.get("report") or {}).get("min_samples_per_host") or 0), "unit": "对", "enables": "效用看板净胜率可下结论"},
        {"id": "router_shadow", "name": "策略路由影子决策", "current": _count_lines(paths["shadow_log"]) if paths["shadow_log"].exists() else None,
         "threshold": int(router.get("min_shadow_decisions_to_enable") or 0), "unit": "条", "enables": "K7 策略路由（现为影子，开关 policy_router.enabled=" + str(bool(router.get("enabled"))).lower() + "）"},
        {"id": "arbiter_labels", "name": "仲裁标注", "current": _count_lines(paths["arbiter_export"]) if paths["arbiter_export"].exists() else None,
         "threshold": int(arbiter.get("min_labels_to_train") or 0), "unit": "条", "enables": "K8 仲裁器训练（开关 arbiter.enabled=" + str(bool(arbiter.get("enabled"))).lower() + "）"},
    ]
    gates.append({"id": "thompson_gate", "name": "汤普森排序净胜门", "current": 1 if thompson.get("gate_open") else 0, "threshold": 1, "unit": "（门是否打开）",
                  "enables": "K5 逐条效用排序（开关 thompson_ranking.enabled=" + str(bool(thompson.get("enabled"))).lower() + "，requires_net_gate=" + str(bool(thompson.get("requires_net_gate"))).lower() + "）"})
    for gate in gates:
        cur, thr = gate["current"], gate["threshold"]
        gate["progress"] = None if cur is None or not thr else round(min(1.0, cur / thr), 3)
        gate["reached"] = bool(cur is not None and thr and cur >= thr)
    return gates


def _wiring(mech: dict) -> dict | None:
    """机制登记表里的接线状态：status / effect_of_flipping / note。登记表没写的返回 None（页面按"未登记"处理，不要猜成已接线）。"""
    wiring = mech.get("wiring")
    if not isinstance(wiring, dict):
        return None
    return {"status": wiring.get("status"), "effect_of_flipping": wiring.get("effect_of_flipping"), "note": wiring.get("note")}


def switches_projection(root: Path | None = None, registry: dict | None = None) -> dict:
    """每个机制登记的开关：名称、当前值、默认值、所属机制、说明、回退办法。密钥与连接串不出。"""
    root = root or state_root()
    if registry is None:
        try:
            mr, _ = _registry_mod()
            registry = mr.load_registry()
        except Exception as error:
            return unavailable(f"机制登记模块不可用：{type(error).__name__}: {str(error)[:120]}")
    wanted = set()
    for mech in registry.get("mechanisms", []):
        sw = mech.get("switch") or {}
        wanted.update(n for n in ([sw.get("key")] + list(sw.get("aliases") or []) + list(sw.get("related") or [])) if n and _ENV_NAME.match(str(n)))
    layers = _env_layers(root, wanted)
    order = {key: i for i, key in enumerate(LAYER_ORDER)}
    sources = [(l["label"], l["values"]) for l in sorted(layers, key=lambda l: order.get(l["id"], 99)) if l["status"] == "read" and l["id"] not in ("launch_script", "launch_script_default")]
    def related_rows() -> list[dict]:
        """相关但独立的键：各自带当前值与生效值，不参与本行开关的取值（复审 A2）。非环境变量名只列名。"""
        out = []
        for name in switch.get("related") or []:
            item = {"name": name, "current": None, "is_set": False, "source": None, "effective": None}
            if _ENV_NAME.match(str(name)):
                hit = next(((label, values[name]) for label, values in sources if name in values), None)
                if hit:
                    item["current"], item["source"], item["is_set"] = _safe_value(name, hit[1]), hit[0], True
                item["effective"] = _effective([name], layers, None)
            out.append(item)
        return out

    rows = []
    for mech in registry.get("mechanisms", []):
        switch = mech.get("switch") or {}
        kind = switch.get("type") or "none"
        row = {"mechanism": mech["id"], "mechanism_name": mech.get("name"), "category": mech.get("category"),
               "class": "补偿类" if mech.get("kind") == "model_workaround" else "不变类",
               "type": kind, "name": None, "file": switch.get("file"), "current": None, "default": None, "is_set": False,
               "source": None, "aliases": [], "how_off": switch.get("off"), "note": switch.get("note") or switch.get("planned"),
               "does": mech.get("does"), "compensates": mech.get("compensates"), "restart": None, "enable_value": None,
               "wiring": _wiring(mech), "wiring_status": (mech.get("wiring") or {}).get("status") or "unrecorded", "effective": None}
        row["related"] = related_rows()
        names = [switch.get("key")] if switch.get("key") else []
        if kind == "env":
            names += [a for a in (switch.get("aliases") or []) if _ENV_NAME.match(str(a))]
            row["name"], row["aliases"] = names[0] if names else None, names[1:]
            for name in names:
                hit = next(((label, values[name]) for label, values in sources if name in values), None)
                if hit:
                    row["current"], row["source"], row["is_set"] = _safe_value(name, hit[1]), hit[0], True
                    row["name_in_use"] = name
                    break
            found = _DEFAULT_IN_TEXT.search(str(switch.get("off") or ""))
            row["default"] = found.group(1) if found else None
            row["restart"] = "api-shadow" if str(row["name"]).startswith("EVOLVING_PROFILE_API_") else "新会话"
            row["enable_value"] = "1" if _bool_like(switch.get("off")) else None
            row["effective"] = _effective(names, layers, {"value": row["default"], "layer": "registry_default", "label": "登记表里写的默认值"} if row["default"] else None)
            if row["effective"]["layer"] in ("launch_script", "launch_script_default") and not row["effective"]["conditional"]:  # 启动脚本压过环境文件，旧字段跟着改，避免两处说法不一
                row["current"], row["source"], row["is_set"] = row["effective"]["value"], row["effective"]["layer_label"], True
        elif kind == "config":
            row["name"] = switch.get("key")
            row["aliases"] = [a for a in (switch.get("aliases") or []) if not _ENV_NAME.match(str(a))]
            env_aliases = [a for a in (switch.get("aliases") or []) if _ENV_NAME.match(str(a))]
            row["env_override"] = env_aliases or None
            rel = str(switch.get("file") or "")
            deployed, shipped = _config_files(root, rel)
            if rel.endswith(".json") and deployed is not None and switch.get("key"):
                found, value = _dotted_get(_read_json(deployed, {}), switch["key"])
                row["is_set"], row["current"], row["source"] = found, _safe_value(switch["key"], value) if found else None, "部署的配置文件"
                if shipped is not None:
                    shipped_found, shipped_value = _dotted_get(_read_json(shipped, {}), switch["key"])
                    row["default"] = _safe_value(switch["key"], shipped_value) if shipped_found else None
                for alias in env_aliases:
                    hit = next(((label, values[alias]) for label, values in sources if alias in values), None)
                    if hit:
                        row["current"], row["source"], row["is_set"] = _safe_value(alias, hit[1]), f"环境变量覆盖（{hit[0]}）", True
                        break
            elif not rel.endswith(".json"):
                row["source"] = "内置默认（在代码里）"
            row["restart"] = "新会话（配置文件按需重读）"
            row["enable_value"] = None
            fallback = None
            if rel.endswith(".json") and switch.get("key"):
                if deployed is None:
                    fallback = {"value": None, "layer": "config_file", "label": "部署的配置文件（读不到）", "unknown": True}
                elif row["is_set"] and row["source"] == "部署的配置文件":
                    fallback = {"value": row["current"], "layer": "config_file", "label": "部署的配置文件"}
                elif row["default"] is not None:
                    fallback = {"value": row["default"], "layer": "shipped_default", "label": "仓库随附的默认配置"}
            eff = _effective(env_aliases, layers, fallback)
            if fallback and fallback.get("unknown") and eff["layer"] == "config_file":
                eff["certain"], eff["unknown_layers"] = False, eff["unknown_layers"] + ["部署的配置文件"]
            row["effective"] = eff
        elif kind == "code":
            row["name"] = switch.get("marker") or switch.get("key")
            row["source"] = "代码常量"
            row["restart"] = "改源码并重装运行副本"
        else:
            row["name"] = None
            row["source"] = "尚未接线"
        rows.append(row)
    counts = Counter(r["type"] for r in rows)
    return ok(rows=rows, data_gates=data_gates_projection(root), counts={"total": len(rows), **dict(counts), "set": sum(1 for r in rows if r["is_set"])},
              sources_checked=[label for label, _ in sources if not label.startswith("状态服务")],
              layer_status={l["id"]: l["status"] for l in layers if l["id"] != "launchagent"} | {"launchagent": "read" if any(l["id"] == "launchagent" and l["status"] == "read" for l in layers) else "unknown"},
              layer_priority=list(LAYER_ORDER) + ["config_file", "shipped_default"],
              switch_file=next((l.get("file") for l in layers if l["id"] == "ep_switch_file"), None),
              note="只读：当前值来自 API 环境文件、检索模型环境文件、LaunchAgent 的环境变量、EP 开关文件（config/switches.env）与部署的配置文件；宿主侧自己的环境变量不在这里读取，未设置按默认处理。含 KEY/TOKEN/URL 等字样的项一律不出值。")


# --------------------------------------------------------------------------- 总览与路由

# --------------------------------------------------------------------------- 工具用量（旧名、四入口、通道）

ENTRY_TOOLS = ("ep_find", "ep_read", "ep_status", "ep_write")


def _legacy_map() -> dict:
    """旧工具名 -> 四入口名；能导入 host-adapter 的对照表就用它，否则只靠活动日志里的 alias_of。"""
    _ensure_path(host_adapter_root())
    try:
        from lib.tool_facade_surface import LEGACY_MAP
        return {name: entry for name, (entry, _how) in LEGACY_MAP.items()}
    except Exception:  # noqa: BLE001
        return {}


def _tail_rows(path: Path, limit: int):
    from collections import deque
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            lines = deque(handle, maxlen=limit)
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _pct(values, q):
    values = sorted(v for v in values if isinstance(v, (int, float)))
    return values[min(len(values) - 1, int(q * len(values)))] if values else None


def _surface_detail(recorded: Counter, inferred: Counter, unrecorded_tools: Counter, total: int) -> dict:
    """by_surface 的口径说明：多少是记录里写明的、多少是按工具名推断的 legacy、多少推断不了。"""
    unrecorded = sum(unrecorded_tools.values())
    return {"recorded": dict(recorded), "inferred_legacy": inferred.get("legacy", 0), "unrecorded": unrecorded,
            "unrecorded_share": round(unrecorded / total, 4) if total else None,
            "unrecorded_tools": dict(unrecorded_tools.most_common(10)),
            "note": "recorded 是活动记录自带的入口面字段；inferred_legacy 是旧记录没有该字段、工具名在旧名对照表里，按名字归到 legacy；"
                    "unrecorded 是既没有字段、工具名也不在对照表里的旧记录，无法推断，保持原样。新写入的记录都带该字段（来源：host-adapter 活动日志写入处），"
                    "窗口越新 unrecorded 占比越低。"}


# 活动日志的 returned_count 从这一天起才记真实返回条数；之前统一记 0，"空返回"数里混着旧口径造成的假空返回。
RETURNED_COUNT_FIXED_ON = "2026-12-18"
EMPTY_RETURN_NOTE = ("口径变更：2026-12-18 之前活动日志里的 returned_count 一律记 0，所以那之前的调用都会被算成"
                     "\"空返回\"；此后才记真实返回条数。窗口跨过这一天时，空返回数大多是旧口径造成的，不代表真的没查到东西，"
                     "请只看这一天之后的部分（empty_returns.since_change）。")


def tool_usage_projection(root: Path | None = None, hours: int = 24 * 7, limit: int = 20000, legacy_map: dict | None = None) -> dict:
    """活动日志按工具统计：旧名与四入口可分开看（by_tool）也可合并看（merged：旧名并到它对应的入口）；
    四入口的通道子记录（record_type=facade_channel）单列 by_channel（调用、超时、失败、空返回、耗时）；
    选错分析：同一 check_id 里某次调用空返回、紧接着换了别的工具（T1 口径"先空后换"），按原名与合并名各数一遍。"""
    path = (root or state_root()) / "audit/mcp-tool-activity.jsonl"
    if not path.is_file():
        return unavailable("活动日志不存在")
    mapping = _legacy_map() if legacy_map is None else legacy_map
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)

    def when(row):
        try:
            at = dt.datetime.fromisoformat(str(row.get("at")).replace("Z", "+00:00"))
        except ValueError:
            return None
        return at if at.tzinfo else at.replace(tzinfo=dt.timezone.utc)

    by_tool, merged, channels, surfaces = {}, {}, {}, Counter()
    surface_recorded, surface_inferred, unrecorded_tools = Counter(), Counter(), Counter()
    per_prompt: dict[str, list] = {}
    parent_hits: dict[str, list] = {}
    cutover = dt.datetime.fromisoformat(RETURNED_COUNT_FIXED_ON).replace(tzinfo=dt.timezone.utc)
    empty_split = {"before": 0, "since": 0}
    for row in _tail_rows(path, limit):
        at = when(row)
        if at is None or at < since:
            continue
        tool = str(row.get("tool") or "unknown").rsplit("__", 1)[-1]
        returned = int(row.get("returned_count") or 0)
        failed = bool(row.get("failed"))
        if returned == 0 and not failed and not row.get("timed_out"):
            empty_split["before" if at < cutover else "since"] += 1
        if row.get("record_type") == "facade_channel":
            name = str(row.get("channel_tool") or tool.split(":", 1)[-1])
            bucket = channels.setdefault(name, {"calls": 0, "timed_out": 0, "failed": 0, "empty": 0, "returned": 0,
                                                "kind": row.get("channel_kind"), "parents": Counter(), "_ms": []})
            bucket["calls"] += 1
            bucket["timed_out"] += int(bool(row.get("timed_out")))
            bucket["failed"] += int(failed and not row.get("timed_out"))
            bucket["empty"] += int(returned == 0 and not failed and not row.get("timed_out"))
            bucket["returned"] += returned
            bucket["parents"][str(row.get("parent_tool") or "?")] += 1
            bucket["_ms"].append(row.get("latency_ms"))
            if row.get("parent_tool_call_id"):
                parent_hits.setdefault(str(row["parent_tool_call_id"]), []).append((name, returned))
            continue
        entry = tool if tool in ENTRY_TOOLS else (row.get("alias_of") or mapping.get(tool))
        legacy = tool not in ENTRY_TOOLS and bool(entry)
        bucket = by_tool.setdefault(tool, {"calls": 0, "failed": 0, "empty": 0, "returned": 0, "entry": entry,
                                           "legacy_name": legacy, "last_at": None})
        bucket["calls"] += 1
        bucket["failed"] += int(failed)
        bucket["empty"] += int(returned == 0 and not failed)
        bucket["returned"] += returned
        bucket["last_at"] = max(bucket["last_at"] or "", str(row.get("at")))
        group = entry or tool
        m = merged.setdefault(group, {"calls": 0, "via_new_name": 0, "via_legacy_name": 0, "failed": 0, "empty": 0, "legacy_tools": Counter()})
        m["calls"] += 1
        m["failed"] += int(failed)
        m["empty"] += int(returned == 0 and not failed)
        if legacy:
            m["via_legacy_name"] += 1
            m["legacy_tools"][tool] += 1
        else:
            m["via_new_name"] += 1
        recorded = str(row.get("tool_surface") or "").strip()
        if recorded:
            surfaces[recorded] += 1
            surface_recorded[recorded] += 1
        elif legacy:  # 旧记录没写入口面：工具名属于旧名对照表的，按名字归到 legacy（推断，不是记录）
            surfaces["legacy"] += 1
            surface_inferred["legacy"] += 1
        else:
            surfaces["unrecorded"] += 1
            unrecorded_tools[tool] += 1
        cid = str(row.get("check_id") or "")
        if cid:
            per_prompt.setdefault(cid, []).append((str(row.get("at")), tool, group, returned, failed))
    if not by_tool and not channels:
        return unavailable("窗口内没有工具调用", window_hours=hours)
    raw_switch, merged_switch = Counter(), Counter()
    for calls in per_prompt.values():
        calls.sort()
        for (_, tool, group, returned, failed), (_, tool2, group2, _r2, _f2) in zip(calls, calls[1:]):
            if returned == 0 and not failed:
                if tool2 != tool:
                    raw_switch[f"{tool}→{tool2}"] += 1
                if group2 != group:
                    merged_switch[f"{group}→{group2}"] += 1
    # 通道层面的"路由多查/选错"：同一次入口调用里该通道空返回、别的通道有返回
    for hits in parent_hits.values():
        any_hit = any(r > 0 for _, r in hits)
        for name, r in hits:
            if r == 0 and any_hit:
                channels[name]["empty_while_other_hit"] = channels[name].get("empty_while_other_hit", 0) + 1
    for bucket in channels.values():
        ms = bucket.pop("_ms")
        bucket["latency_ms_p50"], bucket["latency_ms_p90"] = _pct(ms, 0.5), _pct(ms, 0.9)
        bucket["parents"] = dict(bucket["parents"])
    for bucket in merged.values():
        bucket["legacy_tools"] = dict(bucket["legacy_tools"].most_common(20))
    total = sum(b["calls"] for b in by_tool.values())
    legacy_calls = sum(b["calls"] for b in by_tool.values() if b["legacy_name"])
    return ok(window_hours=hours, total_calls=total, legacy_name_calls=legacy_calls,
              empty_returns={"metric_changed_on": RETURNED_COUNT_FIXED_ON, "note": EMPTY_RETURN_NOTE,
                             "before_change": empty_split["before"], "since_change": empty_split["since"]},
              entry_calls=sum(b["calls"] for t, b in by_tool.items() if t in ENTRY_TOOLS),
              channel_rows=sum(b["calls"] for b in channels.values()), by_surface=dict(surfaces),
              surface_detail=_surface_detail(surface_recorded, surface_inferred, unrecorded_tools, total),
              by_tool=dict(sorted(by_tool.items(), key=lambda kv: -kv[1]["calls"])[:60]),
              merged=dict(sorted(merged.items(), key=lambda kv: -kv[1]["calls"])[:30]),
              by_channel=dict(sorted(channels.items(), key=lambda kv: -kv[1]["calls"])),
              wrong_choice={"definition": "同一 check_id 内某次调用空返回后紧接着换了工具（先空后换）",
                            "raw": dict(raw_switch.most_common(20)), "merged": dict(merged_switch.most_common(20))})


# --------------------------------------------------------------------------- 7.0 新状态补投影（交接卡、存量修正、过程记忆日志）

def _front_matter(path: Path, limit: int = 1200) -> dict:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            head = handle.read(limit)
    except OSError:
        return {}
    if not head.startswith("---\n"):
        return {}
    out = {}
    for line in head[4:].split("\n---", 1)[0].splitlines():
        key, _, value = line.partition(":")
        if value:
            out[key.strip()] = value.strip()
    return out


HANDOFF_RECEIPT_FILE = "handoff-card-receipts.jsonl"
HANDOFF_TAIL_BYTES = 512 * 1024


def _tail_text(path: Path, max_bytes: int) -> str:
    """文件尾部最多 max_bytes 字节（丢掉被截断的第一行）；文件不存在或读不到返回空串。"""
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            start = max(0, size - max_bytes)
            stream.seek(start)
            data = stream.read().decode("utf-8", "replace")
    except OSError:
        return ""
    if start > 0 and "\n" in data:
        data = data.split("\n", 1)[1]
    return data


def handoff_projection(root: Path | None = None, recent: int = 10) -> dict:
    """压缩后交接卡：卡片在压缩后首轮现场生成，生成后追加一行元数据回执到 audit/handoff-card-receipts.jsonl（时间、会话哈希、宿主、
    来源、各栏条数与字符数、正文哈希；正文默认不落盘）。这里读回执尾部，给最近几张卡的元数据；回执文件不存在（还没压缩过、
    或生成侧还是旧代码、或开关关了）时 persisted_card 为空并说明原因。另给卡片来源（纪要篇数、最新生成时间）与开关当前值。"""
    base = root or state_root()
    summaries = base / "summaries" / "session"
    files = sorted(summaries.rglob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True) if summaries.is_dir() else []
    newest = _front_matter(files[0]) if files else {}
    names = {"EVOLVING_PROFILE_POST_COMPACT_HANDOFF", "EVOLVING_PROFILE_HANDOFF_RECEIPT", "EVOLVING_PROFILE_HANDOFF_RECEIPT_BODY"}
    layers = _env_layers(base, names)
    switches = {n: _effective([n], layers, {"value": d, "layer": "code_default", "label": f"代码默认（{d}）"})
                for n, d in (("EVOLVING_PROFILE_POST_COMPACT_HANDOFF", "on"), ("EVOLVING_PROFILE_HANDOFF_RECEIPT", "on"),
                             ("EVOLVING_PROFILE_HANDOFF_RECEIPT_BODY", "off"))}
    receipt_path = base / "audit" / HANDOFF_RECEIPT_FILE
    rows = []
    for line in _tail_text(receipt_path, HANDOFF_TAIL_BYTES).splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    cards = []
    for row in reversed(rows[-recent:]):
        cards.append({k: row.get(k) for k in ("at", "session_hash", "host", "found", "source", "degraded", "truncated", "chars", "columns", "body_sha256", "error")}
                     | {"body_stored": "body" in row})        # 正文不经状态服务返回
    by_source = Counter(str(r.get("source") or ("not_found" if not r.get("found") else "unknown")) for r in rows)
    if cards:
        reason = None
    elif receipt_path.exists():
        reason = "回执文件存在但里面没有可读的行。"
    else:
        reason = "回执文件还不存在：压缩后首轮才会生成并落盘；若压缩过仍没有，说明 host-adapter 里跑的还是没有落盘回执的旧代码（需要装 lib/handoff_entry.py），或回执开关被关。"
    return ok(persisted_card=cards[0] if cards else None, last_card=cards[0] if cards else None, recent_cards=cards,
              persisted_reason=reason, receipts_in_tail=len(rows), by_source=dict(by_source),
              receipt_file={"exists": receipt_path.exists(), "bytes": receipt_path.stat().st_size if receipt_path.exists() else 0, "name": f"audit/{HANDOFF_RECEIPT_FILE}"},
              switch={"name": "EVOLVING_PROFILE_POST_COMPACT_HANDOFF", "effective": switches["EVOLVING_PROFILE_POST_COMPACT_HANDOFF"]},
              receipt_switches={n: v for n, v in switches.items() if n != "EVOLVING_PROFILE_POST_COMPACT_HANDOFF"},
              card_sources={"session_summaries": len(files), "newest_generated_at": newest.get("generated_at"), "newest_key": newest.get("key"),
                            "raw_fallback_when_no_summary": str(os.environ.get("EP_HANDOFF_RAW_FALLBACK", "1")).strip().lower() not in {"0", "off", "false", "no"}})


_DEDUPE_FILE_HINT = re.compile(r"(journal|manifest)", re.I)
SUPERSESSION_BATCH_SQL = (
    "SELECT metadata->>'ep_supersession_batch', COUNT(*), MIN(metadata->>'ep_supersession_recorded_at'), MAX(metadata->>'ep_supersession_recorded_at'), "
    "COUNT(*) FILTER (WHERE superseded_by_id IS NOT NULL) FROM memory_units WHERE bank_id=%s AND metadata ? 'ep_supersession_batch' GROUP BY 1 ORDER BY 4 DESC NULLS LAST LIMIT 60",
    "SELECT metadata->>'ep_host_generated_batch', MAX(metadata->>'ep_host_generated_kind'), COUNT(*), COUNT(*) FILTER (WHERE metadata ? 'ep_host_generated_prior'), "
    "MAX(updated_at)::text FROM memory_units WHERE bank_id=%s AND metadata ? 'ep_host_generated_batch' GROUP BY 1 ORDER BY 5 DESC NULLS LAST LIMIT 60",
)


def _db_batches(root: Path, connect=None) -> dict:
    dsn, bank = _dsn(root), _bank_id(root)
    if not dsn or not bank:
        return {"available": False, "reason": "缺少库连接串或 bank id"}
    if connect is None:
        try:
            import psycopg2  # type: ignore
        except ImportError:
            return {"available": False, "reason": "状态服务环境没有 psycopg2"}
        connect = psycopg2.connect
    try:
        conn = connect(dsn, connect_timeout=3)
    except Exception as error:  # noqa: BLE001
        return {"available": False, "reason": f"连接失败：{type(error).__name__}"}
    try:
        conn.set_session(readonly=True, autocommit=True) if hasattr(conn, "set_session") else None
        cur = conn.cursor()
        cur.execute("select current_database()")
        database = cur.fetchone()[0]
        expect = os.environ.get("EP_STATUS_EXPECT_DB", "evolving_profile")
        if expect and database != expect:
            return {"available": False, "reason": f"库名不符：{database}"}
        cur.execute(SUPERSESSION_BATCH_SQL[0], (bank,))
        supersession = cur.fetchall()
        cur.execute(SUPERSESSION_BATCH_SQL[1], (bank,))
        marked = cur.fetchall()
        return {"available": True, "supersession": supersession, "host_generated": marked}
    except Exception as error:  # noqa: BLE001
        return {"available": False, "reason": f"查询失败：{type(error).__name__}: {str(error)[:120]}"}
    finally:
        conn.close()


def _dedupe_batches(root: Path) -> dict:
    """过程记忆去重批次：记录上的 dedupe_batch（被并入的成员）与 dedupe_rep_batch（代表条目）。revert_batch 按批原样还原。"""
    path = root / "process-memory" / "records.json"
    if not path.is_file():
        return {"available": False, "reason": "过程记忆基线不存在"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return {"available": False, "reason": f"读取失败：{type(error).__name__}"}
    records = data.get("records") if isinstance(data, dict) else data
    batches: dict[str, dict] = {}
    for record in records if isinstance(records, list) else []:
        if not isinstance(record, dict):
            continue
        for key, field in (("dedupe_batch", "members"), ("dedupe_rep_batch", "representatives")):
            batch = record.get(key)
            if batch:
                slot = batches.setdefault(str(batch), {"members": 0, "representatives": 0, "latest": ""})
                slot[field] += 1
                slot["latest"] = max(slot["latest"], str(record.get("updated_at") or ""))
    return {"available": True, "batches": batches}


def _journal_files(root: Path) -> list[dict]:
    """状态目录里按约定能认出的修正日志/清单：顶层 corrections 目录，以及 audit 目录第一层名字带 journal/manifest/backfill 的文件。
    操作员用 --journal/--manifest 指到别处的文件读不到，这里不猜。"""
    out = []
    for directory, loose in ((root / "corrections", True), (root / "audit", False)):
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if not path.is_file() or path.suffix not in {".json", ".jsonl"}:
                continue
            if not loose and not (_DEDUPE_FILE_HINT.search(path.name) or "backfill" in path.name.lower()):
                continue
            entry = {"file": f"{directory.name}/{path.name}", "bytes": path.stat().st_size,
                     "modified_at": dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc).isoformat(timespec="seconds")}
            if path.suffix == ".jsonl":
                lines = _tail_rows(path, 20000)
                entry["rows"] = len(lines)
                header = next((r for r in lines if r.get("type") == "header" or r.get("batch_id")), None)
                entry["batch_id"] = (header or {}).get("batch_id")
                entry["rollback_rows"] = sum(1 for r in lines if r.get("op") == "rollback" or r.get("type") == "rolled_back")
            else:
                doc = _read_json(path, {}) or {}
                if isinstance(doc, dict):
                    entry["status"] = doc.get("status")
                    entry["generated_at"] = doc.get("generated_at") or doc.get("created_at")
                    entry["rows"] = next((doc[k] for k in ("backfilled_rows", "created", "total_records") if isinstance(doc.get(k), int)), None)
            out.append(entry)
    return out


def _events_backfill_batches(root: Path) -> list[dict]:
    """事件 is_automated 回填（events/backfill_is_automated.py）：它只改 events 表的一个标志，库里没有批次标记，
    只有清单文件（表头 tool=backfill_is_automated）。清单放在 corrections/ 才读得到；表头没有 batch_id 的老清单用文件名当批次。"""
    out = []
    directory = root / "corrections"
    if not directory.is_dir():
        return out
    for path in sorted(directory.glob("*.jsonl")):
        header, events, resumes = None, 0, 0
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    kind = '"type": "event"' in line[:40] or '"type":"event"' in line[:40]
                    if kind:
                        events += 1
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    if row.get("type") == "header" and header is None:
                        header = row
                    elif row.get("type") == "resume":
                        resumes += 1
        except OSError:
            continue
        if not header or header.get("tool") != "backfill_is_automated":
            continue
        stamp = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc).isoformat(timespec="seconds")
        out.append({"batch": header.get("batch_id") or path.stem, "kind": "事件标志回填（is_automated 由 false 改 true）", "source": f"清单文件：corrections/{path.name}",
                    "count": events, "first_at": None, "last_at": stamp, "rollbackable": events > 0,
                    "rollback_basis": f"backfill_is_automated.py --rollback <清单> --expect-db {header.get('database')}（只还原清单里由本批从 false 改成 true 的行；库名不符直接拒绝）；续跑 {resumes} 次"})
    return out


def corrections_projection(root: Path | None = None, connect=None) -> dict:
    """存量修正记录：每批一行（批次、种类、时间、条数、能否回退）。来源有三处，各自独立可用/不可用：
    库里的批次标记（取代/去重裁决 ep_supersession_batch、来源打标 ep_host_generated_batch）、过程记忆基线里的去重批次、状态目录里的日志与回填清单。"""
    base = root or state_root()
    rows: list[dict] = []
    db = _db_batches(base, connect)
    if db["available"]:
        for batch, count, first, last, superseded in db["supersession"]:
            kind = "取代/去重裁决" if str(batch).startswith("backfill-") else "取代（在线写入）"
            rows.append({"batch": batch, "kind": kind, "source": "库：ep_supersession_batch", "count": int(count), "superseded_rows": int(superseded),
                         "first_at": first, "last_at": last, "rollbackable": True,
                         "rollback_basis": "supersession_backfill.py --rollback <批次>（按批次标记整批还原）"})
        for batch, kind, count, with_prior, last in db["host_generated"]:
            rows.append({"batch": batch, "kind": f"来源打标（{kind or '未标种类'}）", "source": "库：ep_host_generated_batch", "count": int(count),
                         "first_at": None, "last_at": last, "rollbackable": int(with_prior) >= int(count),
                         "rollback_basis": f"每条带 ep_host_generated_prior 的 {int(with_prior)}/{int(count)}；回退还需要批次清单（--rollback <manifest>），清单位置不在状态目录约定位置时本服务读不到"})
    dedupe = _dedupe_batches(base)
    if dedupe["available"]:
        for batch, info in sorted(dedupe["batches"].items(), key=lambda kv: kv[1]["latest"], reverse=True):
            rows.append({"batch": batch, "kind": "过程记忆去重", "source": "过程记忆基线：dedupe_batch", "count": info["members"],
                         "representatives": info["representatives"], "first_at": None, "last_at": info["latest"] or None, "rollbackable": True,
                         "rollback_basis": "process-dedupe.py --revert <批次>（按键原样还原）"})
    files = _journal_files(base)
    rows += _events_backfill_batches(base)
    return ok(batches=rows, files=files,
              sources={"database": {"available": db["available"], "reason": db.get("reason")},
                       "process_dedupe": {"available": dedupe["available"], "reason": dedupe.get("reason")}},
              totals={"batches": len(rows), "rollbackable": sum(1 for r in rows if r["rollbackable"]), "rows_touched": sum(r["count"] for r in rows)},
              note="只读：批次来自库里的批次标记、过程记忆基线与状态目录约定位置（corrections/、audit/ 第一层）的日志文件；"
                   "事件回填清单取 audit/*backfill*.json；事件标志回填（is_automated）的清单放 corrections/，作为一批列出。时间为批次内最早/最晚记录时间，去重批次只有最晚更新时间。")


def _truthy_text(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "on", "yes"}


def _host_env_value(name: str) -> dict:
    """各宿主自己的环境里这个变量设成什么：Claude Code 看 settings.json 的 env，Codex 看 config.toml 里各 MCP 服务的 env。读不到的宿主标 unknown。"""
    out = {}
    claude = Path(os.environ.get("EP_STATUS_CLAUDE_SETTINGS") or (HOME / ".claude" / "settings.json"))
    try:
        env = (json.loads(claude.read_text(encoding="utf-8")).get("env") or {})
        out["claude-code"] = {"state": "set" if name in env else "not_set", "value": _safe_value(name, env.get(name)) if name in env else None}
    except (OSError, ValueError):
        out["claude-code"] = {"state": "unknown", "value": None}
    codex = Path(os.environ.get("EP_STATUS_CODEX_CONFIG") or (HOME / ".codex" / "config.toml"))
    try:
        import tomllib
        cfg = tomllib.loads(codex.read_text(encoding="utf-8"))
        values = [v.get("env", {}).get(name) for v in (cfg.get("mcp_servers") or {}).values() if isinstance(v, dict) and name in (v.get("env") or {})]
        out["codex"] = {"state": "set" if values else "not_set", "value": _safe_value(name, values[0]) if values else None}
    except Exception:  # noqa: BLE001
        out["codex"] = {"state": "unknown", "value": None}
    return out


def process_journal_projection(root: Path | None = None) -> dict:
    """过程记忆增量日志：大小、待压实的提交与记录条数、压实阈值，以及各宿主侧开关是否启用（默认关）。"""
    base = root or state_root()
    name = "EVOLVING_PROFILE_PROCESS_JOURNAL"
    journal = base / "process-memory" / "records.journal.jsonl"
    baseline = base / "process-memory" / "records.json"
    size = pending = commits = None
    if journal.is_file():
        size, pending, commits = journal.stat().st_size, 0, 0
        try:
            with journal.open("rb") as handle:
                for line in handle:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict):
                        commits += 1
                        pending += len(entry.get("records") or [])
        except OSError:
            pending = commits = None
    else:
        size = pending = commits = 0
    layers = _env_layers(base, {name})
    service = _effective([name], layers, {"value": "0", "layer": "code_default", "label": "代码默认（关）"})
    hosts = {host: {**info, "enabled": _truthy_text(info["value"]) if info["state"] == "set" else (False if info["state"] == "not_set" else None)}
             for host, info in _host_env_value(name).items()}
    try:
        threshold = max(1, int(os.environ.get("EVOLVING_PROFILE_PROCESS_JOURNAL_COMPACT_BYTES", 8 * 1024 * 1024)))
    except ValueError:
        threshold = 8 * 1024 * 1024
    return ok(switch=name, journal_exists=journal.is_file(), journal_bytes=size, pending_commits=commits, pending_records=pending,
              compact_threshold_bytes=threshold, over_threshold=bool(size and size >= threshold),
              baseline_bytes=baseline.stat().st_size if baseline.is_file() else None,
              service_layers=service, hosts=hosts,
              launch_script=({"value": service["value"], "conditional": service["conditional"], "layer": service["layer"],
                              "files": next((e.get("files") for e in service["layers"] if e["state"] == "set" and e["layer"].startswith("launch_script")), None),
                              "meaning": "启动脚本里写的取值；conditional=true 表示在 if 块里，只对特定宿主（脚本里按宿主 id 判断）生效"}
                             if service["layer"] and service["layer"].startswith("launch_script") else None),
              enabled_anywhere=any(h["enabled"] for h in hosts.values()) or _truthy_text(service.get("value")),
              note="开关在各宿主进程自己的环境里生效；这里读 Claude Code 的 settings.json env、Codex 的 config.toml MCP 服务 env 与状态服务可读的启动脚本、环境文件、LaunchAgent，读不到的标 unknown。没有日志文件就是 0。")


def version_projection() -> dict:
    """对外报告的版本：仓库 VERSION 与 config/release-manifest.json 的 product_version 各读各的；
    一致时给 version，不一致时 version 为 None、两者都返回并标 consistent=false。读不到的一项为 None（不猜）。"""
    base = next((p for p in (ROOT, runtime_root()) if (p / "VERSION").is_file() or (p / "config/release-manifest.json").is_file()), ROOT)
    try:
        version_file = (base / "VERSION").read_text(encoding="utf-8").strip() or None
    except OSError:
        version_file = None
    manifest = _read_json(base / "config/release-manifest.json", {}) or {}
    manifest_version = manifest.get("product_version") if isinstance(manifest, dict) else None
    known = [v for v in (version_file, manifest_version) if v]
    consistent = bool(known) and len(set(known)) == 1 and len(known) == 2
    return ok(version=known[0] if consistent else None, consistent=consistent, version_file=version_file, manifest_version=manifest_version,
              build_id=manifest.get("build_id") if isinstance(manifest, dict) else None,
              release_channel=manifest.get("release_channel") if isinstance(manifest, dict) else None,
              mismatch=None if consistent or len(known) < 2 else {"VERSION": version_file, "release-manifest.json": manifest_version},
              note=None if consistent else "VERSION 与 release-manifest.json 不一致或缺一项：两者原样返回，不替你选一个。")


HOST_CAPTURE_STALE_SECONDS = 3 * 3600


def host_capture_projection() -> dict:
    """Summary of the hourly host-capture check, so a host that silently stopped feeding EP is visible.

    Only counts and event names are returned; session ids and paths stay in the report file.
    """
    path = state_root() / "state" / "host-capture-check.json"
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        checked = dt.datetime.fromisoformat(str(report["checked_at"]).replace("Z", "+00:00"))
    except FileNotFoundError:
        return unavailable("宿主入库检查还没有跑过")
    except Exception as error:
        return unavailable(f"宿主入库检查报告读不了：{type(error).__name__}")
    hosts = []
    for row in report.get("hosts") or []:
        if not isinstance(row, dict) or row.get("status") != "attention":
            continue
        found = row.get("findings") or {}
        parts = []
        if found.get("mcp_missing"):
            parts.append("EP 工具注册丢失")
        if found.get("untrusted_hooks"):
            parts.append(f"{len(found['untrusted_hooks'])} 个钩子未被信任")
        missed = (found.get("uncaptured_sessions") or {}).get("count")
        if missed:
            parts.append(f"{missed} 个会话没入库")
        hosts.append({"host": str(row.get("host"))[:40], "problems": parts})
    age = (dt.datetime.now(dt.timezone.utc) - checked).total_seconds()
    stale = age > HOST_CAPTURE_STALE_SECONDS
    status = "attention" if hosts else ("unknown" if stale else "ok")
    headline = "；".join(f"{h['host']}：{'、'.join(h['problems']) or '需要处理'}" for h in hosts) or (
        "宿主入库检查超过 3 小时没有更新" if stale else None)
    return ok(status=status, hosts=hosts, headline=headline, checked_at=report["checked_at"], stale=stale)


def gates_projection(root: Path | None = None) -> dict:
    """样本门槛进度：要等样本攒够才能验收或启用的功能，每道门的当前 / 门槛 / 速度 / 预计到线日期。只读。"""
    import sample_gates  # 同目录模块；延迟导入，避免状态服务启动时就去读各数据源
    result = sample_gates.collect(root or state_root())
    return ok(**{k: v for k, v in result.items() if k != "schema"}, gates_schema=result["schema"])


def gates_summary(gates: dict) -> dict:
    """概览上的小摘要：总数、已到线、被卡住、最近一道预计到线日期。"""
    if not gates.get("available"):
        return {"available": False, "reason": gates.get("reason"), "detail_route": "/api/ep7/gates"}
    summary = gates.get("summary") or {}
    return {"available": True, "total": summary.get("total"), "reached": summary.get("reached"), "blocked": summary.get("blocked"),
            "next_eta": summary.get("next_eta"), "detail_route": "/api/ep7/gates"}


def checkup_projection(root: Path | None = None) -> dict:
    """人工体检待测队列：条数、颜色、各条入队理由与提示词、近期历史。只读（不跑分诊、不处理过期）。"""
    _ensure_path(host_adapter_root())
    try:
        from lib import human_checkup  # type: ignore
    except Exception as exc:  # noqa: BLE001
        return unavailable(f"人工体检模块不可用：{type(exc).__name__}")
    if not human_checkup.enabled():
        return unavailable("人工体检已关闭（EP_HUMAN_CHECKUP=off）", enabled=False, count=0, color="green")
    view = human_checkup.overview(root or state_root())
    if not show_text():  # EP_STATUS_PROJECTION_TEXT=off：题面、答案、评语都不外带，只留编号与计数
        for row in view["items"] + view["history"]:
            for q in row.get("questions") or []:
                q["text"], q["options"] = None, [{"key": o.get("key"), "text": None} for o in q.get("options") or []]
            for key in ("comment", "summary", "live", "answers"):
                row.pop(key, None)
    return ok(**view)


def overview_projection() -> dict:
    """全链路图各节点的角标：只摘各投影的一两个数。"""
    # 十几项逐个算要四五秒，先并行填好缓存，下面只是取数
    parts = [("eval", eval_projection), ("trace", trace_projection), ("outcome", outcome_projection), ("supersession", supersession_projection),
             ("preference", preference_projection), ("kb", kb_projection), ("budget", budget_projection), ("utility", utility_projection),
             ("evolution", evolution_projection, 60, EVOLUTION_MAX_BYTES), ("usage_alert", usage_alert), ("freshness", freshness_projection, 60),
             ("gates", gates_projection, 300), ("host_capture", host_capture_projection, 60)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda part: cached(*part), parts))
    e, t, o, s = (cached(key, fn) for key, fn in (("eval", eval_projection), ("trace", trace_projection),
                                                  ("outcome", outcome_projection), ("supersession", supersession_projection)))
    p, k, b, u = (cached(key, fn) for key, fn in (("preference", preference_projection), ("kb", kb_projection),
                                                     ("budget", budget_projection), ("utility", utility_projection)))
    v = cached("evolution", evolution_projection, 60, limit=EVOLUTION_MAX_BYTES)
    latest = next((run for run in reversed(e.get("runs") or []) if run.get("comparable")), None) if e.get("available") else None
    alert = cached("usage_alert", usage_alert, 30)
    fresh = cached("freshness", freshness_projection, 60)
    gates = cached("gates", gates_projection, 300)
    return ok(version=version_projection(), budget_alert=alert, gates=gates_summary(gates), host_capture=cached("host_capture", host_capture_projection, 60),
              freshness={"available": fresh["available"], "stale_processes": fresh.get("stale"), "possible_processes": fresh.get("possible"),
                         "checked": fresh.get("checked"), "headline": fresh.get("headline"), "detail_route": "/api/ep7/freshness"}, nodes={
        "write": {"available": s["available"], "headline": f"现行 {s['active']} / 总 {s['total']}" if s["available"] else None},
        "supersession": {"available": s["available"], "headline": f"已取代 {s['superseded']} · 冲突 {s['conflicts']} · 待复核 {s['needs_review']}" if s["available"] else None},
        "retrieval": {"available": e["available"], "headline": f"命中率 {latest['overall']['rate'] * 100:.1f}%" if latest and latest.get("overall") else None},
        "delivery": {"available": t["available"], "headline": f"近 {t['window_days']} 天 {t['totals'].get('injection', 0)} 次投递" if t["available"] else None},
        "receipt": {"available": t["available"], "headline": f"平均投递 {t['injected_avg']} 条" if t["available"] else None},
        "outcome": {"available": o["available"], "headline": f"30 天 {o['window_total']} 条信号" if o["available"] else None},
        "eval": {"available": e["available"], "headline": (f"{len(e.get('runs') or [])} 次运行 · " + (f"锚点未过 {len(e.get('anchors_failed') or [])}" if e.get("anchors_run") else "锚点未跑")) if e["available"] else None},
        "rules": {"available": k["available"], "headline": f"规则 {k.get('rule_ledger', {}).get('rules', 0)} 条" if k["available"] else None},
        "registry": {"available": v["available"], "headline": f"机制 {v['counts']['total']} · 补偿类 {v['counts']['compensating']}" if v["available"] else None},
        "tiers": {"available": v["available"], "headline": f"{len(v.get('tier_rules') or [])} 条分档规则" if v["available"] else None},
        "preference": {"available": p["available"], "headline": f"现行 {p['units']} 条 · 硬谓词 {p['hard_predicate_count']}" if p["available"] else None},
        "budget": {"available": b["available"], "headline": f"{b['per_day'][0]['day'][5:] if b.get('per_day') else ''} 起离账 {b['tokens'] / 10000:.0f} 万 tokens" if b["available"] else None},
        "utility": {"available": u["available"], "headline": (f"重放配对 {u['active']['replayed_pairs']} 对" if u["available"] else "暂无数据")},
    })


ROUTES = {
    "/api/ep7/overview": lambda: cached_or_last("overview", overview_projection),
    "/api/ep7/eval": lambda: cached("eval", eval_projection),
    "/api/ep7/turn-traces": lambda: cached("trace", trace_projection),
    "/api/ep7/outcome-signals": lambda: cached("outcome", outcome_projection),
    "/api/ep7/supersession": lambda: cached("supersession", supersession_projection, 60),
    "/api/ep7/preference-governance": lambda: cached("preference", preference_projection),
    "/api/ep7/kb-governance": lambda: cached("kb", kb_projection),
    "/api/ep7/evolution": lambda: cached("evolution", evolution_projection, 60, limit=EVOLUTION_MAX_BYTES),
    "/api/ep7/episodes": lambda: cached("episodes", episode_projection, 120),
    "/api/ep7/budget": lambda: cached("budget", budget_projection),
    "/api/ep7/freshness": lambda: cached("freshness", freshness_projection, 60),
    "/api/ep7/utility": lambda: cached("utility", utility_projection, 60),
    "/api/ep7/switches": lambda: cached("switches", switches_projection, 60, limit=MAX_BYTES * 6),  # 开关表要给全：一行一个开关，截掉一半会让界面漏开关
    "/api/ep7/handoff": lambda: cached("handoff", handoff_projection, 60),
    "/api/ep7/corrections": lambda: cached("corrections", corrections_projection, 120),
    "/api/ep7/process-journal": lambda: cached("process_journal", process_journal_projection, 30),
    "/api/ep7/host-capture": lambda: cached("host_capture", host_capture_projection, 60),
    "/api/ep7/version": lambda: cached("version", version_projection, 30),
    "/api/ep7/tool-usage": lambda: cached("tool_usage", tool_usage_projection, 30),
    "/api/ep7/gates": lambda: cached("gates", gates_projection, 300),
    "/api/ep7/checkup": lambda: cached("checkup", checkup_projection, 30, limit=MAX_BYTES * 4),  # 每条带提示词，放宽体积
}


def route(path: str) -> dict | None:
    handler = ROUTES.get(path)
    if handler is None:
        return None
    return handler()
