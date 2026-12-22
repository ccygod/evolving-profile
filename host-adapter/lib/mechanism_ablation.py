"""关掉某一机制的对照臂：在 K1 夜间配对重放的框架上，逐个机制测“关掉它，回答会不会变差”。

做法：拿已经发生过的真实轮次，用当时的回执（偏好入口结果、任务状态、过了准入的候选编号）加本地 API 按编号
取回的原文，走与钩子相同的渲染函数，渲染两份注入——机制开、机制关。
  两份逐字相同  → 记 identical，不调模型（绝大多数轮次如此）
  不同          → 同一个强档模型各答一次，异家族裁判按量表互换位置各评一次，得差值 delta = 开 − 关（−4..4）
结果写进同一个信用库 credits.sqlite 的 mechanism_pairs 表，不进 pair_results，不影响净胜率与 200 对门槛。

裁决（judge_evidence）：只看“两份注入不同”且执行模型属于 strong 档的配对。
  可退役   delta 均值的单侧置信上界 < margin（0.25，即量表裁判的平局带：裁判本来就分不出的差距）
  有效     单侧置信下界 > 0
  证据不足 其余，继续收集
标准误按会话聚类（同一会话的几轮不独立），会话数 < min_clusters 不下结论。每满 look_every（40）对看一次，
第 k 次看用 α/(m·k(k+1))，m = 参与自动退役的机制数：无论看多少次、测多少个，把有用的机制误退的总概率 ≤ α（0.05）。
按 K1 前 34 对的标准差约 0.93、m=3 估算：40/80/120/160 对时上界比均值高约 0.37/0.30/0.26/0.23，
所以差距真为零时，约 160 对才退得掉；机制越少改变输出，凑够对数越慢。

自动退役一次只退一个，之后 watch_days（14）天内不再退别的，这样线上变差时知道该怪谁。
自动撤回（check_regressions）：退役后新配对显示机制有用，或强档线上被纠正/重问的比例明显升高，就恢复，
并在 cooldown_days（60）天内不再自动退它。

开关：EP_MECHANISM_ABLATION=0 停止夜间测量；EP_MECHANISM_AUTO_RETIRE=0 只给建议。
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import json
import math
import os
import sqlite3
import statistics
import time
from pathlib import Path
from typing import Any, Callable

from . import mechanism_retire as MR
from . import utility_config as C
from . import utility_nightly as N
from . import utility_select as S

SCHEMA = "ep.mechanism_ablation.v1"
ENV_MEASURE = "EP_MECHANISM_ABLATION"
ENV_AUTO = "EP_MECHANISM_AUTO_RETIRE"
HARD_MAX_TOKENS = 150_000
HARD_MAX_PAIRS = 8
DEFAULTS = {
    "nightly_max_tokens": 120_000, "nightly_max_pairs": 6, "nightly_max_scan": 200, "max_runtime_s": 2400,
    "window_days": 30, "evidence_days": 180,
    "alpha": 0.05, "margin": 0.25, "look_every": 40, "min_clusters": 20,
    "watch_days": 14, "cooldown_days": 60, "auto_retire": True,
    "regress_min_pairs": 20, "regress_z": 1.64, "regress_min_turns": 30, "regress_min_diff": 0.05,
}
TABLE = """
CREATE TABLE IF NOT EXISTS mechanism_pairs (
  task_id TEXT PRIMARY KEY, mechanism TEXT, check_id TEXT, session_id TEXT, host TEXT, model TEXT,
  exec_model TEXT, exec_tier TEXT, judge_model TEXT, result TEXT, delta REAL, chars_on INTEGER, chars_off INTEGER,
  batch_id TEXT, at TEXT, revoked_at TEXT);
CREATE INDEX IF NOT EXISTS mp_mechanism ON mechanism_pairs(mechanism);
"""
IDENTICAL, COMPARED, INCONCLUSIVE = "identical", "compared", "inconclusive"


def cfg_of(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("mechanism_ablation") or {})}


def _on(name: str, default: bool, environ=None) -> bool:
    raw = str((os.environ if environ is None else environ).get(name, "")).strip().lower()
    return default if not raw else raw not in ("0", "false", "off", "no")


def registry_index(registry: dict | None = None) -> dict[str, dict]:
    from . import mechanism_registry as reg
    return {m["id"]: m for m in (registry or reg.load_registry())["mechanisms"]}


def measurable(mechs: dict[str, dict]) -> dict[str, dict]:
    """登记表里写了 ablation.on / off 两组环境变量、并且开关确实已经在代码里的机制。"""
    out = {}
    for mid, m in mechs.items():
        ab = m.get("ablation") or {}
        if m.get("class") == "crutch" and ab.get("on") and ab.get("off") and _switch_present(ab):
            out[mid] = m
    return out


def _switch_present(ab: dict) -> bool:
    """开关所在的代码还没部署时，开关两臂会渲染得一样，被误记成“关了没区别”。所以先确认它存在。"""
    need = ab.get("requires")
    if not need:
        return True
    try:
        module = __import__(need["module"], fromlist=[need["attr"]])
        return hasattr(module, need["attr"])
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- 取材（只读）

def _receipt(folder: Path, check_id: str) -> dict:
    import hashlib
    try:
        data = json.loads((folder / (hashlib.sha256(check_id.encode()).hexdigest() + ".json")).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_cases(root: Path, *, since: _dt.datetime, limit: int = 2000) -> list[dict]:
    """真实用户轮（新的在前）：原始提问、宿主、过了准入的候选编号、偏好入口回执。正文此时还没取。"""
    audit = Path(root) / "audit"
    rows: dict[str, dict] = {}
    for path in sorted((audit / "turn-traces").glob("*.jsonl")):
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
                at = _dt.datetime.fromisoformat(str(row.get("at")).replace("Z", "+00:00"))
            except (ValueError, AttributeError):
                continue
            cid = row.get("check_id")
            if row.get("kind") != "injection" or row.get("prompt_origin") != "user_direct" or not cid:
                continue
            if at.tzinfo is None or at < since:
                continue
            state = row.get("retrieval_state") or {}
            items = (state.get("candidates") or {}).get("items") or []
            rows[cid] = {"check_id": cid, "session_id": row.get("session_id"), "at": str(row.get("at")),
                         "host": state.get("host_id"), "model": state.get("model_id"),
                         "memory_ids": [str(i["id"]) for i in items if isinstance(i, dict) and i.get("id")
                                        and i.get("status") in ("injected", "candidate", "deferred")]}
    ordered = sorted(rows.values(), key=lambda r: r["at"], reverse=True)[:limit]
    return ordered


def fill_case(case: dict, root: Path, fetch: Callable[[str], dict | None]) -> dict | None:
    """补上提问原文、入口回执与候选正文；没有提问原文，或既没有候选也没有偏好可渲染时返回 None。"""
    audit = Path(root) / "audit"
    prompt = str(_receipt(audit / "memory-route-receipts", case["check_id"]).get("raw_prompt") or "").strip()
    if not prompt:
        return None
    entry = _receipt(audit / "guidance-entry-receipts", case["check_id"])
    items = []
    for mid in case["memory_ids"]:
        got = fetch(mid)
        if got and got.get("text"):
            items.append(got)
    if not items and not entry.get("result"):
        return None
    return {**case, "prompt": prompt, "entry": entry, "items": items}


def api_fetcher() -> Callable[[str], dict | None]:
    """按编号取记忆正文（本机 API，只读 GET）。同一进程内缓存。"""
    from .bank import derive_bank_id
    from .client import HindsightClient
    from .config import load_config
    from .daemon import get_api_url
    config = load_config()
    url = get_api_url(config, debug_fn=lambda *_a: None, allow_daemon_start=False)
    client = HindsightClient(url, str(config.get("evolvingProfileApiToken") or "") or None)
    prefix = f"/v1/default/banks/{derive_bank_id({}, config)}/memories/"
    cache: dict[str, dict | None] = {}

    def fetch(mid: str) -> dict | None:
        if mid not in cache:
            try:
                cache[mid] = client._request("GET", prefix + mid, timeout=5)
            except Exception:  # noqa: BLE001  单条取不到就少这一条
                cache[mid] = None
        return cache[mid]
    return fetch


# ---------------------------------------------------------------- 渲染两臂

@contextlib.contextmanager
def env_overlay(values: dict):
    """临时改环境变量再还原。本模块只在独立脚本进程里跑，没有别的线程同时读开关。"""
    before = {k: os.environ.get(k) for k in values}
    os.environ.update({k: str(v) for k, v in values.items()})
    try:
        yield
    finally:
        for k, v in before.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def render(case: dict, env: dict) -> str:
    """在给定开关下渲染这一轮的注入：偏好入口 + 任务状态 + 记忆包，函数与 recall.py 主流程相同。

    不含说明书、导航地图和工具路由块：一次性重放没有工具可调，这些块只会让两臂都去谈论工具。"""
    import guidance_entry as G
    import recall as R
    from .config import load_config
    with env_overlay(env):
        parts = []
        entry, prompt = case.get("entry") or {}, case["prompt"]
        if entry.get("result"):
            relevance = G._injection_annotate() and getattr(G, "entry_relevance_enabled", lambda: True)()
            goal = str((entry.get("task_state") or {}).get("current_objective") or "")
            text, _ = G.render_entry(entry["result"], prompt, max_chars=G.AGENT_ENTRY_MAX_CONTEXT_CHARS, include_instruction=False,
                                     relevance=relevance, context=goal if goal != prompt else "",
                                     task=(entry.get("request") or {}).get("task") or {}, host=case.get("host"))
            parts.append(text)
        if entry.get("task_state"):
            parts.append(G._task_state_context(entry["task_state"], str(case.get("session_id") or ""), 4000).strip())
        if case.get("items"):
            config = load_config()
            results, evidence, _ = R.annotate_hook_relevance(prompt, [dict(i) for i in case["items"]], [])
            from .recall_delivery import fold_same_text_enabled, fold_same_text_for_hook
            if fold_same_text_enabled():
                results, _ = fold_same_text_for_hook(results)
            args = {"full_prompt": R.bounded_packet_full_prompt(prompt), "items": [R.canonical_pipeline_item(i) for i in results + evidence],
                    "required_slots": [], "full_prompt_source": "replay", **R.pack_switch_kwargs(config)}
            packet = R.build_memory_packet(max_rendered_chars=int(config.get("memoryPacketMaxChars", 24000)), **args)
            body, _ = R.fit_hook_context(packet["rendered_context"], packet, args, config)
            parts.append(body)
        # 路径写着本机用户名，任务状态过长时才会出现；对回答没有用，不发给外部模型
        return "\n".join(p for p in parts if p).replace(str(Path.home()), "~")


def build_task(mech: dict, case: dict) -> dict:
    ab = mech["ablation"]
    on, off = render(case, ab["on"]), render(case, ab["off"])
    return {
        "schema": "ep.utility.task.v1", "task_id": "ma-" + S._h(mech["id"], case["check_id"])[:16], "mechanism": mech["id"],
        "check_id": case["check_id"], "session_id": case.get("session_id"), "host": case.get("host"), "model": case.get("model"),
        "kind": S.DIALOG, "stratum": "ablation", "prompt": case["prompt"], "identical": on == off,
        "memories": [{"id": i.get("id"), "text": i.get("text")} for i in case["items"]],
        "arms": [{"arm": S.ARM_WITH, "context": on}, {"arm": S.ARM_WITHOUT, "context": off}],
        "needs_sandbox": False, "runs_initial": 1, "runs_max": 1,
    }


def background_of(task: dict) -> str:
    """裁判看的背景：两臂共有的原始材料（未降级的记忆正文 + 展开最多的那份偏好），免得裁判只见过其中一臂。"""
    from .utility_judge import render_background
    longest = max((a["context"] for a in task["arms"]), key=len).split("</evolving_profile_guidance_entry>", 1)
    prefs = [line[2:] for line in longest[0].split("\n") if line.startswith("- ")][:8] if len(longest) == 2 else []
    return render_background(prefs + [m["text"] for m in task["memories"] if m.get("text")][:8], limit=16, chars=400)


# ---------------------------------------------------------------- 账本

class PairStore:
    def __init__(self, path: Path, *, readonly: bool = False):
        path = Path(path)
        self.conn = None
        if readonly:
            if path.exists():
                self.conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(path, timeout=30)
            self.conn.executescript(TABLE)
        if self.conn:
            self.conn.row_factory = sqlite3.Row

    def close(self):
        if self.conn:
            self.conn.close()

    def rows(self, mechanism: str | None = None) -> list[dict]:
        if not self.conn:
            return []
        sql = "SELECT * FROM mechanism_pairs WHERE revoked_at IS NULL" + (" AND mechanism=?" if mechanism else "")
        try:
            return [dict(r) for r in self.conn.execute(sql, [mechanism] if mechanism else [])]
        except sqlite3.Error:  # 表还没建
            return []

    def record(self, task: dict, result: str, *, delta=None, exec_model=None, exec_tier=None, judge_model=None, batch_id="") -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO mechanism_pairs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
            (task["task_id"], task["mechanism"], task["check_id"], task.get("session_id"), task.get("host"), task.get("model"),
             exec_model, exec_tier, judge_model, result, delta, len(task["arms"][0]["context"]), len(task["arms"][1]["context"]),
             batch_id, _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")))
        self.conn.commit()
        return cur.rowcount == 1


# ---------------------------------------------------------------- 裁决

def clustered(rows: list[dict]) -> dict:
    """均值与按会话聚类的标准误。"""
    deltas = [float(r["delta"]) for r in rows]
    n = len(deltas)
    if not n:
        return {"n": 0, "clusters": 0, "mean": None, "se": None}
    mean = sum(deltas) / n
    groups: dict[str, float] = {}
    for r in rows:
        key = str(r.get("session_id") or r["check_id"])
        groups[key] = groups.get(key, 0.0) + float(r["delta"]) - mean
    g = len(groups)
    se = math.sqrt(sum(v * v for v in groups.values()) * g / (g - 1)) / n if g > 1 else None
    return {"n": n, "clusters": g, "mean": mean, "se": se}


def t_quantile(p: float, df: int) -> float:
    """t 分位数的 Cornish–Fisher 近似（df ≥ 19 时误差 < 0.02）。"""
    z = statistics.NormalDist().inv_cdf(p)
    return z + (z ** 3 + z) / (4 * df) + (5 * z ** 5 + 16 * z ** 3 + 3 * z) / (96 * df * df)


def judge_evidence(rows: list[dict], acfg: dict, *, family: int = 1) -> dict:
    """一个机制的裁决：retire / effective / insufficient。只在满 look_every 的整数倍时看，且只用那之前的配对，
    所以每晚跑多少次都不会多看一次。"""
    strong = sorted((r for r in rows if r["result"] == COMPARED and r.get("delta") is not None and r.get("exec_tier") == "strong"),
                    key=lambda r: (str(r["at"]), r["task_id"]))
    every = int(acfg["look_every"])
    out = {"verdict": "insufficient", "pairs": len(strong), "identical": sum(1 for r in rows if r["result"] == IDENTICAL),
           "look": 0, "next_look_at": (len(strong) // every + 1) * every, "margin": acfg["margin"]}
    now = clustered(strong)
    out["mean_delta"] = round(now["mean"], 4) if now["mean"] is not None else None
    for k in range(1, len(strong) // every + 1):
        s = clustered(strong[:k * every])
        if s["clusters"] < int(acfg["min_clusters"]) or s["se"] is None:
            continue
        alpha_k = float(acfg["alpha"]) / (max(1, family) * k * (k + 1))
        half = t_quantile(1 - alpha_k, s["clusters"] - 1) * s["se"]
        out.update(look=k, at_pairs=s["n"], clusters=s["clusters"], alpha_at_look=round(alpha_k, 6),
                   mean_at_look=round(s["mean"], 4), upper=round(s["mean"] + half, 4), lower=round(s["mean"] - half, 4))
        if s["mean"] - half > 0:
            out["verdict"] = "effective"
        elif s["mean"] + half < float(acfg["margin"]):
            out["verdict"] = "retire"
        else:
            out["verdict"] = "insufficient"
        if out["verdict"] != "insufficient":
            break
    return out


def evidence(store: PairStore, mechs: dict[str, dict], acfg: dict, *, now: _dt.datetime | None = None, root=None) -> dict[str, dict]:
    now = now or _dt.datetime.now(_dt.timezone.utc)
    family = max(1, sum(1 for m in mechs.values() if (m.get("ablation") or {}).get("auto_retire")))
    out = {}
    for mid, m in mechs.items():
        if not (m.get("ablation") or {}).get("off"):
            continue
        # 被恶化撤回过的，只认撤回之后的新证据；否则冷却一过，旧配对会让它立刻再退一次
        back = MR.last_change(mid, "restore", root) or {}
        since = max((now - _dt.timedelta(days=int(acfg["evidence_days"]))).isoformat(), str(back.get("at") or ""))
        out[mid] = judge_evidence([r for r in store.rows(mid) if str(r["at"]) >= since], acfg, family=family)
    return out


def decide(mechs: dict[str, dict], verdicts: dict[str, dict], acfg: dict, *, auto: bool, root=None,
           today: _dt.date | None = None) -> dict:
    """到门槛的：能自动退的退一个，其余列为建议。"""
    today = today or _dt.date.today()
    retired = MR.load(root)
    ready = [mid for mid, v in verdicts.items() if v["verdict"] == "retire" and mid not in retired]
    out: dict[str, Any] = {"auto": auto, "suggested": [], "retired": [], "held": {}}
    recent = [r for r in retired.values() if r.get("by") == "auto"
              and (today - _dt.date.fromisoformat(r["since"])).days < int(acfg["watch_days"])]
    for mid in sorted(ready, key=lambda i: verdicts[i]["upper"]):
        why = MR.refusal(mechs.get(mid), auto=True)
        back = MR.last_change(mid, "restore", root)
        if not why and back and (today - _dt.date.fromisoformat(back["at"][:10])).days < int(acfg["cooldown_days"]):
            why = "刚恢复过，冷却期内不自动退"
        if not why and not auto:
            why = "自动退役已关闭"
        if not why and recent:
            why = "上一个退役还在观察期"
        if why:
            out["suggested"].append(mid)
            out["held"][mid] = why
            continue
        v = verdicts[mid]
        row = MR.retire(mechs[mid], auto=True, evidence=v, root=root, today=today,
                        reason=f"强档 {v['at_pairs']} 对有差异的配对，开−关均值 {v['mean_at_look']}，上界 {v['upper']} < {v['margin']}")
        recent.append(row)
        out["retired"].append(mid)
    return out


def online_rates(root: Path, since_day: str, days: int = 30, *, turns: dict | None = None, signals: list | None = None) -> dict:
    """强档真实轮次在退役前后各自被纠正/重问的比例。同一轮多个信号只算一次。"""
    from . import model_tiers as mt
    bad_types = set((mt.load_config().get("calibration") or {}).get("bad_signal_types") or ["correction", "reask"])
    turns = mt.load_turns(root) if turns is None else turns
    bad = {cid for cid, typ in (mt.load_signals(root) if signals is None else signals) if typ in bad_types}
    first = (_dt.date.fromisoformat(since_day) - _dt.timedelta(days=days)).isoformat()
    cells = {"before": [0, 0], "after": [0, 0]}
    for cid, t in turns.items():
        day = str(t.get("at") or "")[:10]
        if day < first or mt.is_unidentified(t["model"]) or mt.tier_for(t["model"], root=root)["tier"] != "strong":
            continue
        cell = cells["after" if day > since_day else "before"]  # 当天两种状态都有，算在前面
        cell[0] += 1
        cell[1] += cid in bad
    return {k: {"turns": v[0], "bad": v[1]} for k, v in cells.items()}


def check_regressions(store: PairStore, acfg: dict, *, root: Path, rates: Callable[[str], dict] | None = None) -> list[dict]:
    """已退役的逐个复查；变差就自动恢复。宁可错恢复：恢复只是回到原来的行为。"""
    from .model_tiers import _z
    restored = []
    for mid, row in MR.load(root).items():
        after = [r for r in store.rows(mid) if r["result"] == COMPARED and r.get("delta") is not None
                 and r.get("exec_tier") == "strong" and str(r["at"]) > str(row.get("at"))]
        s = clustered(after)
        reason, proof = None, {}
        if s["n"] >= int(acfg["regress_min_pairs"]) and s["se"] is not None and s["mean"] - float(acfg["regress_z"]) * s["se"] > 0:
            reason, proof = "退役后的新配对显示这个机制有用", {"n": s["n"], "mean": round(s["mean"], 4), "se": round(s["se"], 4)}
        else:
            cells = (rates or (lambda day: online_rates(root, day)))(str(row["since"]))
            b, a = cells["before"], cells["after"]
            if min(a["turns"], b["turns"]) >= int(acfg["regress_min_turns"]):
                pa, pb = a["bad"] / a["turns"], b["bad"] / b["turns"]
                if pa - pb >= float(acfg["regress_min_diff"]) and _z(pa, a["turns"], pb, b["turns"]) >= float(acfg["regress_z"]):
                    reason, proof = "强档线上被纠正/重问的比例升高", cells
        if reason and MR.restore(mid, reason=reason, by="auto_regression", evidence=proof, root=root):
            restored.append({"id": mid, "reason": reason, "evidence": proof})
    return restored


# ---------------------------------------------------------------- 一晚

def state_dir(root=None) -> Path:
    return Path(root or C.state_root()) / "eval" / "utility" / "mechanisms"


def load_state(root=None) -> dict:
    try:
        data = json.loads((state_dir(root) / "state.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def collect(mechs: dict[str, dict], cases: list[dict], store: PairStore, *, root: Path, fetch, max_pairs: int, max_scan: int,
            batch_id: str = "", deadline: Callable[[], bool] = lambda: False, dry_run: bool = False) -> dict:
    """逐轮渲染：相同的直接入账，不同的攒成任务。各机制轮流拿名额，手上对数最少的先拿。"""
    done = {(r["mechanism"], r["check_id"]) for r in store.rows()}
    have = {mid: sum(1 for r in store.rows(mid) if r["result"] == COMPARED) for mid in mechs}
    wanted: dict[str, list[dict]] = {mid: [] for mid in mechs}
    seen = {mid: 0 for mid in mechs}
    failed: dict[str, int] = {}
    scanned = 0
    for case in cases:
        todo = [mid for mid in mechs if (mid, case["check_id"]) not in done and len(wanted[mid]) < max_pairs]
        if not todo:
            continue
        if scanned >= max_scan or deadline():
            break
        scanned += 1
        full = fill_case(case, root, fetch)
        if full is None:
            continue
        for mid in todo:
            try:
                task = build_task(mechs[mid], full)
            except Exception as error:  # noqa: BLE001  单轮渲染失败不影响其余；次数进报告，不悄悄吞掉
                failed[type(error).__name__] = failed.get(type(error).__name__, 0) + 1
                continue
            seen[mid] += 1
            if not task["identical"]:
                wanted[mid].append(task)
            elif not dry_run:
                store.record(task, IDENTICAL, batch_id=batch_id)
    # 会话数不够不能下结论，所以优先挑还没有配对的会话
    used: dict[tuple, int] = {}
    for r in store.rows():
        if r["result"] == COMPARED:
            used[(r["mechanism"], r["session_id"])] = used.get((r["mechanism"], r["session_id"]), 0) + 1
    tasks: list[dict] = []
    # 名额按 2:1 偏向能自动退役的：它们的结论会直接生效，只给建议的慢慢攒
    share = {mid: 2 if (mechs[mid].get("ablation") or {}).get("auto_retire") else 1 for mid in mechs}
    while len(tasks) < max_pairs and any(wanted.values()):
        mid = min((m for m in mechs if wanted[m]), key=lambda m: (have[m] / share[m], m))
        pick = min(range(len(wanted[mid])), key=lambda i: used.get((mid, wanted[mid][i]["session_id"]), 0))
        task = wanted[mid].pop(pick)
        tasks.append(task)
        have[mid] += 1
        used[(mid, task["session_id"])] = used.get((mid, task["session_id"]), 0) + 1
    return {"tasks": tasks, "scanned": scanned, "render_errors": failed, "rendered": seen,
            "differ": {mid: len(wanted[mid]) + sum(1 for t in tasks if t["mechanism"] == mid) for mid in mechs}}


def tick(*, root: Path | str | None = None, cfg: dict | None = None, registry: dict | None = None, now_utc=None, environ=None,
         clock: Callable[[], float] = time.monotonic, budget_check=None, probe=None, make_executor=None, fetch=None,
         resolve_endpoints=None, rates=None, log: Callable[[str], None] = lambda _m: None) -> dict:
    """守护进程每次轮询调用。不在窗口、今晚已跑过、开关关着时立即返回 idle，不写盘。"""
    environ = os.environ if environ is None else environ
    root = Path(root or C.state_root())
    cfg = cfg or C.load_config()
    acfg, ncfg = cfg_of(cfg), N.nightly_cfg(cfg)
    now_utc = now_utc or _dt.datetime.now(_dt.timezone.utc)
    if not _on(ENV_MEASURE, True, environ):
        return {"status": "idle", "reason": "disabled", "switch": ENV_MEASURE}
    if not N.in_window(now_utc, ncfg):
        return {"status": "idle", "reason": "outside_window"}
    night = N.night_key(now_utc, ncfg)
    if load_state(root).get("last_night") == night:
        return {"status": "idle", "reason": "already_ran_tonight", "night": night}
    record: dict = {"schema": SCHEMA, "night": night, "status": "running", "started_at": now_utc.isoformat(timespec="seconds")}

    def save():
        N._atomic_write(state_dir(root) / "state.json", {"schema": SCHEMA, "last_night": night, "last_run": record})

    save()  # 先占住今晚
    mechs = registry_index(registry)
    active = measurable(mechs)
    db = C.resolve_path(cfg, "credits_db")
    store = PairStore(db)
    batch = f"ablation-{night}"
    try:
        record["measurable"] = sorted(active)
        record["measure"] = _measure(active, store, cfg=cfg, acfg=acfg, ncfg=ncfg, root=root, now_utc=now_utc, environ=environ,
                                     clock=clock, budget_check=budget_check, probe=probe, make_executor=make_executor,
                                     fetch=fetch, resolve_endpoints=resolve_endpoints, batch=batch, log=log)
        # 先撤回再退役：同一晚既有恶化又有新达标时，先回到安全状态
        record["restored"] = check_regressions(store, acfg, root=root, rates=rates)
        verdicts = evidence(store, mechs, acfg, now=now_utc, root=root)
        record["decision"] = decide(mechs, verdicts, acfg, auto=_on(ENV_AUTO, bool(acfg["auto_retire"]), environ), root=root,
                                    today=N.local_now(now_utc, ncfg).date())
        record["status"] = record["measure"].get("status", "ok")
    except Exception as error:  # noqa: BLE001  记下就结束这一晚，不让守护进程退避重试
        record.update(status="failed", error=N._error_label(error), message=N._scrub(str(error))[:160])
    finally:
        store.close()
    record["finished_at"] = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    save()
    with (state_dir(root) / "runs.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def _measure(active, store, *, cfg, acfg, ncfg, root, now_utc, environ, clock, budget_check, probe, make_executor, fetch,
             resolve_endpoints, batch, log) -> dict:
    from . import utility_endpoints as E
    from . import utility_judge as J
    from . import utility_run as R
    from .model_tiers import tier_for
    from .utility_model import BudgetPaused
    if not active:
        return {"status": "skipped", "reason": "nothing_measurable"}
    deadline = clock() + min(float(acfg["max_runtime_s"]), max(0.0, (N.window_end_utc(now_utc, ncfg) - now_utc).total_seconds()))
    cases = load_cases(root, since=now_utc - _dt.timedelta(days=int(acfg["window_days"])))
    got = collect(active, cases, store, root=root, fetch=fetch or api_fetcher(), batch_id=batch,
                  max_pairs=min(HARD_MAX_PAIRS, int(acfg["nightly_max_pairs"])), max_scan=int(acfg["nightly_max_scan"]),
                  deadline=lambda: clock() >= deadline)
    tasks = got.pop("tasks")
    out: dict = {**got, "planned": len(tasks), "compared": 0}
    if not tasks:
        return {"status": "ok", **out}
    ends = (resolve_endpoints or E.resolve)(cfg, root, environ)
    if ends["reason"]:
        return {"status": "skipped", "reason": ends["reason"], **out}
    exec_model, judge_model = ends["executor"]["model"], ends["judge"]["model"]
    exec_tier = tier_for(exec_model, root=root)["tier"]
    out.update(executor=E.public(ends["executor"]), judge=E.public(ends["judge"]), exec_tier=exec_tier)
    meter = N.Meter(min(HARD_MAX_TOKENS, int(acfg["nightly_max_tokens"])), deadline, clock)
    stopped = None
    try:
        (budget_check or N.default_budget_check)()
        for role in ("executor", "judge"):
            res = (probe or (lambda spec, caller: N.default_probe(spec, caller=caller, timeout=30, max_tokens=16)))(
                ends[role], f"mechanism_ablation_probe_{role}") or {}
            meter.tokens["probe"] += int(res.get("tokens") or 0)
    except BudgetPaused:
        return {"status": "skipped", "reason": "budget_paused", **out}
    except Exception as error:  # noqa: BLE001  欠费、401：整晚跳过
        return {"status": "skipped", "reason": "probe_failed", "error": N._error_label(error), **out}
    factory = make_executor or (lambda spec, caller: N.default_executor(spec, caller=caller, timeout=float(cfg["replay"]["request_timeout_s"])))
    ex = N.MeteredExecutor(factory(ends["executor"], "mechanism_ablation"), meter)
    jx = N.MeteredJudge(factory(ends["judge"], "mechanism_ablation_judge"), meter)
    judge = J.ScaleJudge(jx, judge_model=judge_model, exec_model=exec_model, swap_positions=True,
                         require_different_family=cfg["judge"]["require_different_family"], tie_band=float(cfg["judge_scale_v2"]["tie_band"]))
    folder = C.resolve_path(cfg, "replay_dir") / batch
    for index, task in enumerate(tasks):  # 一对一对地跑完再入账：中途到顶，已付过钱的都留得下
        pack = folder / f"{index:02d}"
        S.write_pack([task], pack, {"source": "mechanism_ablation", "at": now_utc.isoformat()})
        res = R.run_pack(pack, ex, cfg, token_cap=meter.cap, log=log)
        result = S.load_result(pack, task["task_id"]) or {}
        runs = {r["arm"]: r["answer"] for r in result.get("runs") or []}
        if res["status"] == "paused":
            stopped = ex.limit_hit or "budget_paused"
            break
        if S.ARM_WITH not in runs or S.ARM_WITHOUT not in runs:
            continue
        try:
            verdict = judge.judge(task["prompt"], runs[S.ARM_WITH], runs[S.ARM_WITHOUT], background_of(task))
        except (N.NightlyLimit, BudgetPaused) as hit:
            stopped = getattr(hit, "kind", None) or "budget_paused"
            break
        delta = verdict.get("delta")
        store.record(task, COMPARED if delta is not None else INCONCLUSIVE, delta=delta, exec_model=exec_model,
                     exec_tier=exec_tier, judge_model=judge_model, batch_id=batch)
        out["compared"] += delta is not None
    out["tokens"] = {**meter.tokens, "total": meter.total}
    if stopped:
        return {"status": "partial", "stopped_by": stopped, **out}
    return {"status": "ok", **out}


# ---------------------------------------------------------------- 汇总：触发 + 对比 → 每个机制的状态

STATUS_TEXT = {"retired": "已退役（强档）", "effective": "有效", "no_effect": "触发但不改变输出", "never_fired": "从未触发",
               "retire_ready": "可退役（已达门槛）", "insufficient": "证据不足", "not_wired": "没有触发记录点", "off": "默认关闭"}
NO_EFFECT_MIN_FIRES = 30
NEVER_MIN_DAYS = 7  # 聚合日志攒满这么多天才敢说“从未触发”，否则刚部署时会把所有机制都说成没用


def report(*, days: int = 30, root=None, registry: dict | None = None, cfg: dict | None = None, fire_root=None,
           today: _dt.date | None = None) -> dict:
    """每个 crutch 一行。状态只由数据得出：
    “触发但不改变输出”要求至少 30 次、全部说得清且一次都没改变；没接记录点的单列，不能当成从未触发。"""
    from . import mechanism_fires as F
    cfg = cfg or C.load_config()
    acfg = cfg_of(cfg)
    mechs = registry_index(registry)
    if fire_root is None and root is not None:
        fire_root = Path(root) / "audit" / "mechanism-fires"
    fires = F.summarize(days, root=fire_root, today=today)["by_id"]
    observed = len({str(r.get("at"))[:10] for r in F.read_rows(days, root=fire_root, today=today, include_synthetic=False) if r.get("n")})
    store = PairStore(C.resolve_path(cfg, "credits_db"), readonly=True)
    try:
        verdicts = evidence(store, mechs, acfg, root=root)
    finally:
        store.close()
    retired = MR.load(root)
    rows = []
    for mid, m in mechs.items():
        if m.get("class") != "crutch":
            continue
        f, v = fires.get(mid), verdicts.get(mid)
        point = m.get("fire_point") or {}
        if mid in retired:
            status = "retired"
        elif v and v["verdict"] == "effective":
            status = "effective"
        elif v and v["verdict"] == "retire":
            status = "retire_ready"
        elif f:
            status = "no_effect" if f["fires"] >= NO_EFFECT_MIN_FIRES and f["unchanged"] == f["fires"] else "insufficient"
        elif point.get("wired"):
            status = "never_fired" if observed >= NEVER_MIN_DAYS else "insufficient"
        else:
            status = "not_wired"
        known = (f["changed"] + f["unchanged"]) if f else 0
        rows.append({"id": mid, "name": m["name"], "kind": m["kind"], "status": status, "status_text": STATUS_TEXT[status],
                     "fires": f["fires"] if f else 0, "changed_rate": round(f["changed"] / known, 4) if known else None,
                     "tiers": {t: c["fires"] for t, c in (f or {}).get("tiers", {}).items()}, "hosts": (f or {}).get("hosts", {}),
                     "last_at": (f or {}).get("last_at"), "ablation": v, "auto_retire": MR.refusal(m, auto=True) is None,
                     "why_not_wired": None if point.get("wired") else point.get("why")})
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"schema": SCHEMA, "days": days, "observed_days": observed, "counts": counts, "rows": rows, "retired": MR.view(root), "changes": MR.changes(root, 20)}
