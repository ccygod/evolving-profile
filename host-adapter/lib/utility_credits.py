"""K4 五档信用 + K6 降级建议。独立 sqlite（默认 <状态根>/eval/utility/credits.sqlite），不碰 Postgres。

数据只追加：撤回用 revoked_at 标记（按批 batch_id 可整批撤回），不物理删除。
逐条记忆的归因只来自"干净"的证据：单删重放（scope=drop）和只送了一条记忆的整体对照（scope=set1）。
整体对照（多条记忆一起）只进 pair_results，用于宿主净胜率，不摊给每条记忆。
"""
from __future__ import annotations

import datetime as _dt
import json
import sqlite3
from pathlib import Path

from .eval_stats import wilson

TIERS = {2: "strong_helpful", 1: "helpful", 0: "neutral", -1: "harmful", -2: "strong_harmful"}
TIER_LABELS_ZH = {"strong_helpful": "明显有益", "helpful": "有益", "neutral": "无效", "harmful": "有害", "strong_harmful": "明显有害"}
INSUFFICIENT = "insufficient_samples"

SCHEMA = """
CREATE TABLE IF NOT EXISTS pair_results (
  task_id TEXT PRIMARY KEY, check_id TEXT, host TEXT, family TEXT, model TEXT, kind TEXT, stratum TEXT,
  outcome TEXT, stable INTEGER, basis TEXT, root_cause TEXT, n_memories INTEGER, batch_id TEXT, at TEXT, revoked_at TEXT);
CREATE TABLE IF NOT EXISTS memory_events (
  event_id TEXT PRIMARY KEY, task_id TEXT, memory_id TEXT, family TEXT, host TEXT, score INTEGER, tier TEXT,
  basis TEXT, stable INTEGER, scope TEXT, root_cause TEXT, gate_note TEXT, batch_id TEXT, at TEXT, revoked_at TEXT);
CREATE INDEX IF NOT EXISTS ev_mem ON memory_events(memory_id);
CREATE INDEX IF NOT EXISTS pr_family ON pair_results(family);
"""

# judge_scale_v2 / sampling_split 打开后才会建的表（按需创建，开关关着时库文件与原来一致）：
#   debug_pair_results  排错队列的配对结果，列与 pair_results 相同；不计入净胜率与 200 对门槛
#   pair_meta           每对的队列标签、选样时的处理前特征、量表原始分与连续差值（两个队列都写）
EXTRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS debug_pair_results (
  task_id TEXT PRIMARY KEY, check_id TEXT, host TEXT, family TEXT, model TEXT, kind TEXT, stratum TEXT,
  outcome TEXT, stable INTEGER, basis TEXT, root_cause TEXT, n_memories INTEGER, batch_id TEXT, at TEXT, revoked_at TEXT);
CREATE TABLE IF NOT EXISTS pair_meta (
  task_id TEXT PRIMARY KEY, check_id TEXT, family TEXT, queue TEXT, outcome TEXT, delta REAL, scale TEXT,
  sampling_json TEXT, judge_json TEXT, batch_id TEXT, at TEXT, revoked_at TEXT);
CREATE INDEX IF NOT EXISTS pm_queue ON pair_meta(queue);
"""
EXTRA_TABLES = ("debug_pair_results", "pair_meta", "mechanism_pairs")  # 末项由 lib/mechanism_ablation.py 建
QUEUE_DEBUG = "debug"
SCOPE_CORRECTION = "correction"  # 用户在真实对话里点名纠正（outcome_signals 写入），与夜间对照的 drop / set1 区分


def replayed_check_ids_ro(db: Path | str) -> set:
    """只读：已重放过的 check_id（pair_results，加上存在时的 debug_pair_results）。库不存在返回空集。"""
    if not Path(db).exists():
        return set()
    out: set = set()
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        for table in ("pair_results", "debug_pair_results"):
            try:
                out |= {r[0] for r in conn.execute(f"SELECT check_id FROM {table} WHERE revoked_at IS NULL")}
            except sqlite3.Error:
                pass
    finally:
        conn.close()
    return out


def now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def tier_for(delta: int, basis: str, stable: bool) -> int:
    """差值 + 判定依据 + 是否稳定 → 五档分。明显档要求"确定性依据或判定一致"且稳定（补跑后不翻转）。"""
    if delta == 0:
        return 0
    strong = bool(stable) and basis in ("deterministic", "judge")
    return (2 if strong else 1) * (1 if delta > 0 else -1)


class CreditStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def close(self):
        self.conn.close()

    # ---- 写（幂等：同一事件重复写入无效果）
    def _has_table(self, name: str) -> bool:
        return self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None

    def _ensure_extra(self) -> None:
        self.conn.executescript(EXTRA_SCHEMA)

    def record_pair(self, *, task: dict, family: str, outcome: str, stable: bool, basis: str, root_cause: str | None,
                    batch_id: str, queue: str | None = None) -> bool:
        """queue='debug'（排错队列）写 debug_pair_results，不进 pair_results；其余照旧。"""
        table = "pair_results"
        if queue == QUEUE_DEBUG:
            self._ensure_extra()
            table = "debug_pair_results"
        cur = self.conn.execute(
            f"INSERT OR IGNORE INTO {table} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
            (task["task_id"], task["check_id"], task.get("host"), family, task.get("model"), task.get("kind"),
             task.get("stratum"), outcome, int(bool(stable)), basis, root_cause, len(task.get("memories") or []), batch_id, now()))
        self.conn.commit()
        return cur.rowcount == 1

    def record_event(self, *, task: dict, memory_id: str, family: str, delta: int, basis: str, stable: bool, scope: str,
                     root_cause: str | None, gate_note: str, batch_id: str, at: str | None = None) -> bool:
        score = tier_for(delta, basis, stable)
        event_id = f"{task['task_id']}:{memory_id}:{scope}"
        cur = self.conn.execute("INSERT OR IGNORE INTO memory_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                                (event_id, task["task_id"], memory_id, family, task.get("host"), score, TIERS[score], basis,
                                 int(bool(stable)), scope, root_cause, gate_note, batch_id, at or now()))
        self.conn.commit()
        return cur.rowcount == 1

    def record_meta(self, *, task: dict, family: str, queue: str | None, outcome: str, delta: float | None,
                    scale: str | None, sampling: dict | None, judge: dict | None, batch_id: str) -> bool:
        """一对的附加信息（队列、处理前特征、量表原始分、连续差值）。幂等：同一 task_id 只记第一次。"""
        self._ensure_extra()
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO pair_meta VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
            (task["task_id"], task["check_id"], family, queue, outcome, delta, scale,
             json.dumps(sampling, ensure_ascii=False) if sampling is not None else None,
             json.dumps(judge, ensure_ascii=False) if judge is not None else None, batch_id, now()))
        self.conn.commit()
        return cur.rowcount == 1

    def revoke_batch(self, batch_id: str) -> int:
        stamp = now()
        n = 0
        tables = ["pair_results", "memory_events"] + [t for t in EXTRA_TABLES if self._has_table(t)]
        for table in tables:
            n += self.conn.execute(f"UPDATE {table} SET revoked_at=? WHERE batch_id=? AND revoked_at IS NULL", (stamp, batch_id)).rowcount
        self.conn.commit()
        return n

    def revoke_task(self, task_id: str) -> int:
        """撤回一条信号或一次对照记下的全部记忆分（人工改判时用）。"""
        n = self.conn.execute("UPDATE memory_events SET revoked_at=? WHERE task_id=? AND revoked_at IS NULL", (now(), task_id)).rowcount
        self.conn.commit()
        return n

    def replayed_check_ids(self) -> set:
        out = {r[0] for r in self.conn.execute("SELECT check_id FROM pair_results WHERE revoked_at IS NULL")}
        if self._has_table("debug_pair_results"):
            out |= {r[0] for r in self.conn.execute("SELECT check_id FROM debug_pair_results WHERE revoked_at IS NULL")}
        return out

    # ---- 读
    def events(self, memory_id: str | None = None) -> list[dict]:
        sql = "SELECT * FROM memory_events WHERE revoked_at IS NULL" + (" AND memory_id=?" if memory_id else "")
        return [dict(r) for r in self.conn.execute(sql, [memory_id] if memory_id else [])]

    def pairs(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM pair_results WHERE revoked_at IS NULL")]

    def debug_pairs(self) -> list[dict]:
        if not self._has_table("debug_pair_results"):
            return []
        return [dict(r) for r in self.conn.execute("SELECT * FROM debug_pair_results WHERE revoked_at IS NULL")]

    def metas(self) -> list[dict]:
        if not self._has_table("pair_meta"):
            return []
        out = []
        for r in self.conn.execute("SELECT * FROM pair_meta WHERE revoked_at IS NULL"):
            d = dict(r)
            for key in ("sampling_json", "judge_json"):
                try:
                    d[key[:-5]] = json.loads(d.pop(key) or "null")
                except ValueError:
                    d[key[:-5]] = None
            out.append(d)
        return out


def summarize_events(events: list[dict], cfg: dict) -> dict:
    """一组事件 → 五档计数、均值、有益/有害占比及 Wilson 区间、标签。n 不足标 insufficient_samples。"""
    c = cfg["credits"]
    n = len(events)
    counts = {name: 0 for name in TIERS.values()}
    for e in events:
        counts[e["tier"]] += 1
    total = sum(e["score"] for e in events)
    mean = total / n if n else 0.0
    helpful = counts["helpful"] + counts["strong_helpful"]
    harmful = counts["harmful"] + counts["strong_harmful"]
    if n < int(c["min_samples"]):
        label = INSUFFICIENT
    elif mean >= c["strong_mean"]:
        label = "strong_helpful"
    elif mean >= c["weak_mean"]:
        label = "helpful"
    elif mean <= -c["strong_mean"]:
        label = "strong_harmful"
    elif mean <= -c["weak_mean"]:
        label = "harmful"
    else:
        label = "neutral"
    return {"n": n, "counts": counts, "cumulative_score": total, "mean": round(mean, 3), "label": label,
            "helpful_share": round(helpful / n, 3) if n else None, "harmful_share": round(harmful / n, 3) if n else None,
            "helpful_ci": wilson(helpful, n) if n else None, "harmful_ci": wilson(harmful, n) if n else None,
            "helpful_n": helpful, "harmful_n": harmful}


def credit_summary(store: CreditStore, memory_id: str, cfg: dict) -> dict:
    events = store.events(memory_id)
    by_family: dict = {}
    for e in events:
        by_family.setdefault(e["family"] or "unknown", []).append(e)
    return {"memory_id": memory_id, "all": summarize_events(events, cfg),
            "by_family": {f: summarize_events(v, cfg) for f, v in sorted(by_family.items())}}


class UtilityLookup:
    """读路径用的只读接口：按记忆 id 查历史效用，给候选加标注（只标注，不过滤、不改顺序）。"""

    def __init__(self, path: Path | str, cfg: dict):
        self.cfg, self.path = cfg, Path(path)
        self.conn = None
        if self.path.exists():
            try:
                # 主动检索按分面开线程，几个线程共用这条只读连接
                self.conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
                self.conn.row_factory = sqlite3.Row
            except sqlite3.Error:
                self.conn = None

    def _events(self, memory_id: str, family: str | None) -> list[dict]:
        if self.conn is None:
            return []
        sql = "SELECT score, tier, family FROM memory_events WHERE revoked_at IS NULL AND memory_id=?"
        args = [memory_id]
        if family:
            sql += " AND family=?"
            args.append(family)
        try:
            return [dict(r) for r in self.conn.execute(sql, args)]
        except sqlite3.Error:
            return []

    def annotation(self, memory_id: str, family: str | None = None) -> dict | None:
        events = self._events(memory_id, family)
        if not events:
            return None
        s = summarize_events(events, self.cfg)
        return {"label": s["label"], "label_zh": TIER_LABELS_ZH.get(s["label"], "样本不足"), "n": s["n"], "mean": s["mean"],
                "family": family or "all", "helpful_n": s["helpful_n"], "harmful_n": s["harmful_n"],
                "note": "历史效用标注：仅供参考，不是过滤依据"}

    def correction_multiplier(self, memory_id: str, at: _dt.datetime | None = None) -> float:
        """被用户点名纠正过的记忆的排序乘数，1.0 = 不动。每条纠正按半衰期衰减，合计有上限，撤回的不算。

        只认 scope=correction：夜间单删对照的负分多半是"和那一次提问无关"，不是记忆本身有错，不能全局降权。"""
        c = self.cfg.get("correction_ranking") or {}
        if self.conn is None or not c.get("enabled"):
            return 1.0
        at = at or _dt.datetime.now(_dt.timezone.utc)
        try:
            rows = self.conn.execute("SELECT at FROM memory_events WHERE revoked_at IS NULL AND scope=? AND score<0 AND memory_id=?",
                                     (SCOPE_CORRECTION, memory_id)).fetchall()
        except sqlite3.Error:
            return 1.0
        penalty = 0.0
        for row in rows:
            age = max(0.0, (at - _dt.datetime.fromisoformat(row["at"])).total_seconds() / 86400)
            penalty += float(c["penalty"]) * 0.5 ** (age / float(c["half_life_days"]))
        return 1.0 - min(float(c["max_penalty"]), penalty)

    def annotate(self, candidates: list[dict], family: str | None = None, *, id_key: str = "id") -> list[dict]:
        """给每个候选加 utility_hint（有数据才加）；返回同一个列表，条数与顺序不变。"""
        for item in candidates:
            if isinstance(item, dict) and item.get(id_key):
                hint = self.annotation(str(item[id_key]), family)
                if hint:
                    item["utility_hint"] = hint
        return candidates


# ---------------------------------------------------------------- K6 降级

def demotion_candidates(store: CreditStore, cfg: dict) -> list[dict]:
    """累计信用触线的记忆 → 建议降级到冷归档的清单（只出清单；真正降级由调度者用取代链的可回退标记接线）。

    触线条件（全部满足）：样本 >= demotion.min_samples；累计分 <= 阈值；有害占比的 Wilson 下界 > 有益占比的上界。
    """
    d = cfg["demotion"]
    if not d.get("suggest_enabled", True):  # 关掉就不出清单；默认开，与之前行为一致
        return []
    by_mem: dict = {}
    for e in store.events():
        by_mem.setdefault(e["memory_id"], []).append(e)
    out = []
    for mid, events in by_mem.items():
        s = summarize_events(events, cfg)
        if s["n"] < int(d["min_samples"]) or s["cumulative_score"] > d["cumulative_score_at_or_below"]:
            continue
        if not s["harmful_ci"] or not s["helpful_ci"] or s["harmful_ci"][0] <= s["helpful_ci"][1]:
            continue
        families = sorted({e["family"] for e in events if e["tier"] in ("harmful", "strong_harmful")})
        out.append({"memory_id": mid, "n": s["n"], "cumulative_score": s["cumulative_score"], "harmful_n": s["harmful_n"],
                    "helpful_n": s["helpful_n"], "families": families, "action": "suggest_cold_archive",
                    "one_line": f"{s['n']} 次重放里 {s['harmful_n']} 次有害、{s['helpful_n']} 次有益，累计 {s['cumulative_score']} 分"})
    out.sort(key=lambda r: (r["cumulative_score"], r["memory_id"]))
    return out


def should_fallback(primary_confidence: float | None, cfg: dict) -> bool:
    """主检索置信度极低（或没有）时，允许兜底召回被降级的记忆。"""
    d = cfg["demotion"]
    if not d.get("fallback_enabled", True):
        return False
    return primary_confidence is None or float(primary_confidence) < float(d["fallback_primary_confidence_below"])


def pick_fallback(demoted: list[dict], cfg: dict) -> list[dict]:
    """从被降级候选里按原相关分取前 fallback_limit 条，标注为降级兜底（调用方负责带上标注给模型）。"""
    ranked = sorted(demoted, key=lambda c: -(c.get("score") or 0))[: int(cfg["demotion"]["fallback_limit"])]
    return [{**c, "demoted_fallback": True} for c in ranked]
