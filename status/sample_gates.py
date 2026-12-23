# -*- coding: utf-8 -*-
"""样本门槛登记与进度计算（EP 7.0.0：要等样本攒够或等时间才能验收/启用的那批功能）。

每道“门”一个条目：现在攒到多少、门槛是多少、近 7 天的速度、按速度预计哪天到、到线后下一步是什么。
用户不必记着回来问——状态服务 ``/api/ep7/gates`` 读它给控制台，每日检查脚本
``scripts/ep-sample-gates-watch.py`` 用它记历史、在第一次到线或连续 7 天不动时发本机通知。

约定：
- 纯读：不调模型、不连网、不写任何文件；数据库一律只读打开，文件缺了就当“读不到”。
- 读不到数据源时 ``state=unknown`` 并写明原因；门槛在代码与配置里找不到时 ``threshold=None``、
  ``state=unknown``、原因写“门槛未在代码中定义”。绝不估造数字。
- 速度只从历史文件（``<状态根>/state/sample-gates-history.jsonl``，由每日检查脚本追加）算；
  ``eta_date`` 只在近 7 天有增长且门槛明确时给，否则为 None 并在 ``eta_note`` / ``blocked_reason`` 里说清楚。
- ``auto_action`` 只是描述（到线后建议系统做什么），本模块与检查脚本都不执行它，也不打开任何开关。

命令行（只读核对）：``python3 sample_gates.py --print [--root 状态根]``
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import math
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable

SCHEMA = "ep.sample-gates.v1"
HISTORY_REL = "state/sample-gates-history.jsonl"
SNAPSHOT_REL = "state/sample-gates.json"
RATE_WINDOW_DAYS = 7
STATES = ("collecting", "reached", "blocked", "unknown")
NO_THRESHOLD = "门槛未在代码中定义"

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def state_root() -> Path:
    return Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or (Path.home() / ".evolving-profile"))


def _code_root() -> list[Path]:
    """源码/运行副本根：仓库里是 status 的上一级，运行副本里是 <状态根>/runtime。"""
    runtime = Path(os.environ.get("EVOLVING_PROFILE_RUNTIME_ROOT") or (state_root() / "runtime"))
    return [p for p in (ROOT, runtime) if p.is_dir()]


def _first_existing(rel: str) -> Path | None:
    for base in _code_root():
        if (base / rel).exists():
            return base / rel
    return None


# --------------------------------------------------------------------------- 小工具（全部只读）

def _read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _iter_jsonl(path: Path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row
    except OSError:
        return


def _count_lines(path: Path) -> int:
    with open(path, "rb") as handle:
        return sum(1 for line in handle if line.strip())


def _ro(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True)


def _merge(base: dict, extra: dict) -> dict:
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value
    return base


def load_utility_config() -> dict:
    """效用闭环配置：优先用 host-adapter 的 utility_config（含内置默认），退回直接读 config/utility.json。"""
    for base in _code_root():
        lib = base / "host-adapter"
        if (lib / "lib" / "utility_config.py").exists():
            if str(lib) not in sys.path:
                sys.path.insert(0, str(lib))
            try:
                from lib import utility_config  # type: ignore
                return utility_config.load_config()
            except Exception:
                break
    path = _first_existing("config/utility.json")
    return _read_json(path, {}) if path else {}


def load_registry() -> dict:
    path = _first_existing("config/mechanism-registry.json")
    return _read_json(path, {}) if path else {}


def _cfg_get(cfg: dict, dotted: str):
    cur: Any = cfg
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _cfg_int(cfg: dict, dotted: str) -> int | None:
    value = _cfg_get(cfg, dotted)
    try:
        return int(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def _utility_path(root: Path, cfg: dict, key: str, fallback: str) -> Path:
    raw = Path(os.path.expanduser(str(_cfg_get(cfg, f"paths.{key}") or fallback)))
    return raw if raw.is_absolute() else root / raw


def k1_threshold(cfg: dict) -> int | None:
    """K1 的 200 对只写在 config/utility.json mechanisms[K1].data_gate 的说明文字里（没有数值键），从文字里取。"""
    for row in cfg.get("mechanisms") or []:
        if isinstance(row, dict) and row.get("id") == "K1":
            match = re.search(r">=\s*(\d+)", str(row.get("data_gate") or ""))
            return int(match.group(1)) if match else None
    return None


def _wiring(registry: dict, mech_id: str) -> dict:
    for mech in registry.get("mechanisms") or []:
        if mech.get("id") == mech_id:
            return mech.get("wiring") or {}
    return {}


# --------------------------------------------------------------------------- 测量：每道门一个函数，返回 dict
# 返回字段：current（int|None）、threshold（int|None）、threshold_source、detail（中文一句）、
#           unknown_reason（读不到时）、hard_block（就算样本在长也到不了时的原因）、stall_hint（不涨时卡在哪）

class Ctx:
    def __init__(self, root: Path, utility_cfg: dict | None = None, registry: dict | None = None, now: dt.datetime | None = None):
        self.root = Path(root)
        self._cfg = utility_cfg
        self._registry = registry
        self.now = now or dt.datetime.now(dt.timezone.utc)
        self._credits: dict | None = None

    @property
    def cfg(self) -> dict:
        if self._cfg is None:
            self._cfg = load_utility_config()
        return self._cfg

    @property
    def registry(self) -> dict:
        if self._registry is None:
            self._registry = load_registry()
        return self._registry

    def credits(self) -> dict:
        """K1 落盘的信用库（只读）：配对数、各宿主家族配对数、逐条记忆的样本数。库不存在 = 还没写过 = 全 0。"""
        if self._credits is not None:
            return self._credits
        db = _utility_path(self.root, self.cfg, "credits_db", "eval/utility/credits.sqlite")
        out = {"present": db.exists(), "pairs": 0, "by_family": {}, "events": 0, "max_per_memory": 0, "error": None}
        if db.exists():
            try:
                with _ro(db) as conn:
                    out["pairs"] = int(conn.execute("SELECT count(*) FROM pair_results WHERE revoked_at IS NULL").fetchone()[0])
                    out["by_family"] = {str(f): int(n) for f, n in conn.execute(
                        "SELECT family, count(*) FROM pair_results WHERE revoked_at IS NULL GROUP BY family")}
                    out["events"] = int(conn.execute("SELECT count(*) FROM memory_events WHERE revoked_at IS NULL").fetchone()[0])
                    row = conn.execute("SELECT max(n) FROM (SELECT count(*) AS n FROM memory_events WHERE revoked_at IS NULL "
                                       "GROUP BY memory_id)").fetchone()
                    out["max_per_memory"] = int(row[0] or 0)
            except sqlite3.Error as error:
                out["error"] = f"信用库读不了：{type(error).__name__}"
        self._credits = out
        return out

    def replay_recent(self) -> bool | None:
        """近 7 天夜间重放有没有产出（重放目录里有新文件）。目录不存在返回 None。"""
        replay = _utility_path(self.root, self.cfg, "replay_dir", "eval/utility/replay")
        if not replay.is_dir():
            return None
        cutoff = self.now.timestamp() - RATE_WINDOW_DAYS * 86400
        try:
            return any(p.is_file() and p.stat().st_mtime >= cutoff for p in replay.rglob("*"))
        except OSError:
            return None


K1_STALL = "夜间配对重放近 7 天没有产出（重放结果目录里没有新文件），重放没在跑"


def _k1_stall_hint(ctx: Ctx) -> str | None:
    recent = ctx.replay_recent()
    if recent:
        return None
    return K1_STALL if recent is False else "夜间配对重放还没有产出过任何结果（重放结果目录不存在），重放没在跑"


def m_k1(ctx: Ctx) -> dict:
    c = ctx.credits()
    if c["error"]:
        return {"current": None, "unknown_reason": c["error"]}
    thr = k1_threshold(ctx.cfg)
    detail = f"已重放 {c['pairs']} 对" + ("" if c["present"] else "（还没有信用库，夜间重放还没写过数据）")
    return {"current": c["pairs"], "threshold": thr, "detail": detail, "stall_hint": _k1_stall_hint(ctx),
            "threshold_source": "config/utility.json mechanisms[K1].data_gate（说明文字里的 >= 200）"}


def m_k9(ctx: Ctx) -> dict:
    c = ctx.credits()
    if c["error"]:
        return {"current": None, "unknown_reason": c["error"]}
    fam = c["by_family"]
    best = max(fam.values()) if fam else 0
    detail = "各宿主配对：" + ("、".join(f"{k} {v} 对" for k, v in sorted(fam.items())) if fam else "还没有")
    return {"current": best, "threshold": _cfg_int(ctx.cfg, "report.min_samples_per_host"), "detail": detail,
            "threshold_source": "config/utility.json report.min_samples_per_host（每个宿主够数才出净胜率，这里取最多的那个宿主）"}


def m_k4(ctx: Ctx) -> dict:
    c = ctx.credits()
    if c["error"]:
        return {"current": None, "unknown_reason": c["error"]}
    return {"current": c["max_per_memory"], "threshold": _cfg_int(ctx.cfg, "credits.min_samples"),
            "detail": f"记忆事件 {c['events']} 条；样本最多的一条记忆有 {c['max_per_memory']} 次",
            "threshold_source": "config/utility.json credits.min_samples（单条记忆的样本数）"}


def m_k6(ctx: Ctx) -> dict:
    c = ctx.credits()
    if c["error"]:
        return {"current": None, "unknown_reason": c["error"]}
    return {"current": c["max_per_memory"], "threshold": _cfg_int(ctx.cfg, "demotion.min_samples"),
            "detail": f"样本最多的一条记忆有 {c['max_per_memory']} 次；降级现在只出建议清单（demotion.apply_enabled 关）",
            "threshold_source": "config/utility.json demotion.min_samples（单条记忆的样本数）"}


def m_k5(ctx: Ctx) -> dict:
    c = ctx.credits()
    if c["error"]:
        return {"current": None, "unknown_reason": c["error"]}
    gate_open = bool(_cfg_get(ctx.cfg, "thompson_ranking.gate_open"))
    return {"current": c["pairs"], "threshold": k1_threshold(ctx.cfg),
            "detail": f"净值门（thompson_ranking.gate_open）现在{'已打开' if gate_open else '未打开'}；它要等 K1 的配对够数并显示净收益",
            "threshold_source": "与 K1 同一门槛（config/utility.json mechanisms[K1].data_gate），另需 credits.min_samples 与 gate_open"}


def m_k7(ctx: Ctx) -> dict:
    path = _utility_path(ctx.root, ctx.cfg, "shadow_log", "eval/utility/router-shadow.jsonl")
    try:
        cur = _count_lines(path) if path.exists() else 0
    except OSError as error:
        return {"current": None, "unknown_reason": f"影子决策日志读不了：{type(error).__name__}"}
    wiring = _wiring(ctx.registry, "utility_k7")
    hard = ("注入路径还没有调用策略路由（登记表 utility_k7 wiring=unwired），影子决策日志不会自己增长"
            if wiring.get("status") == "unwired" else None)
    return {"current": cur, "threshold": _cfg_int(ctx.cfg, "policy_router.min_shadow_decisions_to_enable"),
            "detail": f"影子决策 {cur} 条" + ("" if path.exists() else "（日志文件还没有）"), "hard_block": hard,
            "threshold_source": "config/utility.json policy_router.min_shadow_decisions_to_enable"}


def m_k8(ctx: Ctx) -> dict:
    c = ctx.credits()
    if c["error"]:
        return {"current": None, "unknown_reason": c["error"]}
    path = _utility_path(ctx.root, ctx.cfg, "arbiter_export", "eval/utility/arbiter-labels.jsonl")
    exported = None
    try:
        exported = _count_lines(path) if path.exists() else None
    except OSError:
        pass
    detail = f"可作标签的记忆事件 {c['events']} 条（导出时一条事件一行标签）" + (f"；已导出 {exported} 行" if exported is not None else "；还没导出过")
    return {"current": c["events"], "threshold": _cfg_int(ctx.cfg, "arbiter.min_labels_to_train"), "detail": detail,
            "threshold_source": "config/utility.json arbiter.min_labels_to_train"}


def _preference_min_n() -> int | None:
    path = _first_existing("guidance/preference_effectiveness.py")
    if not path:
        return None
    try:
        match = re.search(r"^DEFAULT_MIN_N\s*=\s*(\d+)", path.read_text(encoding="utf-8"), re.M)
    except OSError:
        return None
    return int(match.group(1)) if match else None


def m_f10(ctx: Ctx) -> dict:
    c = ctx.credits()
    if c["error"]:
        return {"current": None, "unknown_reason": c["error"]}
    return {"current": 0, "threshold": _preference_min_n(),
            "detail": f"单条偏好“有它/没它”的对照轮为 0；K1 的 {c['pairs']} 轮只增删记忆条目，不增删偏好，不能算作偏好样本",
            "hard_block": "配对重放还没有增删偏好的对照臂，这个数不会自己增长",
            "threshold_source": "guidance/preference_effectiveness.py DEFAULT_MIN_N（每条偏好的最少轮数）"}


def m_b7(ctx: Ctx) -> dict:
    db = ctx.root / "eval" / "outcome-signals" / "signals.sqlite"
    if not db.exists():
        return {"current": None, "unknown_reason": "结果信号表还不存在（eval/outcome-signals/signals.sqlite）"}
    try:
        with _ro(db) as conn:
            total, with_check, labeled = conn.execute(
                "SELECT count(*), sum(CASE WHEN check_id IS NOT NULL AND check_id != '' THEN 1 ELSE 0 END), "
                "sum(CASE WHEN root_cause IS NOT NULL AND root_cause NOT IN ('', 'undetermined') THEN 1 ELSE 0 END) FROM signals").fetchone()
    except sqlite3.Error as error:
        return {"current": None, "unknown_reason": f"结果信号表读不了：{type(error).__name__}"}
    total, with_check, labeled = int(total or 0), int(with_check or 0), int(labeled or 0)
    share = f"{with_check / total * 100:.0f}%" if total else "—"
    return {"current": labeled, "threshold": None,
            "detail": f"信号共 {total} 条，绑上回执编号的 {with_check} 条（{share}），已标根因 {labeled} 条",
            "extra": {"total": total, "with_check_id": with_check, "root_cause_labeled": labeled}}


def m_h7(ctx: Ctx) -> dict:
    store = ctx.root / "process-memory" / "records.json"
    if not store.exists():
        return {"current": None, "unknown_reason": "过程记忆库还不存在（process-memory/records.json）"}
    lib = None
    for base in _code_root():
        if (base / "host-adapter" / "lib" / "process_cross_model.py").exists():
            lib = base / "host-adapter"
            break
    if lib is None:
        return {"current": None, "unknown_reason": "找不到跨模型对比模块（host-adapter/lib/process_cross_model.py）"}
    if str(lib) not in sys.path:
        sys.path.insert(0, str(lib))
    try:
        from lib import process_cross_model as cm  # type: ignore
        records = (_read_json(store, {}) or {}).get("records") or []
        table = cm.comparison_table(records)
    except Exception as error:
        return {"current": None, "unknown_reason": f"跨模型对比表算不出：{type(error).__name__}"}
    cur = int(table.get("fingerprints_with_multiple_known_actors") or 0)
    return {"current": cur, "threshold": None,
            "detail": f"任务指纹 {table.get('fingerprints', 0)} 个，其中有两个以上（宿主，模型）组合做过的 {cur} 个"}


def _kp_root(ctx: Ctx) -> Path:
    return ctx.root / "knowledge-plane"


def m_i6(ctx: Ctx) -> dict:
    audit = _kp_root(ctx) / "audit.jsonl"
    if not audit.exists():
        return {"current": None, "unknown_reason": "知识库审计日志还不存在（knowledge-plane/audit.jsonl）"}
    seen: set = set()
    for row in _iter_jsonl(audit):
        if row.get("kind") != "search" or not row.get("query"):
            continue
        if str(row.get("host") or "") in ("console", "test", "schedule", "hook"):
            continue
        if row.get("zero") or row.get("low_conf"):
            seen.add((row.get("host"), row["query"]))
    return {"current": len(seen), "threshold": None, "detail": f"累计零结果或低置信查询 {len(seen)} 个（同一宿主同一问法算一个）"}


def m_i11(ctx: Ctx) -> dict:
    path = _kp_root(ctx) / "replay-results.jsonl"
    if not path.exists():
        return {"current": None, "unknown_reason": "知识库回放结果还不存在（knowledge-plane/replay-results.jsonl）"}
    outcomes = {"both_pass", "both_fail", "kb_helps", "kb_hurts"}
    cases = {row["case"] for row in _iter_jsonl(path) if row.get("kind") == "paired" and row.get("case") and row.get("outcome") in outcomes}
    return {"current": len(cases), "threshold": None, "detail": f"带知识库 / 不带知识库的配对回放（可判定的）{len(cases)} 个案例"}


def m_j13(ctx: Ctx) -> dict:
    lib = None
    for base in _code_root():
        if (base / "host-adapter" / "lib" / "flywheel_card.py").exists():
            lib = base / "host-adapter"
            break
    if lib is None:
        return {"current": None, "unknown_reason": "找不到飞轮模块（host-adapter/lib/flywheel_card.py）"}
    if str(lib) not in sys.path:
        sys.path.insert(0, str(lib))
    try:
        from lib import flywheel_card as fc  # type: ignore
        from lib import flywheel_data as fd  # type: ignore
        from lib.knowledge_plane import note_weight  # type: ignore
        world = fd.load_world(ctx.root)
        report = fc.resident_control_report(fd.ledger_items(world, note_weight), world["ledger"])
    except Exception as error:
        return {"current": None, "unknown_reason": f"常驻规则对照清单算不出：{type(error).__name__}: {str(error)[:80]}"}
    total = int(report.get("resident") or 0)
    have = len(report.get("with_control") or [])
    return {"current": have, "threshold": total or None,
            "detail": f"常驻规则 {total} 条，有“去掉会变差”对照的 {have} 条",
            "threshold_source": "常驻规则总数（host-adapter/lib/flywheel_card.py resident_control_report）",
            **({} if total else {"unknown_reason": "还没有常驻规则（主库没挂载或台账为空）"})}


def m_j14(ctx: Ctx) -> dict:
    mechs = ctx.registry.get("mechanisms") or []
    if not mechs:
        return {"current": None, "unknown_reason": "机制登记表读不到（config/mechanism-registry.json）"}
    ver = _read_json(ctx.root / "mechanisms" / "verification.json", {}) or {}
    ids = {m.get("id") for m in mechs}
    compared = sum(1 for k, v in ver.items() if k in ids and isinstance(v, dict) and v.get("result") in ("gain", "no_gain"))
    return {"current": compared, "threshold": len(mechs),
            "detail": f"登记的机制 {len(mechs)} 个，做过开/关对照（续验结果为有增益或无增益）的 {compared} 个",
            "threshold_source": "机制登记表的机制总数（config/mechanism-registry.json）"}


def _judgments(ctx: Ctx) -> list[dict] | None:
    path = ctx.root / "eval" / "spot-check" / "judgments.jsonl"
    return list(_iter_jsonl(path)) if path.exists() else None


def m_j8(ctx: Ctx) -> dict:
    rows = _judgments(ctx)
    n = len(rows or [])
    return {"current": n, "threshold": None,
            "detail": f"人工抽检判断 {n} 条" + ("" if rows is not None else "（还没有抽检记录文件）")}


def m_b6(ctx: Ctx) -> dict:
    base = ctx.root / "audit" / "turn-traces"
    if not base.is_dir():
        return {"current": None, "unknown_reason": "轮次轨迹目录还不存在（audit/turn-traces）"}
    n = 0
    for path in sorted(base.iterdir()):
        if not (path.name.endswith(".jsonl") or path.name.endswith(".jsonl.gz")):
            continue
        opener = gzip.open if path.name.endswith(".gz") else open
        try:
            with opener(path, "rt", encoding="utf-8", errors="replace") as stream:
                n += sum(1 for line in stream if '"retrieval_state"' in line)
        except OSError:
            continue
    return {"current": n, "threshold": None, "detail": f"带检索状态、可按回执还原的轮次 {n} 轮"}


def m_d11(ctx: Ctx) -> dict:
    queue = ctx.root / "eval" / "spot-check" / "audit-queue.jsonl"
    if not queue.exists():
        return {"current": None, "unknown_reason": "随机抽审清单还不存在（eval/spot-check/audit-queue.jsonl）"}
    rows = list(_iter_jsonl(queue))
    judged = {str(r.get("check_id")) for r in _judgments(ctx) or [] if r.get("check_id")}
    verified = sum(1 for r in rows if str(r.get("check_id")) in judged)
    return {"current": verified, "threshold": None, "detail": f"抽审清单 {len(rows)} 条，已有核对结论的 {verified} 条",
            "extra": {"queued": len(rows), "verified": verified}}


# --------------------------------------------------------------------------- 门的登记（静态说明）

GATES: list[dict] = [
    {"id": "k1_replay_pairs", "prd": "K1", "title": "夜间配对重放", "unit": "对", "measure": m_k1, "depends_on": [],
     "source": "eval/utility/credits.sqlite pair_results（未撤回）",
     "what_it_unlocks": "配对结果可以当“记忆到底有没有用”的净值证据，后面 K4–K9、F10 都靠它",
     "next_step": "到线后效用看板的净胜率、逐条信用与降级建议都有了可信的依据",
     "auto_action": "到线后建议：把净值结论写进效用看板，并评估是否打开 K5 的净值门（gate_open）"},
    {"id": "k4_credits", "prd": "K4", "title": "五档信用写回", "unit": "次（样本最多的一条记忆）", "measure": m_k4, "depends_on": ["k1_replay_pairs"],
     "source": "eval/utility/credits.sqlite memory_events（按记忆计数）",
     "what_it_unlocks": "单条记忆能给出“明显有益 / 有益 / 无效 / 有害 / 明显有害”的信用档",
     "next_step": "到线后这条记忆在效用看板上不再显示“样本不足”",
     "auto_action": "到线后建议：把信用档写回召回排序的参考字段（只标注，不删除）"},
    {"id": "k6_demotion", "prd": "K6", "title": "变质记忆降级", "unit": "次（样本最多的一条记忆）", "measure": m_k6, "depends_on": ["k1_replay_pairs"],
     "source": "eval/utility/credits.sqlite memory_events（按记忆计数）",
     "what_it_unlocks": "累计有害的记忆可以进降级清单，不再一直占用注入位",
     "next_step": "到线后降级建议清单开始有条目；真正降级仍由 demotion.apply_enabled 决定，可随时撤销",
     "auto_action": "到线后建议：评估打开 demotion.apply_enabled（降级可撤销）"},
    {"id": "k5_thompson", "prd": "K5", "title": "逐条效用排序", "unit": "对", "measure": m_k5, "depends_on": ["k1_replay_pairs", "k4_credits"],
     "source": "eval/utility/credits.sqlite pair_results + config/utility.json thompson_ranking",
     "what_it_unlocks": "新记忆也能拿到曝光机会，排序按逐条效用调整",
     "next_step": "到线且净值为正后打开净值门；召回排序还要先接上这个模块（登记表 wiring=unwired）",
     "auto_action": "到线后建议：确认净值为正，再评估打开 thompson_ranking.gate_open 与 enabled"},
    {"id": "k7_router_shadow", "prd": "K7", "title": "注入策略路由", "unit": "条", "measure": m_k7, "depends_on": [],
     "source": "eval/utility/router-shadow.jsonl（影子决策日志）",
     "what_it_unlocks": "按任务状态选注入策略（不注入 / 只给偏好 / 少量 / 标准 / 宽）",
     "next_step": "先把策略路由接进注入路径的影子模式，影子决策攒够且优于固定策略后才考虑启用",
     "auto_action": "到线后建议：比较影子决策与固定策略的结果，优于固定策略再评估打开 policy_router.enabled"},
    {"id": "k8_arbiter_labels", "prd": "K8", "title": "本地仲裁器训练", "unit": "条", "measure": m_k8, "depends_on": ["k1_replay_pairs"],
     "source": "eval/utility/credits.sqlite memory_events（标签来源）+ eval/utility/arbiter-labels.jsonl",
     "what_it_unlocks": "用标签训练一个本地小模型，逐条判断候选值不值得注入",
     "next_step": "到线后还缺训练实现（登记表 wiring=unwired），需要另做",
     "auto_action": "到线后建议：导出标签并安排训练实现；在那之前 arbiter.enabled 保持关"},
    {"id": "k9_utility_board", "prd": "K9", "title": "效用看板出数", "unit": "对（配对最多的宿主）", "measure": m_k9, "depends_on": ["k1_replay_pairs"],
     "source": "eval/utility/credits.sqlite pair_results（按宿主家族）",
     "what_it_unlocks": "效用看板对这个宿主给出净胜率和有益 / 有害占比，不再只写“样本不足”",
     "next_step": "到线后看板自动出数，不需要任何操作",
     "auto_action": "到线后看板自动出数（无需动作）"},
    {"id": "f10_preference_effect", "prd": "F10", "title": "偏好有效性验证", "unit": "轮", "measure": m_f10, "depends_on": ["k1_replay_pairs"],
     "source": "K1 的对照轮（eval/utility/credits.sqlite）",
     "what_it_unlocks": "高频偏好能给出“带它 / 不带它”的对照结论",
     "next_step": "到线后偏好治理页能对每条高频偏好给出有效 / 无效的结论",
     "auto_action": "到线后建议：对无效的偏好出降权建议（只建议，可撤销）"},
    {"id": "b7_root_cause", "prd": "B7", "title": "结果信号根因标注", "unit": "条", "measure": m_b7, "depends_on": [],
     "source": "eval/outcome-signals/signals.sqlite（signals 表）",
     "what_it_unlocks": "出问题的轮次能分清是记忆的错还是推理 / 工具的错，只有记忆的错才扣记忆分",
     "next_step": "根因由 K3 分流自动标注；K1 跑起来后会逐步有标注",
     "auto_action": "无门槛：持续统计"},
    {"id": "h7_cross_model", "prd": "H7", "title": "跨模型对比蒸馏", "unit": "个任务指纹", "measure": m_h7, "depends_on": [],
     "source": "process-memory/records.json（host-adapter/lib/process_cross_model.py）",
     "what_it_unlocks": "同一类任务比较不同宿主 / 模型的做法，提炼共同经验",
     "next_step": "有多组合的任务指纹后，对比蒸馏才有材料",
     "auto_action": "到线后建议：对多组合的任务指纹跑一次对比蒸馏（需要模型，另行排期）"},
    {"id": "i6_zero_triage", "prd": "I6", "title": "知识库零结果分流", "unit": "个查询", "measure": m_i6, "depends_on": [],
     "source": "knowledge-plane/audit.jsonl（kind=search 且零结果或低置信）",
     "what_it_unlocks": "零结果查询分成“缺别名 / 缺内容 / 最相近的也离题”，给出补别名、补内容建议",
     "next_step": "复盘报告里随时可看分流结果",
     "auto_action": "无门槛：持续统计"},
    {"id": "i11_method_quality", "prd": "I11", "title": "方法论质量度量", "unit": "个案例", "measure": m_i11, "depends_on": [],
     "source": "knowledge-plane/replay-results.jsonl（kind=paired）",
     "what_it_unlocks": "“有它没它”的差值与“不误伤邻近题”两项度量能出数",
     "next_step": "配对回放案例多了以后，度量的区间会收窄",
     "auto_action": "无门槛：持续统计"},
    {"id": "j13_resident_control", "prd": "J13", "title": "常驻规则“去掉会变差”对照", "unit": "条规则", "measure": m_j13, "depends_on": [],
     "source": "主库规则台账 + 回放结果（host-adapter/lib/flywheel_card.py）",
     "what_it_unlocks": "每条常驻规则都有证据证明去掉它会变差，没证据的进日落候选",
     "next_step": "到线后所有常驻规则都有对照；缺对照的由飞轮回放逐步补",
     "auto_action": "到线后建议：对仍缺对照的规则出日落建议（只建议）"},
    {"id": "j14_mechanism_control", "prd": "J14", "title": "机制级开 / 关对照", "unit": "个机制", "measure": m_j14, "depends_on": [],
     "source": "mechanisms/verification.json + config/mechanism-registry.json",
     "what_it_unlocks": "每个登记的机制都有开 / 关对照结论，没增益的补偿类机制可以休眠",
     "next_step": "续验靠分档对照的事后信号，随使用自然积累",
     "auto_action": "到线后建议：对无增益的补偿类机制出休眠建议（auto_dormant 默认关，只建议）"},
    {"id": "j8_judge_agreement", "prd": "J8", "title": "裁判一致率", "unit": "条", "measure": m_j8, "depends_on": [],
     "source": "eval/spot-check/judgments.jsonl",
     "what_it_unlocks": "能算模型裁判与人工抽检的一致率，决定裁判结论可信到什么程度",
     "next_step": "抽检记录多了以后一致率的区间会收窄",
     "auto_action": "无门槛：持续统计"},
    {"id": "b6_receipts", "prd": "B6", "title": "可还原的轮次回执", "unit": "轮", "measure": m_b6, "depends_on": [],
     "source": "audit/turn-traces/*.jsonl（含 retrieval_state 的行）",
     "what_it_unlocks": "历史轮次能按回执还原当时的检索状态，供重放与排查",
     "next_step": "随正常使用自然增长",
     "auto_action": "无门槛：持续统计"},
    {"id": "d11_random_audit", "prd": "D11", "title": "5% 随机抽审", "unit": "条", "measure": m_d11, "depends_on": [],
     "source": "eval/spot-check/audit-queue.jsonl + judgments.jsonl",
     "what_it_unlocks": "高置信候选里也抽一部分核对，避免只看被接受的样本",
     "next_step": "清单每天自动追加；核对结论多了以后能估高置信候选的出错率",
     "auto_action": "无门槛：持续统计"},
]
GATE_IDS = [g["id"] for g in GATES]


# --------------------------------------------------------------------------- 历史与速度

def _date(value) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def load_history(path: Path) -> list[dict]:
    rows = [r for r in _iter_jsonl(path) if _date(r.get("day")) and isinstance(r.get("values"), dict)]
    return sorted(rows, key=lambda r: r["day"])


def rate_of(gate_id: str, current, history: list[dict], today: dt.date) -> dict:
    """近 7 天速度。基准点：7 天前或更早的最近一条；没有就用窗口内最早一条（至少隔一天）。"""
    out = {"rate_per_day": None, "window_days": 0, "baseline": None, "stalled_7d": False}
    if not isinstance(current, (int, float)):
        return out
    pts = [(_date(r["day"]), r["values"].get(gate_id)) for r in history]
    pts = [(d, v) for d, v in pts if d and d < today and isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not pts:
        return out
    cutoff = today - dt.timedelta(days=RATE_WINDOW_DAYS)
    older = [p for p in pts if p[0] <= cutoff]
    day0, value0 = max(older) if older else min(p for p in pts if p[0] > cutoff)
    days = (today - day0).days
    if days < 1:
        return out
    out.update(rate_per_day=round((current - value0) / days, 3), window_days=days, baseline=value0,
               stalled_7d=bool(older) and current <= value0)
    return out


# --------------------------------------------------------------------------- 汇总

def _entry(gate: dict, m: dict, history: list[dict], today: dt.date) -> dict:
    cur, thr = m.get("current"), m.get("threshold")
    speed = rate_of(gate["id"], cur, history, today)
    rate = speed["rate_per_day"]
    row = {"id": gate["id"], "prd": gate["prd"], "title": gate["title"], "what_it_unlocks": gate["what_it_unlocks"],
           "current": cur, "threshold": thr, "unit": gate["unit"], "source": gate["source"],
           "threshold_source": m.get("threshold_source") if thr is not None else NO_THRESHOLD,
           "depends_on": list(gate["depends_on"]), "detail": m.get("detail"), "state": "collecting", "blocked_reason": None,
           "rate_per_day": rate, "rate_window_days": speed["window_days"], "stalled_7d": speed["stalled_7d"],
           "eta_date": None, "eta_note": None, "next_step": gate["next_step"], "auto_action": gate["auto_action"],
           "progress": None}
    if m.get("extra"):
        row["extra"] = m["extra"]
    if isinstance(cur, (int, float)) and thr:
        row["progress"] = round(min(1.0, cur / thr), 3)
    if cur is None:
        row.update(state="unknown", blocked_reason=m.get("unknown_reason") or "数据源读不到")
        row["eta_note"] = "读不到数据，算不出预计日期"
        return row
    if thr is None:
        row.update(state="unknown", blocked_reason=m.get("unknown_reason") or NO_THRESHOLD)
        row["eta_note"] = "没有明确门槛，只统计数量"
        return row
    if cur >= thr:
        row.update(state="reached", progress=1.0, eta_note="已到线")
        return row
    row["_hard"] = m.get("hard_block")
    row["_hint"] = m.get("stall_hint")
    return row


def _finish(rows: dict[str, dict], today: dt.date) -> None:
    """未到线的门：判断在涨 / 卡住，算 ETA。依赖的上游先判。"""
    done: set = set()

    def resolve(gid: str, stack=()):
        row = rows[gid]
        if gid in done or row["state"] in ("reached", "unknown"):
            done.add(gid)
            return
        for dep in row["depends_on"]:
            if dep in rows and dep not in stack:
                resolve(dep, stack + (gid,))
        hard, hint = row.pop("_hard", None), row.pop("_hint", None)
        rate, cur, thr = row["rate_per_day"], row["current"], row["threshold"]
        upstream = next((rows[d] for d in row["depends_on"] if d in rows and rows[d]["state"] in ("blocked", "unknown")), None)
        up_reason = f"上游 {upstream['prd']}（{upstream['title']}）卡住：{upstream['blocked_reason']}" if upstream else None
        growing = rate is not None and rate > 0
        if hard:
            row.update(state="blocked", blocked_reason=hard)
        elif growing:
            days = math.ceil((thr - cur) / rate)
            row["eta_date"] = (today + dt.timedelta(days=days)).isoformat()
            row["eta_note"] = f"按近 {min(row['rate_window_days'], RATE_WINDOW_DAYS)} 天每天约 {rate:g} {row['unit']} 的速度"
        elif row["stalled_7d"]:
            row.update(state="blocked", blocked_reason="近 7 天没有新增，按现在的速度到不了" + (f"；{hint or up_reason}" if (hint or up_reason) else ""))
        elif (hint or up_reason) and (rate is not None or cur == 0):
            row.update(state="blocked", blocked_reason=hint or up_reason)
        if not row["eta_date"]:
            if row["state"] == "blocked":
                row["eta_note"] = "近 7 天没有新增，按现在的速度到不了" if rate is not None else "还没有增长记录，按现在的情况到不了"
            elif rate is None:
                row["eta_note"] = "历史记录还不满一天，暂时算不出速度"
            else:
                row["eta_note"] = f"近 {row['rate_window_days']} 天没有新增，暂时算不出预计日期"
        done.add(gid)

    for gid in rows:
        resolve(gid)
    for row in rows.values():
        row.pop("_hard", None)
        row.pop("_hint", None)


def collect(root: Path | str | None = None, *, history: list[dict] | None = None, today: dt.date | None = None,
            utility_cfg: dict | None = None, registry: dict | None = None,
            measures: dict[str, Callable[[Ctx], dict]] | None = None) -> dict:
    """算出全部门的当前进度。只读。``measures`` 可按门覆盖测量函数（测试用）。"""
    root = Path(root) if root else state_root()
    today = today or dt.date.today()
    if history is None:
        history = load_history(root / HISTORY_REL)
    ctx = Ctx(root, utility_cfg, registry)
    rows: dict[str, dict] = {}
    for gate in GATES:
        fn = (measures or {}).get(gate["id"]) or gate["measure"]
        try:
            m = fn(ctx) or {}
        except Exception as error:  # 单道门出错不影响其他门
            m = {"current": None, "unknown_reason": f"取数出错：{type(error).__name__}: {str(error)[:80]}"}
        rows[gate["id"]] = _entry(gate, m, history, today)
    _finish(rows, today)
    gates = [rows[g] for g in GATE_IDS]
    return {"schema": SCHEMA, "day": today.isoformat(), "history_days": len({r["day"] for r in history}),
            "summary": summarize(gates), "gates": gates}


def summarize(gates: list[dict]) -> dict:
    etas = sorted((g for g in gates if g.get("eta_date")), key=lambda g: g["eta_date"])
    nxt = etas[0] if etas else None
    return {"total": len(gates), "reached": sum(1 for g in gates if g["state"] == "reached"),
            "blocked": sum(1 for g in gates if g["state"] == "blocked"),
            "collecting": sum(1 for g in gates if g["state"] == "collecting"),
            "unknown": sum(1 for g in gates if g["state"] == "unknown"),
            "next_eta": {"id": nxt["id"], "prd": nxt["prd"], "title": nxt["title"], "eta_date": nxt["eta_date"]} if nxt else None}


def history_row(result: dict) -> dict:
    return {"day": result["day"], "values": {g["id"]: g["current"] for g in result["gates"]}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="样本门槛进度（只读核对，不写文件、不发通知）")
    ap.add_argument("--root", help="状态根（默认 EVOLVING_PROFILE_STATE_ROOT 或 ~/.evolving-profile）")
    ap.add_argument("--print", action="store_true", help="打印全部门的进度 JSON")
    args = ap.parse_args(argv)
    result = collect(args.root)
    if args.print:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(result["summary"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
