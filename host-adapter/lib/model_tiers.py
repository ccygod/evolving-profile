"""宿主模型能力分档（EP 7.0 J15/J16）。

四层裁决，由高到低：本机对照结论 > 人工覆盖 > 已知模型静态档 > 榜单先验 > 默认。
- 身份：调用方先用 lib/host_identity.resolve_model_id() 拿到标识，识别不出的是 ``unidentified:<入口>``。
- 榜单先验：只给"没见过的新模型"定初始档并提醒"有更强的模型出现"；抓取与解析分开，抓取失败不动现有结果。
- 本机对照：离线评测只测检索命中（不经宿主模型），模型相关的部分用被动统计（结果信号表 + 回执轨迹）。
- 每月复测：review 汇总以上，默认只出建议、写状态文件，auto_apply 默认关。

本模块不联网（抓取函数由调用方注入或用 urllib，超时受限）、不改配置、不写运行副本；状态一律写
``<状态根>/model-tiers/``（状态根由 EVOLVING_PROFILE_STATE_ROOT 决定，测试用临时目录）。
"""
from __future__ import annotations

import copy
import csv
import datetime as _dt
import io
import json
import math
import os
import re
import sqlite3
import statistics
from pathlib import Path
from typing import Any, Callable

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "model-tiers.json"
TIERS = ("strong", "medium", "weak")
LAYERS = ("calibration", "override", "known", "leaderboard", "default")
UNIDENTIFIED = "unidentified"


# ---------------------------------------------------------------- 配置与路径

def load_config(path: Path | str | None = None) -> dict:
    p = Path(path) if path else CONFIG_PATH
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"tier_order": list(TIERS), "defaults": {"unidentified": "medium", "unseen": "medium"}, "delivery": {},
                "known_models": [], "overrides": [], "normalize": {}, "prior": {"enabled": False, "sources": []},
                "calibration": {}, "review": {"auto_apply": False}, "_load_failed": True}


def state_root(root: Path | str | None = None) -> Path:
    if root:
        return Path(root)
    return Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")


def state_dir(root: Path | str | None = None) -> Path:
    return state_root(root) / "model-tiers"


def _now(now=None) -> _dt.datetime:
    return now if isinstance(now, _dt.datetime) else _dt.datetime.now(_dt.timezone.utc)


def _day(value) -> str:
    return _now(value).strftime("%Y-%m-%d")


def _read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- 标识规范化

_DATE_SUFFIX = re.compile(r"[-@_](?:20\d{2}-?\d{2}-?\d{2})$")
_BEDROCK_VERSION = re.compile(r"(?:-v\d+)?:\d+$")
_BRACKETS = re.compile(r"\s*[\[(][^\])]*[\])]")


def normalize_model_id(raw: Any, config: dict | None = None) -> str:
    """同一模型的不同写法归一：小写、去 [1m] 这类上下文标记、去路由前缀与区域前缀、
    去日期后缀与 -latest 与 bedrock 版本尾、版本号点改横线。识别不出的 ``unidentified:*`` 原样（小写）返回。"""
    text = str(raw or "").strip().lower()
    if not text:
        return f"{UNIDENTIFIED}:empty"
    if text.startswith(UNIDENTIFIED):
        return text
    cfg = (config or load_config()).get("normalize") or {}
    if cfg.get("strip_context_markers", True):
        text = _BRACKETS.sub("", text).strip()
    text = re.sub(r"\s+", "-", text)
    prefixes = set(cfg.get("route_prefixes") or [])
    while "/" in text:
        head, rest = text.split("/", 1)
        if head in prefixes or not prefixes:
            text = rest
        else:
            text = rest  # 未知路由前缀同样只取最后一段
    regions = "|".join(re.escape(r) for r in cfg.get("bedrock_region_prefixes") or [])
    vendors = "|".join(re.escape(v) for v in cfg.get("bedrock_vendor_prefixes") or [])
    if regions:
        text = re.sub(rf"^(?:{regions})\.(?=[a-z0-9-]+\.)", "", text)
    if vendors:
        text = re.sub(rf"^(?:{vendors})\.", "", text)
    text = _BEDROCK_VERSION.sub("", text)
    tags = cfg.get("route_suffix_tags") or []
    if tags:
        text = re.sub(r":(?:" + "|".join(re.escape(t) for t in tags) + r")$", "", text)
    text = re.sub(r"-latest$", "", text)
    text = _DATE_SUFFIX.sub("", text)
    text = re.sub(r"(?<=\d)\.(?=\d)", "-", text)
    text = re.sub(r"[_]+", "-", text)
    text = re.sub(r"-{2,}", "-", text).strip("-:")
    return (cfg.get("aliases") or {}).get(text, text) or f"{UNIDENTIFIED}:empty"


def is_unidentified(model_id: Any) -> bool:
    return str(model_id or "").strip().lower().startswith(UNIDENTIFIED) or not str(model_id or "").strip()


# ---------------------------------------------------------------- 四层裁决

def _calibration(root) -> dict:
    return (_read_json(state_dir(root) / "calibration.json", {}) or {}).get("models") or {}


def _prior(root) -> dict:
    return (_read_json(state_dir(root) / "prior-latest.json", {}) or {}).get("models") or {}


def _first_match(rows: list[dict], normalized: str):
    for row in rows or []:
        try:
            if row.get("tier") in TIERS and re.search(str(row["match"]), normalized):
                return row
        except (re.error, KeyError):
            continue
    return None


def tier_for(model_id: Any, *, config: dict | None = None, root: Path | str | None = None, now=None) -> dict:
    """返回 {tier, layer, decided_at, basis, model_id, normalized, ...}。每次都带依据哪一层、何时定的。"""
    cfg = config or load_config()
    normalized = normalize_model_id(model_id, cfg)
    base = {"model_id": str(model_id or ""), "normalized": normalized}
    defaults = cfg.get("defaults") or {}
    if is_unidentified(normalized):
        tier = defaults.get("unidentified") if defaults.get("unidentified") in TIERS else "medium"
        return {**base, "tier": tier, "layer": "default", "decided_at": None, "basis": "模型标识未识别，取 defaults.unidentified"}
    cal = _calibration(root).get(normalized)
    if isinstance(cal, dict) and cal.get("tier") in TIERS:
        age = _age_days(cal.get("decided_at"), now)
        stale_after = (cfg.get("calibration") or {}).get("stale_after_days", 45)
        return {**base, "tier": cal["tier"], "layer": "calibration", "decided_at": cal.get("decided_at"),
                "basis": cal.get("basis") or "本机对照", "stale": bool(age is not None and age > stale_after)}
    row = _first_match(cfg.get("overrides") or [], normalized)
    if row:
        return {**base, "tier": row["tier"], "layer": "override", "decided_at": row.get("decided_at"), "basis": row.get("reason") or "人工覆盖"}
    row = _first_match(cfg.get("known_models") or [], normalized)
    if row:
        return {**base, "tier": row["tier"], "layer": "known", "decided_at": row.get("decided_at"), "basis": row.get("basis"),
                "provisional": bool(row.get("provisional"))}
    pri = _prior(root).get(normalized)
    if isinstance(pri, dict) and pri.get("tier") in TIERS:
        return {**base, "tier": pri["tier"], "layer": "leaderboard", "decided_at": pri.get("decided_at"),
                "basis": f"榜单先验（{pri.get('sources', '?')} 个来源，分位 {pri.get('percentile')}）", "provisional": True}
    tier = defaults.get("unseen") if defaults.get("unseen") in TIERS else "medium"
    return {**base, "tier": tier, "layer": "default", "decided_at": None, "basis": "未见过的模型，取 defaults.unseen"}


def _age_days(day, now=None):
    try:
        then = _dt.datetime.strptime(str(day)[:10], "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return None
    return (_now(now) - then).days


# ---------------------------------------------------------------- J15 分档投递配置

def delivery_for_tier(tier: str, config: dict | None = None) -> dict:
    """某档的 delivery 覆盖：{mode, annotate{...}, injection{...}}（深拷贝）。"""
    cfg = config or load_config()
    block = (cfg.get("delivery") or {}).get(tier if tier in TIERS else "medium") or {}
    return copy.deepcopy({"mode": block.get("mode", "annotate"), "annotate": block.get("annotate", {}), "injection": block.get("injection", {})})


def delivery_for_model(model_id: Any, *, config: dict | None = None, root=None, now=None) -> dict:
    cfg = config or load_config()
    verdict = tier_for(model_id, config=cfg, root=root, now=now)
    return {"tier": verdict["tier"], "layer": verdict["layer"], "decided_at": verdict["decided_at"], **delivery_for_tier(verdict["tier"], cfg)}


def mode_for_model(model_id: Any, **kw) -> str:
    """与 recall_delivery.mode_for_model 同签名同语义的替换件：按档返回 legacy|annotate。"""
    return delivery_for_model(model_id, **kw)["mode"]


def model_tiers_section(config: dict | None = None, root=None) -> list[dict]:
    """生成 recall-policy.json 的 delivery.model_tiers 段。每行 {match, mode, tier, layer, decided_at, annotate, injection}。
    match 针对 normalize_model_id() 之后的标识（行内 match_normalized=true），先匹配先用：本机对照 > 人工覆盖 > 已知 > 榜单先验。
    读取方在 re.search 之前先 normalize_model_id()。"""
    cfg = config or load_config()
    rows: list[dict] = []

    def add(match, tier, layer, decided_at, basis):
        d = delivery_for_tier(tier, cfg)
        rows.append({"match": match, "match_normalized": True, "mode": d["mode"], "tier": tier, "layer": layer,
                     "decided_at": decided_at, "basis": basis, "annotate": d["annotate"], "injection": d["injection"]})

    for name, cal in sorted(_calibration(root).items()):
        if isinstance(cal, dict) and cal.get("tier") in TIERS:
            add("^" + re.escape(name) + "$", cal["tier"], "calibration", cal.get("decided_at"), cal.get("basis"))
    for row in cfg.get("overrides") or []:
        if row.get("tier") in TIERS and row.get("match"):
            add(row["match"], row["tier"], "override", row.get("decided_at"), row.get("reason"))
    for row in cfg.get("known_models") or []:
        if row.get("tier") in TIERS and row.get("match"):
            add(row["match"], row["tier"], "known", row.get("decided_at"), row.get("basis"))
    for name, pri in sorted(_prior(root).items()):
        if isinstance(pri, dict) and pri.get("tier") in TIERS:
            add("^" + re.escape(name) + "$", pri["tier"], "leaderboard", pri.get("decided_at"), "榜单先验")
    return rows


# ---------------------------------------------------------------- 榜单先验：解析（不联网）

def _dig(obj: Any, path: str):
    for part in [p for p in str(path or "").split(".") if p]:
        if isinstance(obj, dict):
            obj = obj.get(part)
        elif isinstance(obj, list) and part.isdigit() and int(part) < len(obj):
            obj = obj[int(part)]
        else:
            return None
    return obj


def _num(value) -> float | None:
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _rows_from_json(text: str, source: dict) -> list[dict]:
    data = json.loads(text)
    rows = _dig(data, source.get("json_path", "")) if source.get("json_path") else data
    if isinstance(rows, dict):
        rows = list(rows.values())
    if not isinstance(rows, list):
        raise ValueError("json_path_not_a_list")
    return [r for r in rows if isinstance(r, dict)]


def _rows_from_csv(text: str, source: dict) -> list[dict]:
    reader = csv.DictReader(io.StringIO(text), delimiter=source.get("delimiter", ","))
    return [dict(r) for r in reader]


PARSERS: dict[str, Callable[[str, dict], list[dict]]] = {
    "generic_json": _rows_from_json,
    "generic_csv": _rows_from_csv,
}


def parse_source(text: str, source: dict, config: dict | None = None) -> dict[str, dict]:
    """把一个榜单的原始文本解析成 {规范化模型标识: {rank, score, raw_name}}（同名取最好名次）。
    field_map: name 必需；rank 与 score 至少一个（只有 score 时按分数降序编名次）。"""
    cfg = config or load_config()
    parser = PARSERS.get(source.get("parser"))
    if not parser:
        raise ValueError(f"unknown_parser:{source.get('parser')}")
    fmap = source.get("field_map") or {}
    rows = parser(text, source)
    parsed: list[tuple[str, float | None, float | None]] = []
    def get(row, key):
        if not key:
            return None
        return _dig(row, key) if "." in key else row.get(key)

    for row in rows:
        name = get(row, fmap.get("name"))
        score = get(row, fmap.get("score"))
        rank = get(row, fmap.get("rank"))
        if not name or str(name).strip() == "":
            continue
        parsed.append((str(name), _num(rank), _num(score)))
    if not parsed:
        raise ValueError("no_rows")
    if all(r is None for _, r, _ in parsed):
        if all(s is None for _, _, s in parsed):
            raise ValueError("no_rank_or_score")
        order = sorted((p for p in parsed if p[2] is not None), key=lambda p: -p[2])
        parsed = [(n, float(i + 1), s) for i, (n, _, s) in enumerate(order)]
    out: dict[str, dict] = {}
    for name, rank, score in parsed:
        if rank is None:
            continue
        key = normalize_model_id(name, cfg)
        if is_unidentified(key):
            continue
        if key not in out or rank < out[key]["rank"]:
            out[key] = {"rank": rank, "score": score, "raw_name": name}
    if len(out) < int(source.get("min_models", 1)):
        raise ValueError("too_few_models")
    return out


def default_fetcher(source: dict, prior_cfg: dict) -> str:
    """真正联网的抓取（只在 refresh-prior 里用，测试注入假抓取函数）。超时、限大小、可选密钥头。"""
    import urllib.request
    headers = {"User-Agent": prior_cfg.get("user_agent", "ep-model-tiers/1")}
    env_name = source.get("api_key_env")
    if env_name and os.environ.get(env_name):
        headers[source.get("api_key_header", "Authorization")] = os.environ[env_name]
    req = urllib.request.Request(source["url"], headers=headers)
    limit = int(prior_cfg.get("max_bytes", 5_000_000))
    with urllib.request.urlopen(req, timeout=float(prior_cfg.get("timeout_seconds", 20))) as resp:  # noqa: S310
        data = resp.read(limit + 1)
    if len(data) > limit:
        raise ValueError("response_too_large")
    return data.decode("utf-8", "replace")


def _tier_from_percentile(pct: float, prior_cfg: dict) -> str:
    cuts = prior_cfg.get("tier_percentiles") or {"strong": 0.25, "medium": 0.7}
    if pct <= cuts.get("strong", 0.25):
        return "strong"
    return "medium" if pct <= cuts.get("medium", 0.7) else "weak"


def combine_sources(per_source: dict[str, dict[str, dict]], prior_cfg: dict, day: str) -> dict[str, dict]:
    """多来源合并：每个来源内名次转分位（(名次-0.5)/该来源模型数），跨来源取中位数。"""
    pcts: dict[str, list[float]] = {}
    for models in per_source.values():
        n = max(len(models), 1)
        for name, info in models.items():
            pcts.setdefault(name, []).append((info["rank"] - 0.5) / n)
    need = int(prior_cfg.get("min_sources_agree", 1))
    combined = {}
    for name, values in pcts.items():
        if len(values) < need:
            continue
        pct = round(statistics.median(values), 4)
        combined[name] = {"percentile": pct, "tier": _tier_from_percentile(pct, prior_cfg), "sources": len(values), "decided_at": day}
    return combined


def refresh_prior(*, config: dict | None = None, root=None, fetcher=None, now=None, write: bool = True) -> dict:
    """抓取并解析所有启用的来源；任何失败都只记入报告，不动现有 prior-latest.json 之外的东西；
    成功的来源合并后写带日期快照 prior/<日期>.json，并更新 prior-latest.json（至少一个来源成功且模型数够才更新）。"""
    cfg = config or load_config()
    prior_cfg = cfg.get("prior") or {}
    day = _day(now)
    report = {"day": day, "enabled": bool(prior_cfg.get("enabled")), "sources": {}, "updated_latest": False, "alerts": []}
    if not prior_cfg.get("enabled"):
        report["skipped"] = "prior.enabled=false"
        return report
    fetch = fetcher or (lambda source: default_fetcher(source, prior_cfg))
    ok: dict[str, dict] = {}
    for source in prior_cfg.get("sources") or []:
        name = source.get("name", "?")
        if not source.get("enabled"):
            report["sources"][name] = {"status": "disabled"}
            continue
        try:
            text = fetch(source)
            parsed = parse_source(text, {"min_models": prior_cfg.get("min_models_per_source", 1), **source}, cfg)
            if len(parsed) < int(prior_cfg.get("min_models_per_source", 1)):
                raise ValueError("too_few_models")
            ok[name] = parsed
            report["sources"][name] = {"status": "ok", "models": len(parsed)}
        except Exception as exc:  # noqa: BLE001 — 单个来源失败不影响其它来源和现有档位
            report["sources"][name] = {"status": "failed", "error": f"{type(exc).__name__}:{str(exc)[:160]}"}
    if not ok:
        report["skipped"] = "no_source_succeeded"
        return report
    combined = combine_sources(ok, prior_cfg, day)
    snapshot = {"schema": "ep.model-tiers.prior.v1", "day": day, "sources": {k: {m: {"rank": v["rank"], "score": v["score"]} for m, v in d.items()} for k, d in ok.items()}, "models": combined}
    previous = load_snapshots(root)
    report["alerts"] = detect_alerts(previous + [snapshot], cfg, root=root, now=now)
    if write:
        sd = state_dir(root)
        _write_json(sd / "prior" / f"{day}.json", snapshot)
        _write_json(sd / "prior-latest.json", snapshot)
        if report["alerts"]:
            with open(sd / "alerts.jsonl", "a", encoding="utf-8") as fh:
                for alert in report["alerts"]:
                    fh.write(json.dumps({"day": day, **alert}, ensure_ascii=False) + "\n")
    report["updated_latest"] = bool(write)
    return report


def load_snapshots(root=None) -> list[dict]:
    folder = state_dir(root) / "prior"
    out = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        value = _read_json(path)
        if isinstance(value, dict) and isinstance(value.get("models"), dict):
            out.append(value)
    return out


def detect_alerts(snapshots: list[dict], config: dict | None = None, *, root=None, now=None) -> list[dict]:
    """防抖提醒：模型在连续 debounce_periods 期都排进 alert_percentile 以内，且本机尚未把它定为强档，才提醒"有更强的模型出现"；
    同一模型连续两期往同一方向换档也提醒一次。只看最近 debounce_periods 期。"""
    cfg = config or load_config()
    prior_cfg = cfg.get("prior") or {}
    k = max(int(prior_cfg.get("debounce_periods", 2)), 1)
    if len(snapshots) < k:
        return []
    recent = snapshots[-k:]
    cut = float(prior_cfg.get("alert_percentile", 0.15))
    alerts = []
    for name in recent[-1]["models"]:
        if not all(name in s["models"] and s["models"][name]["percentile"] <= cut for s in recent):
            continue
        current = tier_for(name, config=cfg, root=root, now=now)
        if current["layer"] in ("calibration", "override") and current["tier"] == "strong":
            continue
        if current["layer"] == "known" and current["tier"] == "strong":
            continue
        alerts.append({"type": "stronger_model_emerging", "model": name, "percentile": [s["models"][name]["percentile"] for s in recent],
                       "current_tier": current["tier"], "current_layer": current["layer"]})
    if len(snapshots) >= k + 1:
        window = snapshots[-(k + 1):]
        rank = {t: i for i, t in enumerate(TIERS)}
        for name in recent[-1]["models"]:
            tiers = [s["models"].get(name, {}).get("tier") for s in window]
            if any(t is None for t in tiers):
                continue
            diffs = [rank[b] - rank[a] for a, b in zip(tiers, tiers[1:])]
            if all(d < 0 for d in diffs) or all(d > 0 for d in diffs):
                alerts.append({"type": "tier_drift", "model": name, "tiers": tiers})
    return alerts


# ---------------------------------------------------------------- 本机对照：被动统计（只读）

def traces_dir(root=None) -> Path:
    return state_root(root) / "audit" / "turn-traces"


def signals_db(root=None) -> Path:
    return state_root(root) / "eval" / "outcome-signals" / "signals.sqlite"


def load_turns(root=None, *, since: str | None = None) -> dict[str, dict]:
    """回执轨迹 -> {check_id: {model, arm, host, at}}。arm 取 retrieval_state.delivery_tier，没有就是 baseline（接线前的现状）。
    同一 check_id 出现多次时优先取能识别模型的那条。"""
    turns: dict[str, dict] = {}
    folder = traces_dir(root)
    for path in sorted(folder.glob("*.jsonl")) if folder.is_dir() else []:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            state = row.get("retrieval_state") or {}
            cid = row.get("check_id") or state.get("check_id")
            if not cid or (since and str(row.get("at") or "") < since):
                continue
            model = normalize_model_id(state.get("model_id"))
            entry = {"model": model, "arm": state.get("delivery_tier") or "baseline", "host": state.get("host_id"), "at": row.get("at")}
            old = turns.get(cid)
            if old is None or (is_unidentified(old["model"]) and not is_unidentified(model)):
                turns[cid] = entry
    return turns


def load_signals(root=None, *, db: Path | None = None) -> list[tuple[str, str]]:
    """结果信号表只读：[(check_id, type)]，没绑上 check_id 的不算。"""
    path = Path(db) if db else signals_db(root)
    if not path.is_file():
        return []
    conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    try:
        return [(r[0], r[1]) for r in conn.execute("select check_id, type from signals where check_id is not null and check_id != ''")]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def passive_stats(root=None, *, config: dict | None = None, since: str | None = None, db: Path | None = None) -> dict:
    """按（模型, 投递档）统计：回合数、纠正/重问次数与率、明确肯定数。样本量如实给出。"""
    cal = (config or load_config()).get("calibration") or {}
    bad = set(cal.get("bad_signal_types") or ["correction", "reask"])
    good = set(cal.get("good_signal_types") or ["explicit_positive"])
    turns = load_turns(root, since=since)
    signals = load_signals(root, db=db)
    cells: dict[tuple[str, str], dict] = {}
    for info in turns.values():
        c = cells.setdefault((info["model"], info["arm"]), {"turns": 0, "bad": 0, "good": 0, "signal_types": {}})
        c["turns"] += 1
    unbound = 0
    for cid, typ in signals:
        info = turns.get(cid)
        if not info:
            unbound += 1
            continue
        c = cells[(info["model"], info["arm"])]
        c["signal_types"][typ] = c["signal_types"].get(typ, 0) + 1
        if typ in bad:
            c["bad"] += 1
        if typ in good:
            c["good"] += 1
    models: dict[str, dict] = {}
    for (model, arm), c in sorted(cells.items()):
        c["bad_rate"] = round(c["bad"] / c["turns"], 4) if c["turns"] else None
        models.setdefault(model, {"turns": 0, "arms": {}})
        models[model]["turns"] += c["turns"]
        models[model]["arms"][arm] = c
    return {"turn_traces": len(turns), "signals_total": len(signals), "signals_without_trace": unbound, "models": models}


def _z(p1: float, n1: int, p2: float, n2: int) -> float:
    pooled = (p1 * n1 + p2 * n2) / (n1 + n2)
    se = math.sqrt(max(pooled * (1 - pooled) * (1 / n1 + 1 / n2), 1e-12))
    return (p1 - p2) / se


def compare_arms(arms: dict[str, dict], cal_cfg: dict) -> dict:
    """同一模型不同投递档的事后信号比较。样本不足（任一档 < min_turns_per_arm）一律 insufficient，不下结论。
    差异显著（z >= z_threshold 且绝对差 >= min_margin）才认为该档更好。"""
    need = int(cal_cfg.get("min_turns_per_arm", 30))
    usable = {a: c for a, c in arms.items() if c["turns"] >= need and c["bad_rate"] is not None}
    base = {"min_turns_per_arm": need, "arm_turns": {a: c["turns"] for a, c in arms.items()}}
    if len(usable) < int(cal_cfg.get("min_arms", 2)):
        return {**base, "verdict": "insufficient", "reason": f"可比的档不足 {cal_cfg.get('min_arms', 2)} 个（每档至少 {need} 回合）"}
    best = min(usable, key=lambda a: usable[a]["bad_rate"])
    out = {**base, "verdict": "no_significant_difference", "best_arm": best, "rates": {a: c["bad_rate"] for a, c in usable.items()}}
    wins = []
    for arm, c in usable.items():
        if arm == best:
            continue
        z = _z(c["bad_rate"], c["turns"], usable[best]["bad_rate"], usable[best]["turns"])
        if z >= float(cal_cfg.get("z_threshold", 1.64)) and c["bad_rate"] - usable[best]["bad_rate"] >= float(cal_cfg.get("min_margin", 0.05)):
            wins.append(arm)
    if wins:
        out["verdict"] = "arm_better"
        out["worse_arms"] = wins
    return out


# ---------------------------------------------------------------- 本机对照：离线对照框架

def offline_policy_variants(config: dict | None = None, policy: dict | None = None) -> dict[str, dict]:
    """为每一档生成一份 recall-policy 副本（只改 delivery.mode 与 delivery.annotate），供评测运行器按档各跑一遍。
    注意：评测运行器读固定路径的策略文件，要接线一个路径覆盖（见报告）才能真正按档跑。"""
    cfg = config or load_config()
    if policy is None:
        policy = json.loads((CONFIG_PATH.parent / "recall-policy.json").read_text(encoding="utf-8"))
    out = {}
    for tier in TIERS:
        d = delivery_for_tier(tier, cfg)
        variant = copy.deepcopy(policy)
        delivery = variant.setdefault("delivery", {})
        delivery["mode"] = d["mode"]
        delivery["annotate"] = {**(delivery.get("annotate") or {}), **d["annotate"]}
        delivery["model_tiers"] = []
        out[tier] = variant
    return out


def compare_offline(results: dict[str, dict]) -> dict:
    """离线结果 {档: {hit, total, chars, items}} -> 命中率/体积对比。

    离线评测只测检索命中，与宿主模型无关：同一份检索在所有模型上结果相同，所以这一层只能回答
    '这一档的投递参数让检索侧丢了多少命中、省了多少体积'，不能回答'某个模型在这一档下答得更好'。"""
    rows = {}
    for tier, r in results.items():
        total = int(r.get("total") or 0)
        rows[tier] = {"hit_rate": round(int(r.get("hit") or 0) / total, 4) if total else None, "chars": r.get("chars"), "items": r.get("items"), "total": total}
    rates = {t: v["hit_rate"] for t, v in rows.items() if v["hit_rate"] is not None}
    return {"tiers": rows, "best_hit_tier": max(rates, key=rates.get) if rates else None,
            "scope_note": "只反映检索命中与体积，不含宿主模型的使用能力；模型相关结论只来自被动统计。"}


def recommend_for_model(model_id: str, *, config: dict | None = None, root=None, stats: dict | None = None, now=None) -> dict:
    """汇总一个模型的：当前档（及依据）、榜单先验、被动统计对比，给出建议。证据不足时建议 keep。"""
    cfg = config or load_config()
    normalized = normalize_model_id(model_id, cfg)
    current = tier_for(normalized, config=cfg, root=root, now=now)
    stats = stats if stats is not None else passive_stats(root, config=cfg)
    info = (stats.get("models") or {}).get(normalized) or {"turns": 0, "arms": {}}
    comparison = compare_arms(info.get("arms") or {}, cfg.get("calibration") or {})
    suggestion, reason = current["tier"], "证据不足，保持当前档"
    if comparison["verdict"] == "arm_better":
        best = comparison["best_arm"]
        if best in TIERS and best != current["tier"]:
            suggestion = best
            reason = f"被动统计：{best} 档的纠正/重问率显著更低（{comparison['rates']}）"
        else:
            reason = f"被动统计：最佳投递档 {best}，与当前档一致或为基线，保持"
    prior = _prior(root).get(normalized)
    out = {"model": normalized, "current": current, "suggested_tier": suggestion, "changed": suggestion != current["tier"],
           "reason": reason, "samples": info.get("turns", 0), "comparison": comparison}
    if prior:
        out["prior_hint"] = {"tier": prior.get("tier"), "percentile": prior.get("percentile"), "decided_at": prior.get("decided_at")}
    if current["layer"] == "calibration" and current.get("stale"):
        out["stale_calibration"] = True
    return out


def review(*, config: dict | None = None, root=None, now=None, write: bool = True, stats: dict | None = None) -> dict:
    """每月复测：汇总榜单提醒、被动统计、过期的本机对照，输出建议调档清单。
    review.auto_apply 默认 false：只写 review/<日期>.json；打开后才把证据充分的建议写进 calibration.json。"""
    cfg = config or load_config()
    day = _day(now)
    stats = stats if stats is not None else passive_stats(root, config=cfg)
    models = sorted(set((stats.get("models") or {}).keys()) | set(_calibration(root).keys()))
    recs = [recommend_for_model(m, config=cfg, root=root, stats=stats, now=now) for m in models if not is_unidentified(m)]
    alerts = []
    alerts_path = state_dir(root) / "alerts.jsonl"
    if alerts_path.is_file():
        for line in alerts_path.read_text(encoding="utf-8").splitlines()[-50:]:
            try:
                alerts.append(json.loads(line))
            except ValueError:
                pass
    report = {"schema": "ep.model-tiers.review.v1", "day": day, "auto_apply": bool((cfg.get("review") or {}).get("auto_apply")),
              "sample_sizes": {m: v["turns"] for m, v in (stats.get("models") or {}).items()},
              "recommendations": [r for r in recs if r["changed"] or r.get("stale_calibration")],
              "unchanged": [r["model"] for r in recs if not (r["changed"] or r.get("stale_calibration"))],
              "prior_alerts": alerts, "applied": []}
    if report["auto_apply"]:
        cal_path = state_dir(root) / "calibration.json"
        cal = _read_json(cal_path, {"models": {}}) or {"models": {}}
        for r in report["recommendations"]:
            if r["changed"]:
                cal.setdefault("models", {})[r["model"]] = {"tier": r["suggested_tier"], "decided_at": day, "basis": r["reason"]}
                report["applied"].append(r["model"])
        if report["applied"] and write:
            _write_json(cal_path, cal)
    if write:
        _write_json(state_dir(root) / "review" / f"{day}.json", report)
    return report
