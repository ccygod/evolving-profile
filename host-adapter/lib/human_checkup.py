# -*- coding: utf-8 -*-
"""人工体检待测队列：系统自己判断不好的事，攒成几道大白话的题，等用户有空时亲自判断。

不是闸门：队列只是提醒和记录，不拦任何自动流程；自动生效的修订照常生效。

- 入队由 EP 决定，不由 Agent 决定：``scan()`` 读已接入的事件源（知识库自动复盘、偏好新提炼/升级、
  夜间带/不带记忆对照），按分诊规则表 ``config/human-checkup.json`` 判断每件事要不要请人看，
  再调集中入队函数 ``enqueue_human_check()``。
- 流量控制：滚动 7 天入队上限、按优先级留高弃低、过期由系统自行处理、同一对象合并。
- 领取 / 提交 / 改善 / 结项：``start()`` ``submit()`` ``undo()`` ``complete()``，由 MCP 工具 ``human_checkup``
  与命令行 ``ep checkup`` 调用。盲测题“哪边带记忆”只存在条目的 ``private`` 字段，对外视图一律去掉。
- 存储都在 ``<状态根>/state/human-checkup/``：``queue.json``（待测与进行中）、``history.jsonl``（已完成、
  已过期、系统自行处理）、``events.jsonl``（入队/合并/丢弃流水）、``scan-state.json``（事件源游标）、
  ``frequency.json``（类别频率状态机：各规则当前入队比例档位）。
- 总开关 ``EP_HUMAN_CHECKUP``（默认开；off/0/false 关闭）。关闭时 scan 不入队、MCP 不列出工具。
- 类别频率状态机（WP-815）：某条规则连续 N 次与用户判断一致就降一级入队比例（全部 → 一半 → 四分之一 →
  只走校准抽样），降频后最近 10 次里 2 次不一致、裁判/执行模型换了、或手动复位就恢复。规则表 ``frequency``。
- 控量（WP-815）：每周按条数与题数双封顶；一次领题最多 ``max_questions_per_claim`` 道，多的留到下次。
"""
from __future__ import annotations

import contextlib
import copy
import datetime as dt
import hashlib
import json
import os
import random
import re
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

try:
    from .quiet_failures import note as _note_quiet
except ImportError:  # some command-line tools import this directory's modules without the package
    from quiet_failures import note as _note_quiet  # type: ignore

SCHEMA = "ep.human_check.item.v1"
SWITCH_ENV = "EP_HUMAN_CHECKUP"
_LIB = Path(__file__).resolve().parent
CONFIG_PATH = _LIB.parents[1] / "config" / "human-checkup.json"
OFF_VALUES = {"0", "off", "false", "no", "disabled"}
OPEN_STATES = ("pending", "in_progress", "submitted")
CATEGORIES = ("uncertain", "user_only", "high_impact", "incident", "calibration", "delayed", "consistency")
QUESTION_TYPES = ("judge", "pick2", "pick3", "pick4", "spot")
TYPE_LABELS = {"judge": "判断对错", "pick2": "二选一", "pick3": "三选一", "pick4": "四选一", "spot": "挑问题"}
CATEGORY_LABELS = {"uncertain": "系统拿不准", "user_only": "只有你知道", "high_impact": "影响面大",
                   "incident": "出过事", "calibration": "校准抽样", "delayed": "延迟回看", "consistency": "复核抽样"}

_FALLBACK_CONFIG: dict = {
    "queue": {"weekly_cap": 10, "weekly_question_cap": 15, "max_questions_per_claim": 10, "expire_days": 30,
              "first_scan_lookback_days": 7, "max_questions_per_item": 3,
              "color": {"red_after_wait_days": 14, "red_high_priority_after_days": 3}},
    "prompt": {"live_questions": False, "live_max": 2},
    "frequency": {"enabled": True, "agree_streak_to_step_down": 20, "levels": [1.0, 0.5, 0.25, 0.0],
                  "recover_window": 10, "recover_disagree": 2, "reset_on_model_change": True},
    "rules": [],
}


# --------------------------------------------------------------------------- 开关、配置、路径

def state_root() -> Path:
    return Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or (Path.home() / ".evolving-profile"))


def enabled(environ=None) -> bool:
    """总开关：进程环境优先，其次 EP 自有开关文件（<状态根>/config/switches.env），缺省为开。"""
    env = os.environ if environ is None else environ
    value = env.get(SWITCH_ENV)
    if value is None and environ is None:
        try:
            from . import ep_switch_file  # type: ignore
        except ImportError:  # 作为顶层模块导入时
            try:
                import ep_switch_file  # type: ignore
            except ImportError:
                ep_switch_file = None  # type: ignore
        if ep_switch_file is not None:
            try:
                seed = {k: os.environ[k] for k in ("EVOLVING_PROFILE_STATE_ROOT", ep_switch_file.OVERRIDE_ENV) if k in os.environ}
                value = ep_switch_file.overlay(seed).get(SWITCH_ENV)
            except Exception as quiet_exc:  # noqa: BLE001 — 开关文件坏了按缺省处理
                _note_quiet("human_checkup.enabled", quiet_exc)
                value = None
    return str(value if value is not None else "on").strip().lower() not in OFF_VALUES


def _merge(base: dict, extra: dict) -> dict:
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value
    return base


def load_config(path: str | Path | None = None) -> dict:
    cfg = copy.deepcopy(_FALLBACK_CONFIG)
    for candidate in ([Path(path)] if path else [CONFIG_PATH, state_root() / "runtime" / "config" / "human-checkup.json"]):
        try:
            return _merge(cfg, json.loads(Path(candidate).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return cfg


def rule(cfg: dict, rule_id: str) -> dict | None:
    """分诊规则；不存在或被关掉时返回 None。"""
    for row in cfg.get("rules") or []:
        if row.get("id") == rule_id:
            return row if row.get("enabled", True) else None
    return None


def paths(root: Path | None = None) -> dict[str, Path]:
    root = Path(root or state_root())
    base = root / "state" / "human-checkup"
    return {"dir": base, "queue": base / "queue.json", "history": base / "history.jsonl", "events": base / "events.jsonl",
            "scan": base / "scan-state.json", "lock": base / ".lock", "frequency": base / "frequency.json",
            "pair_labels": root / "eval" / "utility" / "human-labels.jsonl",
            "preference_labels": root / "eval" / "human-checkup" / "preference-labels.jsonl",
            "consistency": root / "eval" / "human-checkup" / "self-consistency.jsonl",
            "memory_judgments": root / "eval" / "spot-check" / "judgments.jsonl"}


def _now(now: dt.datetime | None = None) -> dt.datetime:
    return (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)


def _iso(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def _parse(text) -> dt.datetime | None:
    if isinstance(text, (int, float)):
        return dt.datetime.fromtimestamp(float(text), dt.timezone.utc)
    try:
        value = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def _atomic_json(path: Path, value) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            json.dump(value, handle, ensure_ascii=False, indent=1)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


def _append(path: Path, row: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def _read_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _read_jsonl(path: Path, limit: int | None = None) -> list[dict]:
    rows: list[dict] = []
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
                    rows.append(row)
    except OSError:
        return []
    return rows[-limit:] if limit else rows


@contextlib.contextmanager
def _locked(root: Path | None):
    """队列文件的进程间锁：每日检查、MCP、命令行可能同时写。"""
    lock = paths(root)["lock"]
    lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        except ImportError:  # 非 POSIX：单用户本机，退化为不加锁
            pass
        yield
    finally:
        os.close(fd)


def _load_queue(root: Path | None) -> dict:
    data = _read_json(paths(root)["queue"], None)
    if not isinstance(data, dict):
        data = {}
    data.setdefault("schema", "ep.human_check.queue.v1")
    data.setdefault("items", [])
    data.setdefault("meta", {})
    return data


def _save_queue(root: Path | None, data: dict) -> None:
    _atomic_json(paths(root)["queue"], data)


def _log(root: Path | None, kind: str, now: dt.datetime, **fields) -> None:
    _append(paths(root)["events"], {"at": _iso(now), "kind": kind, **fields})


# --------------------------------------------------------------------------- 类别频率状态机（WP-815）
#
# 每条规则一个状态：level（档位下标，0 = 全部入队）、streak（当前档位下连续一致次数）、recent（降频后最近的
# 一致/不一致记录）。连续 agree_streak_to_step_down 次一致 → 降一级；降频后 recent_window 次里出现 recover_disagree 次
# 不一致 → 回到 0 档；裁判/执行模型换了、或手动复位 → 回到 0 档。只影响“要不要入队”，不影响任何自动流程。

FREQ_SCHEMA = "ep.human_check.frequency.v1"


def freq_cfg(cfg: dict) -> dict:
    base = copy.deepcopy(_FALLBACK_CONFIG["frequency"])
    return _merge(base, cfg.get("frequency") or {})


def freq_levels(cfg: dict, rule_id: str) -> list[float]:
    spec = rule_any(cfg, rule_id) or {}
    levels = ((spec.get("frequency") or {}).get("levels")) or freq_cfg(cfg).get("levels") or [1.0]
    return [max(0.0, min(1.0, float(x))) for x in levels] or [1.0]


def _load_freq(root: Path | None) -> dict:
    data = _read_json(paths(root)["frequency"], None)
    if not isinstance(data, dict):
        data = {}
    data.setdefault("schema", FREQ_SCHEMA)
    data.setdefault("rules", {})
    data.setdefault("models", None)
    return data


def _freq_row(data: dict, rule_id: str) -> dict:
    row = data["rules"].setdefault(rule_id, {})
    row.setdefault("level", 0)
    row.setdefault("streak", 0)
    row.setdefault("recent", [])
    row.setdefault("agree", 0)
    row.setdefault("disagree", 0)
    row.setdefault("changes", [])
    return row


def _freq_change(root, row: dict, rule_id: str, level: int, why: str, now: dt.datetime) -> None:
    before = int(row.get("level", 0))
    row["level"], row["streak"], row["recent"] = level, 0, []
    row["changes"] = (row.get("changes") or [])[-19:] + [{"at": _iso(now), "from": before, "to": level, "why": why}]
    _log(root, "freq_change", now, rule=rule_id, frm=before, to=level, why=why)


def freq_ratio(cfg: dict, data: dict | None, rule_id: str) -> float:
    """这条规则当前的入队比例（1 = 全部入队，0 = 只走校准抽样）。频率状态机关着时恒为 1。"""
    if not freq_cfg(cfg).get("enabled", True) or data is None:
        return 1.0
    levels = freq_levels(cfg, rule_id)
    level = int(((data.get("rules") or {}).get(rule_id) or {}).get("level", 0))
    return levels[max(0, min(level, len(levels) - 1))]


def _freq_record_nolock(root: Path | None, cfg: dict, rule_id: str, agree: bool, now: dt.datetime) -> dict:
    fc = freq_cfg(cfg)
    data = _load_freq(root)
    row = _freq_row(data, rule_id)
    levels = freq_levels(cfg, rule_id)
    row["agree" if agree else "disagree"] += 1
    row["streak"] = row["streak"] + 1 if agree else 0
    row["recent"] = (row["recent"] + [bool(agree)])[-int(fc.get("recover_window", 10)):]
    row["last_at"] = _iso(now)
    if int(row["level"]) > 0 and row["recent"].count(False) >= int(fc.get("recover_disagree", 2)):
        _freq_change(root, row, rule_id, 0, f"降频后最近 {len(row['recent'])} 次里有 {row['recent'].count(False)} 次和你不一致，恢复全部入队", now)
    elif row["streak"] >= int(fc.get("agree_streak_to_step_down", 20)) and int(row["level"]) < len(levels) - 1:
        _freq_change(root, row, rule_id, int(row["level"]) + 1, f"连续 {row['streak']} 次和你的判断一致，入队比例降一级", now)
    _atomic_json(paths(root)["frequency"], data)
    return row


def freq_record(rule_id: str, agree: bool, *, root: Path | None = None, config: dict | None = None,
                now: dt.datetime | None = None) -> dict:
    """记一次人机一致/不一致，按需降级或回升。返回该规则的新状态。"""
    with _locked(root):
        return _freq_record_nolock(root, config or load_config(), rule_id, agree, _now(now))


def _freq_reset_nolock(root, cfg: dict, rule_ids, reason: str, now: dt.datetime) -> list[str]:
    data = _load_freq(root)
    targets = [r.get("id") for r in cfg.get("rules") or []] if rule_ids in (None, "all", ["all"]) else list(rule_ids)
    changed = []
    for rid in targets:
        row = _freq_row(data, rid)
        if int(row.get("level", 0)) != 0 or row.get("streak") or row.get("recent"):
            _freq_change(root, row, rid, 0, reason, now)
            changed.append(rid)
    _atomic_json(paths(root)["frequency"], data)
    return changed


def freq_reset(rule_ids="all", *, reason: str = "手动复位（相关提示词有大改）", root: Path | None = None,
               config: dict | None = None, now: dt.datetime | None = None) -> dict:
    """手动复位：把指定规则（或全部）恢复到全部入队，连续一致次数清零。提示词大改后用（ep checkup freq-reset）。"""
    cfg = config or load_config()
    with _locked(root):
        changed = _freq_reset_nolock(root, cfg, rule_ids, str(reason or "手动复位")[:200], _now(now))
    return {"ok": True, "reset": changed}


def freq_check_models(fingerprint: dict | None, *, root: Path | None = None, config: dict | None = None,
                      now: dt.datetime | None = None) -> dict:
    """裁判/执行模型换了 → 全部规则恢复到全部入队。fingerprint 只含模型名（不含地址与密钥）；拿不到时不动。"""
    cfg = config or load_config()
    if not fingerprint or not freq_cfg(cfg).get("reset_on_model_change", True):
        return {"changed": False}
    now = _now(now)
    with _locked(root):
        data = _load_freq(root)
        before = data.get("models")
        if before == fingerprint:
            return {"changed": False}
        data["models"] = fingerprint
        _atomic_json(paths(root)["frequency"], data)
        if not before:  # 第一次记下模型，不算“换了”
            return {"changed": False, "first": True}
        diff = [k for k in sorted(set(before) | set(fingerprint)) if before.get(k) != fingerprint.get(k)]
        why = "换了" + "、".join({"executor": "执行模型", "judge": "裁判模型"}.get(k, k) for k in diff) + "，恢复全部入队"
        changed = _freq_reset_nolock(root, cfg, "all", why, now)
    return {"changed": True, "reset": changed, "why": why}


def current_model_fingerprint(root: Path | None = None) -> dict | None:
    """夜间对照与自动复盘用的执行模型、裁判模型的名字（沿用 utility_endpoints.resolve 的取法）。拿不到返回 None。"""
    try:
        try:
            from . import utility_config as C, utility_endpoints as E  # type: ignore
        except ImportError:
            import utility_config as C  # type: ignore
            import utility_endpoints as E  # type: ignore
        res = E.resolve(C.load_config(), Path(root or state_root()))
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("human_checkup.current_model_fingerprint", quiet_exc)
        return None
    executor, judge = res.get("executor"), res.get("judge")
    if not executor:
        return None
    return {"executor": str(executor.get("model") or ""), "judge": str((judge or {}).get("model") or "")}


def freq_label(ratio: float) -> str:
    if ratio >= 1:
        return "全部入队"
    if ratio <= 0:
        return "只走校准抽样"
    frac = {0.5: "一半", 0.25: "四分之一", 0.125: "八分之一"}.get(round(ratio, 3))
    return f"只问{frac}" if frac else f"只问 {round(ratio * 100)}%"


def frequency_view(root: Path | None = None, config: dict | None = None) -> dict:
    """可查询的频率状态：每条规则当前档位、入队比例、连续一致次数、最近不一致数、最近一次变化。"""
    cfg = config or load_config()
    fc = freq_cfg(cfg)
    data = _load_freq(root)
    rows = {}
    for spec in cfg.get("rules") or []:
        rid = spec.get("id")
        st = (data.get("rules") or {}).get(rid) or {}
        ratio = freq_ratio(cfg, data, rid)
        levels = freq_levels(cfg, rid)
        rows[rid] = {"level": int(st.get("level", 0)), "levels": levels, "ratio": ratio, "label": freq_label(ratio),
                     "streak": int(st.get("streak", 0)), "step": int(fc.get("agree_streak_to_step_down", 20)),
                     "recent_disagree": list(st.get("recent") or []).count(False), "agree": int(st.get("agree", 0)),
                     "disagree": int(st.get("disagree", 0)), "can_step_down": int(st.get("level", 0)) < len(levels) - 1,
                     "last_change": (st.get("changes") or [None])[-1]}
    return {"enabled": bool(fc.get("enabled", True)), "rules": rows, "models": data.get("models")}


def _fmt_param(value) -> str:
    if isinstance(value, (list, tuple)):
        return "、".join(f"“{v}”" for v in value)
    return f"{value:g}" if isinstance(value, float) else str(value)


def render_rule_text(text: str, spec: dict, cfg: dict) -> str:
    """把 when/exit 里的 {参数名} 换成实际数值，给控制台看的大白话里不留配置项英文名。"""
    fc = freq_cfg(cfg)
    params = dict(spec.get("params") or {})
    params.setdefault("step", fc.get("agree_streak_to_step_down", 20))
    params.setdefault("recover_window", fc.get("recover_window", 10))
    params.setdefault("recover_disagree", fc.get("recover_disagree", 2))

    def sub(match):
        key = match.group(1)
        if key not in params:
            return match.group(0)
        if key == "rate":
            return f"{float(params[key]) * 100:g}%"
        return _fmt_param(params[key])
    return re.sub(r"\{([a-z_]+)\}", sub, str(text or ""))


# --------------------------------------------------------------------------- 条目与题目

def make_question(qid: str, qtype: str, text: str, options: list[tuple[str, str]], ref: dict | None = None) -> dict:
    if qtype not in QUESTION_TYPES:
        raise ValueError(f"question type must be one of {QUESTION_TYPES}")
    return {"qid": qid, "type": qtype, "text": text, "options": [{"key": k, "text": t} for k, t in options], "ref": ref or {}}


def public_item(item: dict) -> dict:
    """对外视图：去掉 private（盲测“哪边带记忆”等），只留展示需要的字段。"""
    view = {k: v for k, v in item.items() if k != "private"}
    view["questions"] = [{k: v for k, v in q.items()} for q in item.get("questions") or []]
    view["category_label"] = CATEGORY_LABELS.get(item.get("category"), item.get("category"))
    return view


def _item_id(now: dt.datetime, key: str) -> str:
    return f"hc-{now.strftime('%Y%m%d')}-{hashlib.sha1((key + _iso(now)).encode()).hexdigest()[:6]}"


def _sampled(key: str, rate: float) -> bool:
    """确定性抽样：同一对象抽中与否固定，重跑不会时进时出。"""
    if rate <= 0:
        return False
    return int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF < rate


def enqueue_human_check(*, rule_id: str, object_key: str, questions: list[dict], source: dict, reason: str | None = None,
                        category: str | None = None, priority: int | None = None, private: dict | None = None,
                        root: Path | None = None, config: dict | None = None, now: dt.datetime | None = None,
                        environ=None) -> dict:
    """集中入队函数。返回 {status: queued|merged|dropped|disabled|rule_off, item_id?}。

    - 规则表里没有这条规则或被关掉：rule_off；总开关关：disabled。
    - 同一 object_key 已有未结项：合并（优先级取高，来源事件追加到 merged_events）。
    - 滚动 7 天入队满 weekly_cap：新来的比本周最低优先级的待测项高就替换掉它，否则不入队；两种都记“系统自行处理”。
    """
    if not enabled(environ):
        return {"status": "disabled"}
    cfg = config or load_config()
    spec = rule(cfg, rule_id)
    if spec is None:
        return {"status": "rule_off", "rule": rule_id}
    if not questions:
        raise ValueError("questions is required")
    now = _now(now)
    qcfg = cfg.get("queue") or {}
    prio = int(priority if priority is not None else spec.get("priority", 2))
    cat = category or spec.get("category") or "uncertain"
    max_q = int(qcfg.get("max_questions_per_item", 3))
    with _locked(root):
        data = _load_queue(root)
        for item in data["items"]:
            if item.get("object_key") == object_key and item.get("status") in OPEN_STATES:
                item["priority"] = max(int(item.get("priority", 1)), prio)
                item.setdefault("merged_events", []).append({"at": _iso(now), "rule": rule_id, "source": source})
                if cat != "calibration" and item.get("category") == "calibration":
                    item["category"], item["rule"], item["reason"] = cat, rule_id, reason or spec.get("reason")
                _save_queue(root, data)
                _log(root, "merged", now, item_id=item["id"], rule=rule_id, object_key=object_key)
                return {"status": "merged", "item_id": item["id"]}
        recent = [row for row in _week_rows(root, data, now)]
        questions = questions[:max_q]
        item = {"schema": SCHEMA, "id": _item_id(now, object_key), "created_at": _iso(now), "rule": rule_id, "category": cat,
                "reason": reason or spec.get("reason") or "", "priority": prio, "object_key": object_key, "source": source,
                "expires_at": _iso(now + dt.timedelta(days=expire_days_for(cfg, rule_id, cat))), "status": "pending",
                "calibration": cat == "calibration", "questions": questions, "private": private or {}}
        # 每周双封顶：条数（weekly_cap）与题数（weekly_question_cap）。超了就挤掉本周优先级更低的待测项，挤不下就不入队。
        need_items = len(recent) + 1 - int(qcfg.get("weekly_cap", 10))
        need_q = sum(_qcount(r) for r in recent) + len(questions) - int(qcfg.get("weekly_question_cap", 10 ** 6))
        if need_items > 0 or need_q > 0:
            victims = sorted((row for row in data["items"] if row.get("status") == "pending" and row in recent
                              and int(row.get("priority", 1)) < prio),
                             key=lambda row: (int(row.get("priority", 1)), row.get("created_at", "")))
            chosen = []
            for victim in victims:
                if need_items <= 0 and need_q <= 0:
                    break
                chosen.append(victim)
                need_items -= 1
                need_q -= _qcount(victim)
            if need_items > 0 or need_q > 0:
                _log(root, "dropped_over_cap", now, rule=rule_id, object_key=object_key, priority=prio,
                     note="本周名额（条数或题数）已满，系统自行处理：保留自动结果")
                return {"status": "dropped", "reason": "weekly_cap"}
            for victim in chosen:
                data["items"].remove(victim)
                _finish(root, victim, "dropped", now, system_note="本周名额已满、被更重要的条目替换：系统自行处理，保留自动结果")
        data["items"].append(item)
        _save_queue(root, data)
        _log(root, "queued", now, item_id=item["id"], rule=rule_id, category=cat, priority=prio, object_key=object_key)
        return {"status": "queued", "item_id": item["id"]}


def _qcount(item: dict) -> int:
    return len(item.get("questions") or [])


def expire_days_for(cfg: dict, rule_id: str, category: str | None = None) -> int:
    """按类别的过期天数：校准抽样用 calibration_sample 的天数；其余用规则自己的 expire_days；都没有用队列默认。"""
    qcfg = cfg.get("queue") or {}
    spec = rule_any(cfg, "calibration_sample") if category == "calibration" else rule_any(cfg, rule_id)
    days = (spec or {}).get("expire_days") or (rule_any(cfg, rule_id) or {}).get("expire_days") or qcfg.get("expire_days", 30)
    return int(days)


def _week_rows(root: Path | None, data: dict, now: dt.datetime) -> list[dict]:
    """滚动 7 天内入队、计入名额的条目（未结项 + 已完成/已过期；被替换掉的不算）。"""
    since = now - dt.timedelta(days=7)
    rows = [row for row in data["items"] if (_parse(row.get("created_at")) or now) >= since]
    for row in _read_jsonl(paths(root)["history"]):
        if row.get("status") in ("done", "expired") and (_parse(row.get("created_at")) or since) > since:
            rows.append(row)
    return rows


def _finish(root: Path | None, item: dict, status: str, now: dt.datetime, system_note: str | None = None) -> dict:
    item = dict(item)
    item["status"] = status
    item["finished_at"] = _iso(now)
    if system_note:
        item["system_note"] = system_note
    _append(paths(root)["history"], item)
    _log(root, status, now, item_id=item.get("id"), rule=item.get("rule"))
    return item


def expire_due(root: Path | None = None, now: dt.datetime | None = None) -> list[str]:
    """过期未测（待测或领了没交）的条目：系统保留自动结果，移入历史。"""
    now = _now(now)
    gone = []
    with _locked(root):
        data = _load_queue(root)
        keep = []
        for item in data["items"]:
            expires = _parse(item.get("expires_at"))
            if item.get("status") in ("pending", "in_progress") and expires and expires <= now:
                _finish(root, item, "expired", now, system_note="过期未测：系统自行处理，保留自动结果（未撤销、未改动）")
                gone.append(item["id"])
            else:
                keep.append(item)
        if gone:
            data["items"] = keep
            _save_queue(root, data)
    return gone


# --------------------------------------------------------------------------- 总览与颜色

def color_of(items: list[dict], cfg: dict, now: dt.datetime) -> dict:
    open_items = [i for i in items if i.get("status") in OPEN_STATES]
    if not open_items:
        return {"color": "green", "oldest_wait_days": 0, "max_priority": 0}
    ccfg = (cfg.get("queue") or {}).get("color") or {}
    waits = [(now - (_parse(i.get("created_at")) or now)).days for i in open_items]
    oldest = max(waits)
    high_wait = max([w for w, i in zip(waits, open_items) if int(i.get("priority", 1)) >= 3] or [-1])
    red = oldest >= int(ccfg.get("red_after_wait_days", 14)) or high_wait >= int(ccfg.get("red_high_priority_after_days", 3))
    return {"color": "red" if red else "orange", "oldest_wait_days": oldest,
            "max_priority": max(int(i.get("priority", 1)) for i in open_items)}


def overview(root: Path | None = None, now: dt.datetime | None = None, config: dict | None = None, history_limit: int = 30) -> dict:
    """控制台与 status 动作用的只读总览：条数、颜色、待测列表（对外视图）、近期历史、提示词。"""
    now = _now(now)
    cfg = config or load_config()
    data = _load_queue(root)
    items = sorted(data["items"], key=lambda i: (-int(i.get("priority", 1)), i.get("created_at", "")))
    color = color_of(items, cfg, now)
    open_items = [i for i in items if i.get("status") in OPEN_STATES]
    qcfg = cfg.get("queue") or {}
    views = []
    for item in open_items:
        view = public_item(item)
        view["wait_days"] = (now - (_parse(item.get("created_at")) or now)).days
        view["prompt"] = prompt_for([item], config=cfg)
        views.append(view)
    history = [public_item(row) for row in reversed(_read_jsonl(paths(root)["history"]))][:history_limit]
    week = _week_rows(root, data, now)
    claimable = [i for i in items if i.get("status") in ("pending", "in_progress")]
    chosen, rest = select_for_claim(claimable, int(qcfg.get("max_questions_per_claim", 10)))
    freq = frequency_view(root, cfg)
    rules = []
    for r in cfg.get("rules") or []:
        row = {k: r.get(k) for k in ("id", "category", "enabled", "priority")}
        row.update(when=render_rule_text(r.get("when"), r, cfg), exit=render_rule_text(r.get("exit"), r, cfg),
                   expire_days=expire_days_for(cfg, r.get("id"), r.get("category")), frequency=freq["rules"].get(r.get("id")))
        rules.append(row)
    return {"enabled": enabled(), "count": len(open_items), **color, "weekly_cap": int(qcfg.get("weekly_cap", 10)),
            "week_used": len(week), "week_questions": sum(_qcount(r) for r in week),
            "weekly_question_cap": int(qcfg.get("weekly_question_cap", 15)),
            "max_questions_per_claim": int(qcfg.get("max_questions_per_claim", 10)),
            "claim": {"ids": [i["id"] for i in chosen], "questions": sum(_qcount(i) for i in chosen),
                      "left_items": len(rest), "left_questions": sum(_qcount(i) for i in rest)},
            "items": views, "history": history,
            "prompt_all": prompt_for(chosen, remaining=rest, config=cfg) if chosen else None,
            "rules": rules, "frequency_enabled": freq["enabled"],
            "color_rule": ((qcfg.get("color") or {}).get("rule")), "checked_at": _iso(now)}


def select_for_claim(items: list[dict], max_questions: int) -> tuple[list[dict], list[dict]]:
    """一次领题最多 max_questions 道：按优先级高、等得久的顺序装，装不下的留到下次。单条就超上限时也至少领这一条。"""
    ordered = sorted(items, key=lambda i: (-int(i.get("priority", 1)), i.get("created_at", "")))
    chosen, rest, used = [], [], 0
    for item in ordered:
        n = _qcount(item)
        if used + n <= max_questions or not chosen and n > max_questions:
            chosen.append(item)
            used += n
        else:
            rest.append(item)
    return chosen, rest


# --------------------------------------------------------------------------- 提示词

def _cli() -> str:
    """提示词里的命令行写法：用本机实际的 ep-cli.py 路径，Agent 不必知道 ep 是否在 PATH 上。"""
    cli = _LIB.parent / "ep-cli.py"
    return f'python3 "{cli}" checkup' if cli.exists() else "ep checkup"


def prompt_for(items: list[dict], remaining: list[dict] | None = None, config: dict | None = None) -> str:
    """可复制的提示词（两部分：给 Agent 的操作说明 + 回复格式）。一条或多条都用这个。

    出题助手只能原样转述系统给的题面（WP-815）：不改写、不补看法、作答前不透露系统或裁判的结论、不调选项顺序。
    现场补测（助手自己挑材料出题）默认关，配置 prompt.live_questions 打开。"""
    cfg = config or load_config()
    pcfg = cfg.get("prompt") or {}
    live = bool(pcfg.get("live_questions", False))
    ids = [i["id"] for i in items]
    id_text = "、".join(ids)
    n_q = sum(_qcount(i) for i in items)
    rest = remaining or []
    lines = [
        "【第一部分：给你（Agent）的操作说明】",
        f"我要清掉 EP（我的本机记忆系统）里 {len(ids)} 条待我判断的事项，编号：{id_text}，一共 {n_q} 道题。",
    ]
    if rest:
        lines.append(f"队列里还剩 {len(rest)} 条（{sum(_qcount(i) for i in rest)} 道题）这次不做，留到下次再清；不要去领它们。")
    lines += [
        "这些题是 EP 自己挑出来、它判断不好、需要我本人判断的。请你按下面的步骤带我做完：",
        f"1. 领题：调用 EP 的 MCP 工具 human_checkup，参数 {{\"action\":\"start\",\"ids\":{json.dumps(ids)}}}"
        "（工具列表里看不到时也可以直接按名字调用）。调用不了就在终端运行："
        f"{_cli()} start {' '.join(ids)} --json ，后面的 submit / apply / complete 也用这个命令（见 --help）。",
    ]
    step = 2
    if live:
        lines.append(f"{step}. 现场补测（可选，最多 {int(pcfg.get('live_max', 2))} 道）：如果某条事项和“记忆有没有帮上忙”有关，你可以现场用 EP 的检索工具"
                     "（ep_find 或 user_recall）问一两个相关问题，把 EP 返回的内容原样整理成一道“挑问题”题，编号 L1、L2，放在最后。")
        step += 1
    lines += [
        f"{step}. 按第二部分的格式，把领到的题原样一次发给我，然后停下来等我作答。",
        f"{step + 1}. 我答完后，按每条事项分别提交：human_checkup，{{\"action\":\"submit\",\"item_id\":\"编号\",\"answers\":{{\"q1\":\"A\",…}},"
        "\"comment\":\"我的评语原话\"" + (",\"live\":[现场补测题与我的答案]" if live else "") + "}（命令行：checkup submit 编号 --answers '{\"q1\":\"A\"}' --comment …）。",
        f"{step + 2}. 改善：提交结果里的 followups 是 EP 建议的改善动作。标了 auto 的（撤销修订、记为历史习惯、恢复被换掉的记忆），"
        "用 {\"action\":\"apply\",\"item_id\":…,\"qid\":…} 执行（自动执行，不用再问我）；其余按建议做，做不了的写明原因。",
        f"{step + 3}. 结项：每条事项调用 {{\"action\":\"complete\",\"item_id\":\"编号\",\"summary\":\"你做了哪些改善（一两句话）\"}}。全部结项后告诉我清掉了几条。",
        "不许做的事：",
        "- 不许替我作答或替我猜答案；不许跳题。",
        "- 题面和选项必须原样转述：不许改写、删减或概括题面，不许调整选项顺序，也不许改选项字母。"
        "题面里带【】的小标题、【怎么选】、【举个例子】和选项括号里的“选了之后”都要保留，按原来的换行分段发。",
        "- 我说哪道题看不懂时，你可以用大白话解释题面里的词、指出两段话差在哪，但仍然不许说哪个选项更好。",
        "- 不许补充你自己的看法、分析或推荐，也不许暗示哪个选项更好。",
        "- 在我作答之前，不许透露系统或裁判的结论、倾向或打分。",
        "- 盲测题不许透露、也不许猜测哪个回答用了记忆。",
    ]
    if not live:
        lines.append("- 不许自己去找材料、加题或现场补测；只出 EP 给的题。")
    lines += [
        "- 不要把题目里的内部编号念给我。",
        "",
        "【第二部分：回复格式】",
        "请严格按这个格式发给我（每条事项一节，题号连续编）：",
        "—— 事项 1/N：<入队理由，一句话> ——",
        "第 1 题（判断对错 / 二选一 / 三选一 / 四选一" + (" / 挑问题" if live else "") + "）：<题面原文>",
        "  A. <选项>",
        "  B. <选项>",
        "  C. <选项>（如有）",
        "  D. <选项>（如有）",
        "  我的选择：____   补充（可不填）：____",
        "……",
        "最后一行：“总评（可不填）：____”。",
        "我会按“1A 2C 3B，第 2 题补充：……”这样回复你。",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- 领取、提交、撤销、结项

class CheckupError(ValueError):
    """调用方能改参数重试的错误（缺题、题号不符、重复提交、状态不对）。"""


def _find(data: dict, item_id: str) -> dict:
    for item in data["items"]:
        if item.get("id") == item_id:
            return item
    raise CheckupError(f"unknown item_id: {item_id}（可能已完成或已过期，见历史）")


def start(ids, host: str = "unknown", root: Path | None = None, now: dt.datetime | None = None) -> dict:
    """领题：ids 为编号列表或 "all"。返回题包（对外视图，不含盲测映射）与提示词。

    一次最多 max_questions_per_claim 道题（含 "all"）：装不下的条目不领，留在队列里，返回 deferred 告诉 Agent 下次再清。"""
    now = _now(now)
    cfg = load_config()
    cap = int((cfg.get("queue") or {}).get("max_questions_per_claim", 10))
    with _locked(root):
        data = _load_queue(root)
        if ids in (None, "all", ["all"]):
            asked = [i for i in data["items"] if i.get("status") in ("pending", "in_progress")]
        else:
            asked = [_find(data, str(i)) for i in (ids if isinstance(ids, list) else [ids])]
        chosen, deferred = select_for_claim(asked, cap)
        if ids in (None, "all", ["all"]):  # “复制全部”之外还在排队的，也算进“下次再清”
            deferred = deferred + [i for i in data["items"] if i.get("status") == "pending" and i not in asked]
        for item in chosen:
            if item.get("status") == "submitted":
                continue
            if item.get("status") == "pending":
                item["status"] = "in_progress"
                item["claimed_at"] = _iso(now)
            item["claimed_by"] = host
        _save_queue(root, data)
    for item in chosen:
        _log(root, "started", now, item_id=item["id"], host=host)
    out = {"ok": True, "items": [public_item(i) for i in chosen], "count": len(chosen),
           "questions": sum(_qcount(i) for i in chosen), "max_questions": cap,
           "prompt": prompt_for(chosen, remaining=deferred, config=cfg) if chosen else None,
           "next": "把题按回复格式原样发给用户；用户答完后逐条 submit，再按 followups 改善，最后 complete。"}
    if deferred:
        out["deferred"] = {"ids": [i["id"] for i in deferred], "items": len(deferred), "questions": sum(_qcount(i) for i in deferred),
                           "note": f"这次最多 {cap} 道题；还剩 {len(deferred)} 条留到下次再清，告诉用户一声"}
    return out


def _normalize_answer(question: dict, raw) -> dict:
    note = ""
    if isinstance(raw, dict):
        choice, note = raw.get("choice") or raw.get("key"), str(raw.get("note") or "")
    else:
        choice = raw
    keys = [o["key"] for o in question.get("options") or []]
    choice = str(choice or "").strip().upper()
    if choice not in keys:
        raise CheckupError(f"{question['qid']}: answer must be one of {keys}")
    return {"choice": choice, "note": note[:600]}


def submit(item_id: str, answers: dict, *, comment: str = "", live: list | None = None, host: str = "unknown",
           root: Path | None = None, now: dt.datetime | None = None, sinks: "Sinks | None" = None) -> dict:
    """交用户答案：必须每题都答、题号与选项都对得上、同一条不能重复提交。写标注、给出改善建议。"""
    now = _now(now)
    if not isinstance(answers, dict) or not answers:
        raise CheckupError("answers must be a non-empty object like {\"q1\":\"A\"}")
    sinks = sinks or Sinks(root)
    with _locked(root):
        data = _load_queue(root)
        item = _find(data, item_id)
        if item.get("status") == "submitted":
            raise CheckupError(f"{item_id} already submitted; call complete to finish it")
        questions = {q["qid"]: q for q in item.get("questions") or []}
        unknown = sorted(set(answers) - set(questions))
        missing = sorted(set(questions) - set(answers))
        if unknown:
            raise CheckupError(f"unknown question ids: {unknown}")
        if missing:
            raise CheckupError(f"missing answers: {missing}（不许跳题）")
        normalized = {qid: _normalize_answer(questions[qid], answers[qid]) for qid in questions}
        item.update(status="submitted", submitted_at=_iso(now), submitted_by=host, answers=normalized,
                    comment=str(comment or "")[:2000], live=_clean_live(live))
        followups = []
        writes = []
        agreements = []
        consistency = (item.get("private") or {}).get("consistency")
        cfg = load_config()
        for qid, q in questions.items():
            if consistency:  # 自我一致性抽测：只记“两次答得一样不一样”，不回写、不动频率状态
                first = (consistency.get("answers") or {}).get(qid) or {}
                row = {"schema": "ep.human_check.self_consistency.v1", "item_id": item["id"], "qid": qid,
                       "original_item": consistency.get("original_item"), "original_at": consistency.get("original_at"),
                       "first": first.get("choice"), "second": normalized[qid]["choice"],
                       "same": first.get("choice") == normalized[qid]["choice"], "judged_at": _iso(now), "host": host}
                sinks.consistency(row)
                writes.append({"store": "self_consistency", "same": row["same"]})
                continue
            result = _write_back(item, q, normalized[qid], host, now, sinks)
            if result.get("write"):
                writes.append(result["write"])
            if result.get("followup"):
                followups.append({"qid": qid, **result["followup"]})
            agree = _agreement(item, q, normalized[qid])
            if agree is not None:
                for bucket in _freq_buckets(item):
                    _freq_record_nolock(root, cfg, bucket, agree, now)
                agreements.append({"qid": qid, "agree": agree})
        item["followups"] = followups
        item["writes"] = writes
        item["agreement"] = agreements
        _save_queue(root, data)
    _log(root, "submitted", now, item_id=item_id, host=host)
    return {"ok": True, "item_id": item_id, "followups": followups, "writes": writes,
            "next": "按 followups 改善（标了 auto 的用 action=apply 执行），然后 action=complete 写改善摘要。"}


def _freq_buckets(item: dict) -> list[str]:
    """这次人机一致与否记到哪些规则名下：条目本身的规则；校准抽样里“本该命中某规则、因降频没入队”的，也记到那条规则。"""
    buckets = [str(item.get("rule") or "")]
    would = (item.get("source") or {}).get("would_rule")
    if would and would not in buckets:
        buckets.append(str(would))
    return [b for b in buckets if b]


_JUDGE_PICK = {"mem_helps": "with", "mem_hurts": "without", "tie": "tie"}


def _agreement(item: dict, question: dict, answer: dict) -> bool | None:
    """用户的判断与系统自动结果是否一致（None = 说不清 / 不算数）。"""
    ref = question.get("ref") or {}
    kind, choice = ref.get("kind"), answer["choice"]
    if kind in ("kb_revision", "retired", "delayed"):
        return {"A": True, "B": False}.get(choice)
    if kind == "pair":
        blind = (item.get("private") or {}).get("blind", {}).get(question["qid"]) or {}
        human = {"A": blind.get("A"), "B": blind.get("B"), "C": "tie"}.get(choice)
        judge = _JUDGE_PICK.get(str(ref.get("judge_outcome") or ""))
        return None if not judge or not human else human == judge
    if kind == "preference":
        answer_kind = _preference_answer(question, choice)
        system = ref.get("system_view") or "long_term"
        if answer_kind == "long_term":
            return system == "long_term"
        if answer_kind == "one_off":
            return system != "long_term"
        if answer_kind == "wrong":
            return False
        return None  # 以前常这样、以后想改：系统当时没判错，不算数
    return None


def _preference_answer(question: dict, choice: str) -> str | None:
    """偏好题的答案含义。新题四选一（一直是这样 / 只是那一次 / 以前常这样以后想改 / 不对）；旧题三选一兼容。"""
    if len(question.get("options") or []) >= 4:
        return {"A": "long_term", "B": "one_off", "C": "past_habit", "D": "wrong"}.get(choice)
    return {"A": "long_term", "B": "one_off", "C": "wrong"}.get(choice)


def _clean_live(live) -> list:
    out = []
    for row in (live or [])[:4]:
        if isinstance(row, dict):
            out.append({k: str(row.get(k) or "")[:1200] for k in ("id", "question", "ep_returned", "answer", "note")})
    return out


def _write_back(item: dict, question: dict, answer: dict, host: str, now: dt.datetime, sinks: "Sinks") -> dict:
    ref = question.get("ref") or {}
    kind = ref.get("kind")
    choice = answer["choice"]
    base = {"item_id": item["id"], "qid": question["qid"], "host": host, "judged_at": _iso(now), "note": answer.get("note") or ""}
    if kind == "pair":
        blind = (item.get("private") or {}).get("blind", {}).get(question["qid"]) or {}
        pick = {"A": blind.get("A"), "B": blind.get("B"), "C": "tie"}.get(choice)
        row = {"schema": "ep.utility.human_label.v1", **base, "task_id": ref.get("task_id"), "check_id": ref.get("check_id"),
               "batch_id": ref.get("batch_id"), "human_pick": pick, "tie": pick == "tie",
               "judge_outcome": ref.get("judge_outcome"), "judge_delta": ref.get("judge_delta"),
               "judge_consistent": ref.get("judge_consistent")}
        sinks.pair_label(row)
        return {"write": {"store": "pair_labels", "task_id": ref.get("task_id")}}
    if kind in ("kb_revision", "delayed"):
        verdict = {"A": "right", "B": "wrong", "C": "unsure"}.get(choice)
        if ref.get("incident"):  # 退回类题：A=退回得对 B=原修订其实是对的
            verdict = {"A": "rollback_right", "B": "rollback_wrong", "C": "unsure"}.get(choice)
        out: dict = {"write": {"store": "none", "verdict": verdict}}
        if verdict == "wrong":
            head = "人工体检回看判定一次自动修订用下来在添乱" if kind == "delayed" else "人工体检判定一次自动修订改错了"
            text = f"{head}：{ref.get('doc_title') or ref.get('target') or '知识库文档'}。" + (f"用户补充：{answer['note']}" if answer.get("note") else "")
            res = sinks.kb_signal(text=text[:600], rules=ref.get("rule_ids") or [], evidence=f"commit {ref.get('commit') or '-'}；{item['id']}/{question['qid']}",
                                  host=host, event=f"{item['id']}-{question['qid']}")
            out["write"] = {"store": "kb_meta_note", "kind": "correction", "result": res}
            if ref.get("commit"):
                out["followup"] = {"type": "undo", "auto": True, "commit": ref.get("commit"), "status": "suggested",
                                   "why": "用户判定这次自动修订改错了，建议撤销（自动执行，不等待）"}
        elif verdict == "rollback_wrong":
            out["followup"] = {"type": "advice", "status": "suggested",
                               "why": "用户认为被退回的修订其实是对的：请在知识库里用 kb_propose 重新提出这条修订，并在说明里注明人工体检认为退回有误"}
        return out
    if kind == "retired":
        verdict = {"A": "right", "B": "wrong", "C": "unsure"}.get(choice)
        out = {"write": {"store": "none", "verdict": verdict}}
        if verdict == "wrong":
            if ref.get("store") == "kb" and ref.get("commit"):
                out["followup"] = {"type": "undo", "auto": True, "commit": ref.get("commit"), "status": "suggested",
                                   "why": "用户判定这条记忆换错了：撤销那次“标为已取代”的提交，旧文档恢复为现行（自动执行，不等待）"}
            elif ref.get("store") == "preference" and ref.get("unit_id"):
                out["followup"] = {"type": "restore", "auto": True, "unit_id": ref.get("unit_id"), "revision": ref.get("revision"),
                                   "status": "suggested", "why": "用户判定这条偏好换错了：按去重日志里记下的原审计状态恢复为现行（自动执行，不等待）"}
            else:
                out["followup"] = {"type": "advice", "status": "suggested",
                                   "why": "用户判定这条记忆换错了：请用该记忆所在存储现有的恢复入口把它恢复为现行，并写明原因"}
        return out
    if kind == "preference":
        verdict = _preference_answer(question, choice)
        row = {"schema": "ep.human_check.preference_label.v1", **base, "unit_id": ref.get("unit_id"), "revision": ref.get("revision"),
               "verdict": {"long_term": "good", "one_off": "irrelevant", "past_habit": "irrelevant", "wrong": "harmful"}[verdict],
               "answer": verdict, "question_version": int(ref.get("version") or 1)}
        sinks.preference_label(row)
        out = {"write": {"store": "preference_labels", "unit_id": ref.get("unit_id")}}
        if verdict == "wrong":
            out["followup"] = {"type": "advice", "status": "suggested",
                               "why": "用户说这条偏好不对：请用 EP 现有的偏好纠正入口（ep 偏好纠正 / manual_preference_correction.py）按用户补充的说法纠正"}
        elif verdict == "one_off":
            out["followup"] = {"type": "advice", "status": "suggested",
                               "why": "用户说这只是那一次的要求：请用偏好纠正入口把它限定到当时的情境，不再当长期习惯"}
        elif verdict == "past_habit":
            out["followup"] = {"type": "retire", "auto": True, "unit_id": ref.get("unit_id"), "revision": ref.get("revision"),
                               "status": "suggested",
                               "why": "用户说以前常这样、以后想改：记为历史习惯（标为已取代，保留历史与原话，不删除），不再作为现行偏好推荐（自动执行，不等待）"}
        return out
    if kind == "memory":
        verdict = {"A": "good", "B": "irrelevant", "C": "harmful"}.get(choice)
        row = {"schema": "ep.spot_check.v1", "check_id": ref.get("check_id"), "verdict": verdict, "note": answer.get("note") or "",
               "missed": "", "judged_at": _iso(now), "checkup_item": item["id"], "memory_id": ref.get("memory_id")}
        sinks.memory_judgment(row)
        return {"write": {"store": "memory_judgments", "check_id": ref.get("check_id")}}
    return {}


AUTO_FOLLOWUPS = ("undo", "retire", "restore")


def apply_followup(item_id: str, qid: str, *, host: str = "unknown", root: Path | None = None, now: dt.datetime | None = None,
                   sinks: "Sinks | None" = None) -> dict:
    """执行提交结果里标了 auto 的改善建议，都走现有通道：
    undo = 知识库撤销提交（review_undo）；retire = 偏好记为历史（标为已取代，不删）；restore = 偏好按去重前的审计状态恢复。"""
    now = _now(now)
    sinks = sinks or Sinks(root)
    with _locked(root):
        data = _load_queue(root)
        item = _find(data, item_id)
        follow = next((f for f in item.get("followups") or [] if f.get("qid") == qid and f.get("type") in AUTO_FOLLOWUPS), None)
        if follow is None:
            raise CheckupError(f"{item_id}/{qid} has no auto followup (undo/retire/restore)")
        if follow.get("status") == "done":
            return {"ok": True, "already": True, "result": follow.get("result")}
        try:
            if follow["type"] == "undo":
                result = sinks.kb_undo(str(follow["commit"]))
            elif follow["type"] == "retire":
                result = sinks.preference_retire(str(follow.get("unit_id")), str(follow.get("revision") or ""),
                                                 reason=f"用户在人工体检里说以前常这样、以后想改（{item_id}/{qid}）", tag=f"{item_id}-{qid}")
            else:
                result = sinks.preference_restore(str(follow.get("unit_id")), str(follow.get("revision") or ""), tag=f"{item_id}-{qid}")
            follow.update(status="done" if (result or {}).get("ok", True) else "failed", result=result, done_at=_iso(now), by=host)
        except Exception as exc:  # noqa: BLE001 — 执行失败照实记下，交给 Agent 在摘要里说明
            follow.update(status="failed", result={"ok": False, "error": str(exc)[:300]}, done_at=_iso(now), by=host)
        _save_queue(root, data)
    _log(root, "apply_" + follow["type"], now, item_id=item_id, qid=qid, status=follow["status"])
    return {"ok": follow["status"] == "done", "status": follow["status"], "type": follow["type"], "result": follow.get("result")}


def undo(item_id: str, qid: str, **kw) -> dict:
    """旧名字（已发出的提示词里用的是 action=undo）：与 apply_followup 相同。"""
    return apply_followup(item_id, qid, **kw)


def complete(item_id: str, summary: str, *, host: str = "unknown", root: Path | None = None, now: dt.datetime | None = None) -> dict:
    """结项：必须先提交；写改善摘要后移入历史，队列计数减一。"""
    now = _now(now)
    summary = str(summary or "").strip()
    if len(summary) < 4:
        raise CheckupError("summary is required: 一两句话写明做了哪些改善（没做的写原因）")
    with _locked(root):
        data = _load_queue(root)
        item = _find(data, item_id)
        if item.get("status") != "submitted":
            raise CheckupError(f"{item_id} is {item.get('status')}; submit the user's answers first")
        data["items"].remove(item)
        item.update(summary=summary[:2000], completed_at=_iso(now), completed_by=host)
        done = _finish(root, item, "done", now)
        _save_queue(root, data)
    return {"ok": True, "item_id": item_id, "remaining": sum(1 for i in data["items"] if i.get("status") in OPEN_STATES),
            "record": public_item(done)}


def history_record(item_id: str, root: Path | None = None) -> dict | None:
    for row in reversed(_read_jsonl(paths(root)["history"])):
        if row.get("id") == item_id:
            return public_item(row)
    return None


# --------------------------------------------------------------------------- 答案去向

class Sinks:
    """答案的写入目标。测试替换整个对象；默认实现只追加本地文件或调用知识库现有入口。"""

    def __init__(self, root: Path | None = None):
        self.root = root

    def pair_label(self, row: dict) -> None:
        _append(paths(self.root)["pair_labels"], row)

    def preference_label(self, row: dict) -> None:
        _append(paths(self.root)["preference_labels"], row)

    def memory_judgment(self, row: dict) -> None:
        _append(paths(self.root)["memory_judgments"], row)

    def kb_signal(self, *, text: str, rules: list, evidence: str, host: str, event: str) -> dict:
        """高优先级负面信号：kb_note（correction，source=user_marker 权重最高，diagnosis=rule_wrong）。"""
        from . import knowledge_plane as kp  # type: ignore
        try:
            return kp.meta_note(text, kind="correction", rules=list(rules)[:8], evidence=evidence, host=host,
                                source="user_marker", diagnosis="rule_wrong", event=event[:64])
        except ValueError:
            return kp.meta_note(text, kind="correction", rules=list(rules)[:8], evidence=evidence, host="console",
                                source="user_marker", diagnosis="rule_wrong", event=event[:64])

    def kb_undo(self, commit: str) -> dict:
        from . import knowledge_plane as kp  # type: ignore
        return kp.review_undo(commit, host="console")

    def consistency(self, row: dict) -> None:
        _append(paths(self.root)["consistency"], row)

    def _guidance_repo(self):
        """偏好库（guidance-v1）的现有仓储对象：标取代、改审计状态都走它（不直接拼 SQL）。"""
        root = Path(self.root or state_root())
        cfg = _read_json(root / "guidance-v1" / "guidance-v1.json", {}) or {}
        db = _guidance_db(root)
        if db is None:
            raise RuntimeError("guidance registry not found")
        guidance_dir = _LIB.parents[1] / "guidance"
        if str(guidance_dir) not in sys.path:
            sys.path.append(str(guidance_dir))
        from repository import GuidanceRepository  # type: ignore
        return GuidanceRepository(db, str(cfg.get("bank_id") or "personal-memory"))

    def preference_retire(self, unit_id: str, revision: str, *, reason: str, tag: str) -> dict:
        """记为历史习惯：标为 superseded（不删，历史与原话保留），不再进入现行偏好推荐。"""
        repo = self._guidance_repo()
        return {"ok": True, **repo.mark_unit_superseded(unit_id, revision, superseded_by=f"human_checkup:{tag}",
                                                         reason=reason[:300], authority="owner_human_checkup_answer")}

    def preference_restore(self, unit_id: str, revision: str, *, tag: str) -> dict:
        """恢复被自动去重换掉的偏好：用去重日志里记下的原审计状态（consolidation-log.previous_audit）。"""
        root = Path(self.root or state_root())
        rows = [r for r in _read_jsonl(root / "guidance-v1" / "consolidation-log.jsonl")
                if r.get("unit_id") == unit_id and (not revision or str(r.get("revision")) == revision)]
        if not rows:
            return {"ok": False, "error": "consolidation_log_row_not_found"}
        prev = dict(rows[-1].get("previous_audit") or {})
        if prev.get("state") not in ("approved", "restricted", "needs_review", "stale"):
            prev = {"state": "needs_review", "scope_level": prev.get("scope_level") or "domain",
                    "validity_kind": prev.get("validity_kind") or "context_sensitive"}
        prev.update(reason=f"用户在人工体检里判定去重换错了，恢复原状态（{tag}）", restored_by="owner_human_checkup_answer",
                    superseded_by=None)
        self._guidance_repo().set_unit_audit(unit_id, str(rows[-1].get("revision")), prev)
        return {"ok": True, "unit_id": unit_id, "state": prev["state"]}


# --------------------------------------------------------------------------- 事件源与分诊

def _clip(text, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _plain(value) -> str:
    """把列表或元组写成“甲；乙”，不把方括号和引号露给用户。"""
    if isinstance(value, (list, tuple, set)):
        return "；".join(str(v).strip() for v in value if str(v or "").strip())
    return str(value or "")


def _how(tip: str, example: str) -> str:
    """每道题末尾固定带的“怎么选”和例子（例子都是虚构的日常小事，不取自用户数据）。"""
    return f"【怎么选】{tip}\n【举个例子】{example}"


_UNSURE = "说不清：看不懂或拿不准（选了之后：什么都不改，这题不算数）"
_OPT_REVISION = [("A", "改得对：改后的说法更符合我的实际做法（选了之后：保持现状）"),
                 ("B", "改错了或改坏了：改前的才对，或改后意思变了（选了之后：系统记下这次改错，能撤销的自动撤销，恢复成改前的样子）"),
                 ("C", _UNSURE)]
_OPT_ROLLBACK = [("A", "退回得对，原来那样就好：改前的说法才符合我（选了之后：保持现状）"),
                 ("B", "退回错了，这次修改其实是对的：改后的说法才符合我（选了之后：Agent 会把这条修改重新提出来）"),
                 ("C", _UNSURE)]
_OPT_RETIRED = [("A", "换得对：原来那条的意思都还在，没丢东西（选了之后：保持现状）"),
                ("B", "换错了，原来那条应该恢复：原来那条有的要求丢了，或意思被改了（选了之后：系统自动把原来那条恢复使用）"),
                ("C", _UNSURE)]
_OPT_DELAYED = [("A", "帮上忙了：这段时间 AI 在这件事上做得更合我意（选了之后：保留这次修改）"),
                ("B", "添乱了：这段时间 AI 在这件事上反而做得不对（选了之后：系统自动撤销这次修改，恢复成改前的样子）"),
                ("C", "没感觉，说不清：没注意到有什么变化（选了之后：什么都不改，这题不算数）")]
_OPT_PREFERENCE = [("A", "一直是这样：以后遇到同样的场合，还照这条做（选了之后：保留，继续当长期习惯用）"),
                   ("B", "只是那一次：当时情况特殊，不是我的习惯（选了之后：Agent 会把它限定在当时那个场合，别处不再用）"),
                   ("C", "以前常这样，但以后想改：过去确实如此，今后不要了（选了之后：自动记为历史习惯，不再推荐，原话和记录都留着）"),
                   ("D", "不对：我没这样要求过，或意思记错了（选了之后：Agent 会按你补充的说法改正，请在补充里写上正确的说法）")]
_HOW_REVISION = _how("只看意思，不看措辞：对比“改前”和“改后”，哪个更符合你现在的实际做法。",
                     "改前是“周报每周五交”，改后是“周报每周一交”。你现在确实改成周一交了，选 A；你还是周五交，选 B。")
_HOW_ROLLBACK = _how("现在生效的是“改前”的说法。对比“改前”和“改后”，哪个更符合你现在的实际做法。",
                     "改前是“周报每周五交”，改后是“周报每周一交”，系统又退回成了周五。你确实是周五交，选 A；你其实已经改成周一交了，选 B。")
_HOW_RETIRED = _how("对着两条看：原来那条里你在意的要求，现在这条里是不是都还在。",
                    "原来是“汇报要用表格”，现在是“汇报要用表格，并在开头写结论”，原来的要求还在，选 A。"
                    "要是现在变成了“汇报要用图表”，原来的“用表格”丢了，选 B。")
_HOW_DELAYED = _how("回想这段时间 AI 在这件事上的表现，是比以前更合你意，还是反而出过错。",
                    "系统把“周报每周五交”改成了“周报每周一交”。这段时间 AI 都按周一提醒你，正合适，选 A；"
                    "你其实还是周五交，AI 却老在周一催，选 B。")
_HOW_PREFERENCE = _how("这段话是系统自己总结的，写得绕也没关系，只看意思：以后遇到同样的场合，你还希望 AI 照这条做吗？",
                       "系统记的是“交付文件用 PDF”。你一直都要 PDF，选 A；只是那一次对方要求 PDF，选 B；"
                       "以前都用 PDF、现在想改成发链接，选 C；你从没这样要求过，或意思记反了，选 D。")
_HOW_PAIR = _how("把自己当成提问的人：哪个回答你拿到手更能直接用。看有没有答对问题、合不合你的要求，不看长短和文采。"
                 "你的选择只用来校准系统的自动裁判，不会改动任何记忆。",
                 "问的是“帮我写一张请假条”。甲直接给了一张能用的请假条，乙讲了一堆写请假条的注意事项，甲更好。")
_OPT_PAIR = [("A", "回答甲更好"), ("B", "回答乙更好"), ("C", "差不多：两个都能用，或两个都不能用")]


def _kb_events(root: Path, since: dt.datetime, cfg: dict) -> tuple[list[dict], dt.datetime | None]:
    """知识库自动复盘：每个生效（或被自动退回）的批次一个事件，带分诊特征。"""
    runs = _read_jsonl(root / "knowledge-plane" / "auto-reflect-runs.jsonl")
    undone = {str(r.get("commit")) for r in _read_jsonl(root / "knowledge-plane" / "audit.jsonl")
              if r.get("action") == "undo" and r.get("ok")}
    flip = rule(cfg, "flip_flop_rule")
    flip_days = int(((flip or {}).get("params") or {}).get("window_days", 30))
    changes: dict[str, list[dt.datetime]] = {}
    for run in runs:
        at = _parse(run.get("at"))
        if run.get("dry_run") or not at:
            continue
        for batch in run.get("batches") or []:
            if batch.get("status") == "applied":
                for d in batch.get("diff") or []:
                    if re.match(r"^[a-z]+-\d+$", str(d.get("id") or "")):
                        changes.setdefault(f"{batch.get('target_kb_id') or batch.get('target')}#{d['id']}", []).append(at)
    events, latest = [], None
    for run in runs:
        at = _parse(run.get("at"))
        if run.get("dry_run") or not at or at <= since:
            continue
        latest = max(latest, at) if latest else at
        for n, batch in enumerate(run.get("batches") or []):
            status = batch.get("status")
            if status not in ("applied", "golden_reverted"):
                continue
            commit = str(batch.get("commit") or "")
            diff = [d for d in batch.get("diff") or [] if isinstance(d, dict)]
            rule_ids = [str(d.get("id")) for d in diff if re.match(r"^[a-z]+-\d+$", str(d.get("id") or ""))]
            target = str(batch.get("target_kb_id") or batch.get("target") or "")
            flips = max([sum(1 for t in changes.get(f"{target}#{rid}", []) if (at - t).days <= flip_days and t <= at) for rid in rule_ids] or [0])
            events.append({"source": "kb_auto_reflect", "key": f"kb:{commit or run.get('id')}:{n}", "at": at,
                           "run_id": run.get("id"), "commit": commit, "status": status,
                           "reverted": status == "golden_reverted" or any(commit and u.startswith(commit[:7]) for u in undone),
                           "n_sources": len(set(batch.get("sources") or [])), "n_changes": len(diff), "flips": flips,
                           "title": batch.get("title") or "", "target": str(batch.get("target") or ""), "target_kb_id": batch.get("target_kb_id"),
                           "summary": batch.get("summary") or "", "diff": diff, "rule_ids": rule_ids})
    return events, latest


def _kb_triage(ev: dict, cfg: dict) -> str | None:
    if ev["reverted"] and rule(cfg, "incident_rollback"):
        return "incident_rollback"
    flip = rule(cfg, "flip_flop_rule")
    if flip and ev["flips"] >= int((flip.get("params") or {}).get("min_changes", 2)):
        return "flip_flop_rule"
    hi = rule(cfg, "high_impact_revision")
    markers = ((hi or rule_any(cfg, "high_impact_revision") or {}).get("params") or {}).get("global_doc_markers") or []
    is_global = any(m and (m in ev["target"] or m in ev["title"]) for m in markers)
    weak = rule(cfg, "weak_evidence_high_impact")
    if weak:
        p = weak.get("params") or {}
        if ev["n_sources"] <= int(p.get("max_sources", 1)) and (ev["n_changes"] >= int(p.get("min_changes", 2)) or is_global):
            return "weak_evidence_high_impact"
    if hi and (is_global or ev["n_changes"] >= int((hi.get("params") or {}).get("min_changes", 5))):
        return "high_impact_revision"
    taste = rule(cfg, "taste_rule")
    if taste:
        blob = " ".join(str(d.get("after") or d.get("before") or "") for d in ev["diff"]) + ev["summary"]
        if any(m in blob for m in (taste.get("params") or {}).get("taste_markers") or []):
            return "taste_rule"
    return None


def rule_any(cfg: dict, rule_id: str) -> dict | None:
    return next((r for r in cfg.get("rules") or [] if r.get("id") == rule_id), None)


def _kb_question(ev: dict) -> dict:
    shown = []
    for d in ev["diff"][:3]:
        before, after = _clip(d.get("before"), 160) or "（无）", _clip(d.get("after"), 160) or "（删掉了）"
        shown.append(f"· {d.get('change') or '改动'}：改前“{before}” → 改后“{after}”")
    more = f"（另有 {len(ev['diff']) - 3} 处没列出）" if len(ev["diff"]) > 3 else ""
    head = f"知识库《{_clip(ev['title'] or ev['target'], 40)}》" if (ev["title"] or ev["target"]) else "知识库里的一份文档"
    ref = {"kind": "kb_revision", "commit": ev["commit"] or None, "run_id": ev["run_id"], "target": ev["target"],
           "target_kb_id": ev["target_kb_id"], "doc_title": ev["title"], "rule_ids": ev["rule_ids"], "incident": ev["reverted"]}
    if ev["reverted"]:
        text = (f"【发生了什么】系统自动改了{head}，随后又自己把这次修改退回了，现在用的还是改前的说法。改动是：\n" + "\n".join(shown) + more +
                "\n【要你判断】退回得对吗？\n" + _HOW_ROLLBACK)
        return make_question("q1", "judge", text, _OPT_ROLLBACK, ref)
    text = f"【发生了什么】系统自动改了{head}：\n" + "\n".join(shown) + more + "\n【要你判断】这样改对吗？\n" + _HOW_REVISION
    return make_question("q1", "judge", text, _OPT_REVISION, ref)


def _guidance_db(root: Path) -> Path | None:
    cfg = _read_json(root / "guidance-v1" / "guidance-v1.json", {}) or {}
    raw = cfg.get("registry") if isinstance(cfg, dict) else None
    for candidate in ([Path(os.path.expanduser(str(raw)))] if raw else []) + [root / "guidance-v1" / "guidance.sqlite3"]:
        if not candidate.is_absolute():
            candidate = root / "guidance-v1" / candidate
        if candidate.is_file():
            return candidate
    return None


def _ro(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _user_quotes(payload: dict) -> list[dict]:
    """偏好依据里用户本人的原话：[{quote, at, session}]，按时间排。助手或转述来源的不算。"""
    out = []
    for ref in payload.get("evidence_refs") or []:
        if not isinstance(ref, dict):
            continue
        role = ref.get("stored_role") or ref.get("role")
        if role and role != "user":
            continue
        quote = re.sub(r"\s+", " ", str(ref.get("quote") or "")).strip()
        if not quote:
            continue
        at = _parse(ref.get("event_at")) or _parse(ref.get("stored_at"))
        session = ref.get("evidence_group_id") or ref.get("document_id") or ref.get("session_id") or ref.get("memory_id")
        out.append({"quote": quote, "at": at, "session": str(session) if session else None})
    out.sort(key=lambda r: r["at"] or dt.datetime.max.replace(tzinfo=dt.timezone.utc))
    return out


def _sessions(quotes: list[dict]) -> int:
    """依据来自几次对话：按来源会话（文档）去重；拿不到会话标识的按日期去重。"""
    keys = {q["session"] or (q["at"].date().isoformat() if q["at"] else None) for q in quotes}
    return len({k for k in keys if k})


def _has_conflict_marker(payload: dict) -> bool:
    gov = payload.get("governance") if isinstance(payload.get("governance"), dict) else {}
    promo_rules = ((gov.get("promotion") or {}).get("rules") or {}) if isinstance(gov.get("promotion"), dict) else {}
    return bool(gov.get("conflicts_with") or payload.get("potential_conflict") or gov.get("potential_conflict")
                or (isinstance(promo_rules, dict) and promo_rules.get("potential_conflict")))


class _ConflictChecker:
    """与已有偏好的确定性冲突预筛（沿用偏好库 preference_conflicts.prefilter，不调模型）。

    已有偏好的视图只算一次；模块不可用或出错时当没有冲突（只是少问，不影响任何自动流程）。"""

    def __init__(self, others: list[dict]):
        self.others, self._pc, self._conf, self._views = others, None, None, None

    def _ready(self) -> bool:
        if self._views is not None:
            return bool(self._pc)
        self._views = []
        try:
            guidance_dir = _LIB.parents[1] / "guidance"
            if str(guidance_dir) not in sys.path:
                sys.path.append(str(guidance_dir))
            import preference_conflicts as pc  # type: ignore
            self._pc, self._conf = pc, pc.load_config()
            self._views = [pc.view(o, self._conf) for o in self.others]
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("human_checkup._ready", quiet_exc)
            self._pc = None
        return bool(self._pc)

    def __call__(self, payload: dict) -> bool:
        if not self.others or not self._ready():
            return False
        try:
            mine = self._pc.view(payload, self._conf)
            return any(self._pc.prefilter(mine, ov, self._conf) for ov in self._views if ov.get("id") != mine.get("id"))
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("human_checkup.__call__", quiet_exc)
            return False


def _preference_events(root: Path, since: dt.datetime, cfg: dict | None = None) -> tuple[list[dict], dt.datetime | None]:
    db = _guidance_db(root)
    if db is None:
        return [], None
    events, latest = [], None
    try:
        with contextlib.closing(_ro(db)) as conn:
            rows = conn.execute("SELECT unit_id, revision, created_at, payload_json FROM unit_revisions WHERE active=1 AND created_at > ?",
                                (since.timestamp(),)).fetchall()
            spec = rule_any(cfg or {}, "preference_long_term") or {}
            tiers = (spec.get("params") or {}).get("tiers") or ["stable"]
            need_others = bool((spec.get("params") or {}).get("conflict_prefilter", True)) and any(
                (json.loads(r["payload_json"] or "{}").get("governance") or {}).get("tier") in tiers for r in rows)
            others_rows = conn.execute("SELECT unit_id, payload_json FROM unit_revisions WHERE active=1").fetchall() if need_others else []
            superseded = set()
            if need_others:
                with contextlib.suppress(sqlite3.Error):
                    superseded = {r[0] for r in conn.execute("SELECT unit_id FROM unit_audits WHERE state='superseded'")}
    except (sqlite3.Error, ValueError):
        return [], None
    others = []
    for r in others_rows:
        if r["unit_id"] in superseded:
            continue
        with contextlib.suppress(ValueError):
            others.append({**json.loads(r["payload_json"] or "{}"), "id": r["unit_id"]})
    checker = _ConflictChecker(others)
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except ValueError:
            continue
        at = _parse(row["created_at"])
        latest = max(latest, at) if latest and at else (at or latest)
        gov = payload.get("governance") or {}
        reason = str(payload.get("derived_reason") or "")
        quotes = _user_quotes(payload)
        tier = gov.get("tier")
        conflict = _has_conflict_marker(payload)
        if not conflict and tier in (((rule_any(cfg or {}, "preference_long_term") or {}).get("params") or {}).get("tiers") or ["stable"]):
            conflict = checker({**payload, "id": row["unit_id"]})
        events.append({"source": "preference", "key": f"pref:{row['unit_id']}", "at": at, "unit_id": row["unit_id"],
                       "revision": row["revision"], "tier": tier, "promoted": "promot" in reason,
                       "derived": bool(reason), "text": payload.get("text") or payload.get("statement") or "",
                       "applies_when": payload.get("applies_when") or "", "quotes": quotes, "sessions": _sessions(quotes),
                       "conflict": conflict})
    return events, latest


def _preference_triage(ev: dict, cfg: dict) -> str | None:
    """只在“与已有偏好冲突”或“依据只来自一次对话”时问；多次对话、无冲突的系统自己判断；没有原话的不问。"""
    spec = rule(cfg, "preference_long_term")
    if not spec or not ev["text"] or not ev.get("quotes"):
        return None
    tiers = (spec.get("params") or {}).get("tiers") or ["stable"]
    if ev["tier"] in tiers and (ev["promoted"] or not ev["derived"]) and (ev.get("conflict") or ev.get("sessions", 0) <= 1):
        return "preference_long_term"
    return None


def _preference_question(ev: dict, cfg: dict | None = None) -> dict | None:
    """偏好题：先贴用户原话（带日期，最多 max_quotes 条），再问“实际做法”。拿不到原话就不出题（返回 None）。"""
    quotes = ev.get("quotes") or []
    if not quotes or not ev.get("text"):
        return None
    params = ((rule_any(cfg or {}, "preference_long_term") or {}).get("params") or {})
    max_quotes, chars = int(params.get("max_quotes", 3)), int(params.get("quote_chars", 80))
    shown = quotes[-max_quotes:]  # 最近的几条
    lines = [f"【系统记下的你的习惯】“{_clip(ev['text'], 220)}”"]
    if ev["applies_when"]:
        lines.append(f"【适用场合】{_clip(_plain(ev['applies_when']), 80)}")
    lines.append(f"【依据：你说过的原话】（共 {len(quotes)} 条，列出 {len(shown)} 条）")
    for q in shown:
        day = q["at"].date().isoformat() if q["at"] else "日期不详"
        lines.append(f"· {day}：“{_clip(q['quote'], chars)}”")
    if ev.get("sessions", 0) <= 1:
        first = next((q["at"] for q in quotes if q["at"]), None)
        lines.append(f"（这条只在 {first.date().isoformat()} 的一次对话里出现过）" if first else "（这条只在某一次对话里出现过）")
    if ev.get("conflict"):
        lines.append("（它和你已有的另一条偏好可能互相矛盾）")
    lines.append("【要你判断】回想最近几次，你实际是不是这样做的？")
    lines.append(_HOW_PREFERENCE)
    system_view = "long_term" if ev.get("tier") in (params.get("tiers") or ["stable"]) else "situational"
    return make_question("q1", "pick4", "\n".join(lines),
                         _OPT_PREFERENCE,
                         {"kind": "preference", "version": 2, "unit_id": ev["unit_id"], "revision": ev["revision"],
                          "system_view": system_view, "n_quotes": len(quotes), "sessions": ev.get("sessions", 0)})


def _pair_events(root: Path, since: dt.datetime, cfg: dict) -> tuple[list[dict], dt.datetime | None]:
    db = root / "eval" / "utility" / "credits.sqlite"
    if not db.is_file():
        return [], None
    events, latest = [], None
    try:
        with contextlib.closing(_ro(db)) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            metas = {}
            if "pair_meta" in tables:
                for r in conn.execute("SELECT task_id, delta, judge_json FROM pair_meta WHERE revoked_at IS NULL"):
                    try:
                        judge = json.loads(r["judge_json"] or "null") or {}
                    except ValueError:
                        judge = {}
                    metas[r["task_id"]] = {"delta": r["delta"], "judge": judge}
            rows = conn.execute("SELECT task_id, check_id, outcome, stable, batch_id, at FROM pair_results WHERE revoked_at IS NULL").fetchall() \
                if "pair_results" in tables else []
    except sqlite3.Error:
        return [], None
    for r in rows:
        at = _parse(r["at"])
        if not at or at <= since:
            continue
        latest = max(latest, at) if latest else at
        meta = metas.get(r["task_id"]) or {}
        runs = (meta.get("judge") or {}).get("runs") or []
        events.append({"source": "pair", "key": f"pair:{r['task_id']}", "at": at, "task_id": r["task_id"], "check_id": r["check_id"],
                       "batch_id": r["batch_id"], "outcome": r["outcome"], "stable": r["stable"], "delta": meta.get("delta"),
                       "consistent": (all(x.get("consistent", True) for x in runs) if runs else None)})
    return events, latest


def _pair_triage(ev: dict, cfg: dict) -> str | None:
    spec = rule(cfg, "judge_disagreement")
    if not spec:
        return None
    band = float((spec.get("params") or {}).get("tie_band", 0.25))
    if ev["consistent"] is False or (ev["delta"] is not None and abs(float(ev["delta"])) < band):
        return "judge_disagreement"
    if ev["delta"] is None and (ev["outcome"] == "tie" or ev["stable"] in (0, False)):
        return "judge_disagreement"
    return None


def _readable_in_chinese(text: str) -> bool:
    """体检题给人看：整段英文的回答判不了好坏，不出题（用户 2026-12 纠正）。"""
    letters = [c for c in _clip(text, 600) if c.isalpha()]
    return not letters or sum("\u4e00" <= c <= "\u9fff" for c in letters) >= 0.3 * len(letters)


def _pair_question(root: Path, ev: dict, rng: random.Random) -> tuple[dict, dict] | None:
    """盲测题：读任务包里的问题与两个回答，随机左右，题面只写“回答甲/回答乙”。"""
    pack = root / "eval" / "utility" / "replay" / str(ev["batch_id"] or "")
    task = _read_json(pack / "tasks" / f"{ev['task_id']}.json", None)
    result = _read_json(pack / "results" / f"{ev['task_id']}.json", None)
    if not isinstance(task, dict) or not isinstance(result, dict):
        return None
    answers = {}
    for run in result.get("runs") or []:
        arm = run.get("arm")
        if arm in ("with_memory", "without_memory") and arm not in answers and run.get("answer"):
            answers[arm] = run["answer"]
    if len(answers) < 2 or not all(_readable_in_chinese(a) for a in answers.values()):
        return None
    order = ["with", "without"]
    rng.shuffle(order)
    full = {"with": answers["with_memory"], "without": answers["without_memory"]}
    text = (f"同一个问题，两个回答哪个更好？\n问题：“{_clip(task.get('prompt'), 300)}”\n"
            f"回答甲：“{_clip(full[order[0]], 600)}”\n回答乙：“{_clip(full[order[1]], 600)}”\n" + _HOW_PAIR)
    q = make_question("q1", "pick3", text, _OPT_PAIR,
                      {"kind": "pair", "task_id": ev["task_id"], "check_id": ev["check_id"], "batch_id": ev["batch_id"],
                       "judge_outcome": ev["outcome"], "judge_delta": ev["delta"], "judge_consistent": ev["consistent"]})
    return q, {"blind": {"q1": {"A": order[0], "B": order[1]}}}


# --------------------------------------------------------------------------- 新事件源（WP-815）：被换掉的在用记忆、延迟回看

class _Usage:
    """“这条记忆被用到过几次”的只读计数。知识库：knowledge-plane/audit.jsonl 的检索命中与读取；
    偏好：guidance-v1/receipts 的投递回执。文件读一次，按需计数；拿不到来源返回 None（不是 0）。"""

    def __init__(self, root: Path):
        self.root = root
        self._kb: list | None = None
        self._pref: list | None = None

    def _kb_rows(self) -> list | None:
        audit = self.root / "knowledge-plane" / "audit.jsonl"
        if not audit.is_file():
            return None
        if self._kb is None:
            rows = []
            for r in _read_jsonl(audit):
                kind = r.get("kind")
                at = _parse(r.get("at"))
                if kind not in ("search", "read") or not at:
                    continue
                if kind == "read":
                    docs = [str(r.get("path") or "")]
                else:
                    docs = [str(h.get("doc") if isinstance(h, dict) else h) for h in (r.get("hits") or r.get("top") or [])]
                rows.append((at, docs))
            self._kb = rows
        return self._kb

    def kb(self, path: str, since: dt.datetime, until: dt.datetime) -> int | None:
        rows = self._kb_rows()
        if rows is None or not path:
            return None
        return sum(1 for at, docs in rows if since <= at <= until and any(d == path or d.endswith(":" + path) for d in docs))

    def preference(self, unit_id: str, since: dt.datetime, until: dt.datetime) -> int | None:
        base = self.root / "guidance-v1" / "receipts"
        if not base.is_dir():
            return None
        if self._pref is None:
            self._pref = []
            floor = (until - dt.timedelta(days=400)).timestamp()
            for f in base.glob("*.json"):
                try:
                    if f.stat().st_mtime < floor:
                        continue
                except OSError:
                    continue
                r = _read_json(f, None)
                if not isinstance(r, dict):
                    continue
                at = _parse(r.get("at"))
                ids = {str(g.get("id")) for g in r.get("guidance_items") or [] if isinstance(g, dict)} | {str(x) for x in r.get("record_ids") or []}
                if at:
                    self._pref.append((at, ids))
        return sum(1 for at, ids in self._pref if since <= at <= until and unit_id in ids)

    def fires(self, ids: list[str], since: dt.datetime, until: dt.datetime) -> int | None:
        """机制触发日志（audit/mechanism-fires）里，这些规则条目实际起作用的次数。"""
        base = self.root / "audit" / "mechanism-fires"
        if not base.is_dir() or not ids:
            return None
        want, n, day = set(ids), 0, since.date()
        while day <= until.date():
            for r in _read_jsonl(base / f"{day.isoformat()}.jsonl"):
                at = _parse(r.get("at"))
                if r.get("id") in want and at and since <= at <= until:
                    n += 1
            day += dt.timedelta(days=1)
        return n


def _unit_texts(root: Path, unit_ids: list[str]) -> dict[str, str]:
    db = _guidance_db(root)
    if db is None or not unit_ids:
        return {}
    out = {}
    try:
        with contextlib.closing(_ro(db)) as conn:
            for uid in unit_ids:
                row = conn.execute("SELECT payload_json FROM unit_revisions WHERE unit_id=? ORDER BY active DESC, created_at DESC LIMIT 1",
                                   (uid,)).fetchone()
                if row:
                    with contextlib.suppress(ValueError):
                        p = json.loads(row["payload_json"] or "{}")
                        out[uid] = str(p.get("text") or p.get("statement") or "")
    except sqlite3.Error:
        return out
    return out


def _retired_events(root: Path, since: dt.datetime, cfg: dict, usage: "_Usage") -> tuple[list[dict], dt.datetime | None]:
    """系统自动把记忆标为已取代/并入别的条目：知识库取代账本（merge-ledger applied.superseded）与偏好自动去重（consolidation-log）。"""
    spec = rule_any(cfg, "retired_in_use") or {}
    window = int((spec.get("params") or {}).get("hit_window_days", 30))
    events, latest = [], None
    for r in _read_jsonl(root / "knowledge-plane" / "merge-ledger.jsonl"):
        sup = r.get("superseded")
        at = _parse(r.get("at"))
        if r.get("type") != "applied" or not isinstance(sup, dict) or not at or at <= since:
            continue
        latest = max(latest, at) if latest else at
        path = str(sup.get("path") or "")
        events.append({"source": "retired", "store": "kb", "key": f"retired:kb:{sup.get('kb_id') or path}", "at": at,
                       "path": path, "kb_id": sup.get("kb_id"), "commit": sup.get("commit"), "new_title": r.get("title") or "",
                       "new_kb_id": r.get("kb_id"), "hits": usage.kb(path, at - dt.timedelta(days=window), at)})
    rows = [r for r in _read_jsonl(root / "guidance-v1" / "consolidation-log.jsonl") if (_parse(r.get("at")) or since) > since]
    texts = _unit_texts(root, sorted({str(r.get("unit_id")) for r in rows} | {str(r.get("superseded_by")) for r in rows if r.get("superseded_by")}))
    for r in rows:
        at = _parse(r.get("at"))
        uid = str(r.get("unit_id") or "")
        if not uid:
            continue
        latest = max(latest, at) if latest else at
        events.append({"source": "retired", "store": "preference", "key": f"retired:pref:{uid}", "at": at, "unit_id": uid,
                       "revision": r.get("revision"), "superseded_by": r.get("superseded_by"), "text": texts.get(uid, ""),
                       "canonical_text": texts.get(str(r.get("superseded_by") or ""), ""),
                       "hits": usage.preference(uid, at - dt.timedelta(days=window), at)})
    return events, latest


def _retired_triage(ev: dict, cfg: dict) -> str | None:
    spec = rule(cfg, "retired_in_use")
    if not spec or ev.get("hits") is None:
        return None
    return "retired_in_use" if ev["hits"] >= int((spec.get("params") or {}).get("min_hits", 1)) else None


def _retired_question(ev: dict, cfg: dict | None = None) -> dict | None:
    window = int(((rule_any(cfg or {}, "retired_in_use") or {}).get("params") or {}).get("hit_window_days", 30))
    day = ev["at"].date().isoformat() if ev.get("at") else "最近"
    used = f"\n（原来那条在停用前 {window} 天里被用到过 {ev['hits']} 次。）" if ev.get("hits") is not None else ""
    if ev["store"] == "kb":
        new = f"，以后改用《{_clip(ev['new_title'], 40)}》" if ev.get("new_title") else ""
        text = (f"【发生了什么】{day}，系统把知识库文档《{_clip(ev['path'], 60)}》停用了{new}。{used}"
                f"\n【要你判断】这条换得对不对？\n" + _HOW_RETIRED)
        ref = {"kind": "retired", "store": "kb", "commit": ev.get("commit"), "path": ev["path"], "kb_id": ev.get("kb_id"),
               "hits": ev.get("hits")}
    else:
        if not ev.get("text"):
            return None
        if ev.get("canonical_text"):
            head = (f"【发生了什么】{day}，系统整理你的习惯时，觉得下面两条说的是同一件事，就把“原来那条”停用了，以后只用“现在这条”。"
                    f"\n【原来那条（已停用）】“{_clip(ev['text'], 160)}”\n【现在这条（在用）】“{_clip(ev['canonical_text'], 160)}”")
        else:
            head = (f"【发生了什么】{day}，系统整理你的习惯时，把下面这条当成重复的停用了。"
                    f"\n【原来那条（已停用）】“{_clip(ev['text'], 160)}”")
        text = head + used + "\n【要你判断】这条换得对不对？\n" + _HOW_RETIRED
        ref = {"kind": "retired", "store": "preference", "unit_id": ev["unit_id"], "revision": ev.get("revision"), "hits": ev.get("hits")}
    return make_question("q1", "judge", text, _OPT_RETIRED, ref)


def enqueue_retired_in_use(*, store: str, memory_id: str, text: str, hits: int, at: dt.datetime | None = None,
                           replaced_by_text: str = "", recover: dict | None = None, root: Path | None = None,
                           config: dict | None = None, now: dt.datetime | None = None, environ=None) -> dict:
    """接入点：其他存储（如 Postgres 记忆的取代/冷存档、效用降级真正生效时）自动换掉一条在用记忆后调用。

    事后告知，不拦截；hits 为近 hit_window_days 天检索命中次数，不够 min_hits 不入队。按频率状态机抽样。"""
    cfg = config or load_config()
    now = _now(now)
    ev = {"source": "retired", "store": store, "key": f"retired:{store}:{memory_id}", "at": at or now, "hits": int(hits),
          "text": text, "canonical_text": replaced_by_text, "unit_id": memory_id, "path": memory_id, "new_title": replaced_by_text}
    if _retired_triage(ev, cfg) is None:
        return {"status": "not_needed"}
    if not frequency_allows(cfg, _load_freq(root), "retired_in_use", ev["key"]):
        return {"status": "frequency_skipped"}
    q = _retired_question(ev, cfg) if store in ("kb", "preference") else make_question(
        "q1", "judge", (f"【发生了什么】系统自动把下面这条记忆停用了（换成了别的，或收进了不常用的存档）。"
                        f"\n【原来那条（已停用）】“{_clip(text, 160)}”\n（它最近被用到过 {int(hits)} 次。）"
                        f"\n【要你判断】这条换得对不对？\n" + _HOW_RETIRED),
        [("A", "换得对：这条确实用不着了（选了之后：保持现状）"),
         ("B", "换错了，原来那条应该恢复：这条我还要用（选了之后：Agent 会把它恢复使用）"), ("C", _UNSURE)],
        {"kind": "retired", "store": store, "memory_id": memory_id, "recover": recover or {}, "hits": int(hits)})
    if q is None:
        return {"status": "skipped_no_text"}
    return enqueue_human_check(rule_id="retired_in_use", object_key=ev["key"], questions=[q],
                               source={"module": f"retired:{store}", "event": "retired_in_use", "at": _iso(ev["at"])},
                               root=root, config=cfg, now=now, environ=environ)


def _delayed_events(root: Path, now: dt.datetime, cfg: dict, usage: "_Usage", done: set) -> list[dict]:
    """自动修订生效满 after_days 天的回看候选（知识库自动复盘里生效且没被退回/撤销的批次），每批只问一次。"""
    spec = rule_any(cfg, "delayed_review") or {}
    p = spec.get("params") or {}
    after, dormant = int(p.get("after_days", 14)), int(p.get("dormant_days", 60))
    events, _ = _kb_events(root, now - dt.timedelta(days=dormant), cfg)
    out = []
    for ev in events:
        key = "delayed:" + ev["key"]
        age = (now - ev["at"]).days
        if ev["status"] != "applied" or ev["reverted"] or key in done or age < after or age > dormant:
            continue
        fired = usage.fires(ev["rule_ids"], ev["at"], now)
        reads = usage.kb(ev["target"], ev["at"], now)
        uses = None if fired is None and reads is None else (fired or 0) + (reads or 0)
        out.append({**ev, "source": "delayed", "key": key, "age_days": age, "uses": uses})
    return out


def _delayed_triage(ev: dict, cfg: dict) -> str | None:
    spec = rule(cfg, "delayed_review")
    if not spec:
        return None
    need = int((spec.get("params") or {}).get("min_fires", 5))
    return "delayed_review" if ev["uses"] is None or ev["uses"] >= need else None


def _delayed_question(ev: dict) -> dict:
    shown = []
    for d in ev["diff"][:3]:
        before, after = _clip(d.get("before"), 120) or "（无）", _clip(d.get("after"), 120) or "（删掉了）"
        shown.append(f"· {d.get('change') or '改动'}：改前“{before}” → 改后“{after}”")
    more = f"（另有 {len(ev['diff']) - 3} 处没列出）" if len(ev["diff"]) > 3 else ""
    head = f"知识库《{_clip(ev['title'] or ev['target'], 40)}》" if (ev["title"] or ev["target"]) else "知识库里的一份文档"
    used = (f"这段时间它实际被用到约 {ev['uses']} 次。" if ev["uses"] is not None
            else "（系统拿不到它被用到的次数，只按天数来问。）")
    text = (f"【发生了什么】大约 {ev['age_days']} 天前（{ev['at'].date().isoformat()}），系统自动改了{head}：\n" + "\n".join(shown) + more +
            f"\n{used}\n【要你判断】这段时间它帮上忙了还是添乱了？\n" + _HOW_DELAYED)
    ref = {"kind": "delayed", "commit": ev["commit"] or None, "run_id": ev["run_id"], "target": ev["target"], "doc_title": ev["title"],
           "rule_ids": ev["rule_ids"], "uses": ev["uses"], "uncounted": ev["uses"] is None, "age_days": ev["age_days"]}
    return make_question("q1", "judge", text, _OPT_DELAYED, ref)


def _self_consistency_plan(root: Path, now: dt.datetime, cfg: dict, state: dict, rng: random.Random) -> dict | None:
    """自我一致性抽测（默认关）：每月最多一次，把用户 min_age_days 天前答过的一道题原样再问一次。不回写、不动频率状态。"""
    spec = rule(cfg, "self_consistency")
    if not spec:
        return None
    p = spec.get("params") or {}
    last = _parse(state.get("last_self_consistency"))
    if last and (now - last).days < int(p.get("every_days", 30)):
        return None
    used = set(state.get("consistency_used") or [])
    cutoff = now - dt.timedelta(days=int(p.get("min_age_days", 30)))
    pool = [r for r in _read_jsonl(paths(root)["history"])
            if r.get("status") == "done" and r.get("category") != "consistency" and r.get("answers") and r.get("questions")
            and r.get("id") not in used and (_parse(r.get("completed_at") or r.get("finished_at")) or now) <= cutoff
            and all(q.get("type") != "spot" for q in r["questions"])]
    if not pool:
        return None
    orig = rng.choice(pool)
    questions = [{k: q.get(k) for k in ("qid", "type", "text", "options", "ref")} for q in orig["questions"]]
    private = {"consistency": {"original_item": orig["id"], "original_at": orig.get("completed_at") or orig.get("finished_at"),
                               "answers": {k: {"choice": v.get("choice")} for k, v in (orig.get("answers") or {}).items()}}}
    if (orig.get("private") or {}).get("blind"):
        private["blind"] = orig["private"]["blind"]
    return {"rule_id": "self_consistency", "object_key": f"consistency:{orig['id']}", "questions": questions, "private": private,
            "source": {"module": "self_consistency", "event": "self_consistency", "at": _iso(now)}, "reason": spec.get("reason"),
            "calibration": False, "category": "consistency", "original": orig["id"]}


def frequency_allows(cfg: dict, fdata: dict | None, rule_id: str, key: str) -> bool:
    """频率状态机：这条规则降频后，这件事这次要不要入队（确定性抽样：同一件事结果固定）。"""
    ratio = freq_ratio(cfg, fdata, rule_id)
    return ratio >= 1 or _sampled(f"{key}|freq|{rule_id}", ratio)


# --------------------------------------------------------------------------- 分诊总流程

def scan(root: Path | None = None, now: dt.datetime | None = None, config: dict | None = None, *, write: bool = True,
         rng: random.Random | None = None, environ=None, model_fingerprint=current_model_fingerprint) -> dict:
    """每日检查调用：过期处理 → 模型换了就复位频率 → 读各事件源的新事件 → 分诊（按频率状态机抽样）→ 入队；
    再做延迟回看、自我一致性抽测（默认关）与“久无校准”兜底。"""
    now = _now(now)
    root = Path(root or state_root())
    cfg = config or load_config()
    if not enabled(environ):
        return {"enabled": False}
    rng = rng or random.Random()
    expired = expire_due(root, now) if write else []
    report: dict[str, Any] = {"expired": expired, "considered": {}, "queued": [], "merged": [], "dropped": [], "calibration": [],
                              "skipped_no_text": 0, "frequency_skipped": []}
    if write and freq_cfg(cfg).get("enabled", True):
        fp = model_fingerprint(root) if callable(model_fingerprint) else model_fingerprint
        res = freq_check_models(fp, root=root, config=cfg, now=now)
        if res.get("changed"):
            report["frequency_reset"] = res
    fdata = _load_freq(root) if freq_cfg(cfg).get("enabled", True) else None
    state = _read_json(paths(root)["scan"], {}) or {}
    lookback = now - dt.timedelta(days=int((cfg.get("queue") or {}).get("first_scan_lookback_days", 7)))
    cursors = state.get("cursors") or {}
    since = {k: (_parse(cursors.get(k)) or lookback) for k in ("kb", "preference", "pair", "retired")}
    pending_writes: list[dict] = []
    confident: list[dict] = []
    usage = _Usage(root)

    def plan(rule_id: str, ev: dict, build: Callable[[], tuple[dict, dict] | None], calibration: bool = False,
             would_rule: str | None = None) -> bool:
        built = build()
        if built is None or built[0] is None:
            report["skipped_no_text"] += 1
            return False
        question, private = built
        spec = rule_any(cfg, rule_id) or {}
        source = {"module": ev["source"], "event": rule_id, "at": _iso(ev["at"]) if ev.get("at") else None}
        if would_rule:
            source["would_rule"] = would_rule
        pending_writes.append({"rule_id": rule_id, "object_key": ev["key"], "questions": [question], "private": private,
                               "source": source, "reason": spec.get("reason"), "calibration": calibration})
        return True

    calib = rule(cfg, "calibration_sample")
    rate = float(((calib or {}).get("params") or {}).get("rate", 0.0)) if calib else 0.0
    rate *= freq_ratio(cfg, fdata, "calibration_sample")
    # 校准抽样单独限量：量大的事件源（如一次批量提炼出几百条偏好）不能把每周名额都占成抽样
    calib_cap = int(((calib or {}).get("params") or {}).get("max_per_week", 2))
    calib_left = [max(0, calib_cap - _calibration_this_week(root, now))]
    new_cursors = dict(cursors)
    for name, reader, triage, builder in (
        ("kb", lambda s: _kb_events(root, s, cfg), _kb_triage, lambda ev: (_kb_question(ev), {})),
        ("preference", lambda s: _preference_events(root, s, cfg), _preference_triage, lambda ev: (_preference_question(ev, cfg), {})),
        ("pair", lambda s: _pair_events(root, s, cfg), _pair_triage, lambda ev: _pair_question(root, ev, rng)),
        ("retired", lambda s: _retired_events(root, s, cfg, usage), _retired_triage, lambda ev: (_retired_question(ev, cfg), {})),
    ):
        try:
            events, latest = reader(since[name])
        except Exception as exc:  # noqa: BLE001 — 单个事件源坏了不影响其他
            report["considered"][name] = {"error": type(exc).__name__}
            continue
        report["considered"][name] = len(events)
        if latest:
            new_cursors[name] = _iso(latest)
        for ev in events:
            hit = triage(ev, cfg)
            would = None
            if hit and not frequency_allows(cfg, fdata, hit, ev["key"]):
                report["frequency_skipped"].append({"rule": hit, "object_key": ev["key"]})
                hit, would = None, hit
            if hit:
                plan(hit, ev, lambda ev=ev: builder(ev))
            elif name == "preference" and not (ev.get("text") and ev.get("quotes")):
                continue
            elif name == "retired":
                continue  # 没被用过的记忆被换掉不问，也不进校准池
            else:
                confident.append({"ev": ev, "builder": builder, "would": would})
                if calib and calib_left[0] > 0 and _sampled(ev["key"], rate):
                    if plan("calibration_sample", ev, lambda ev=ev: builder(ev), calibration=True, would_rule=would):
                        calib_left[0] -= 1
    # 延迟回看：生效满 after_days 天、用够 min_fires 次的自动修订，每批问一次
    done_delayed = set(state.get("delayed_done") or [])
    if rule(cfg, "delayed_review"):
        try:
            delayed = _delayed_events(root, now, cfg, usage, done_delayed)
        except Exception as exc:  # noqa: BLE001
            delayed = []
            report["considered"]["delayed"] = {"error": type(exc).__name__}
        else:
            report["considered"]["delayed"] = len(delayed)
        for ev in delayed:
            if not _delayed_triage(ev, cfg):
                continue
            if not frequency_allows(cfg, fdata, "delayed_review", ev["key"]):
                report["frequency_skipped"].append({"rule": "delayed_review", "object_key": ev["key"]})
                done_delayed.add(ev["key"])
                continue
            if plan("delayed_review", ev, lambda ev=ev: (_delayed_question(ev), {})):
                done_delayed.add(ev["key"])
    # 自我一致性抽测（默认关）
    consistency = _self_consistency_plan(root, now, cfg, state, rng) if write else None
    if consistency:
        pending_writes.append(consistency)
    # 久无校准兜底
    idle = rule(cfg, "idle_calibration")
    if idle and write:
        p = idle.get("params") or {}
        idle_days = int(p.get("idle_days", 30))
        data = _load_queue(root)
        last_created = max([_parse(i.get("created_at")) for i in data["items"]] +
                           [_parse(r.get("created_at")) for r in _read_jsonl(paths(root)["history"])] + [None], key=lambda x: x or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
        last_idle = _parse(state.get("last_idle_fallback"))
        quiet_since = last_created or _parse(state.get("first_scan_at")) or now
        if not pending_writes and (now - quiet_since).days >= idle_days and (not last_idle or (now - last_idle).days >= idle_days):
            pool = confident or [{"ev": ev, "builder": b, "would": None} for ev, b in _recent_confident(root, now - dt.timedelta(days=idle_days), cfg, rng)]
            rng.shuffle(pool)
            ratio = freq_ratio(cfg, fdata, "idle_calibration")
            batch = int(p.get("batch", 2))
            batch = 0 if ratio <= 0 else max(1, round(batch * ratio))
            for row in pool[:batch]:
                plan("idle_calibration", row["ev"], lambda row=row: row["builder"](row["ev"]), calibration=True, would_rule=row.get("would"))
            state["last_idle_fallback"] = _iso(now)
    if not write:
        report["would_queue"] = [{k: w[k] for k in ("rule_id", "object_key", "calibration")} for w in pending_writes]
        return report
    for w in sorted(pending_writes, key=lambda w: -int((rule_any(cfg, w["rule_id"]) or {}).get("priority", 1))):
        res = enqueue_human_check(rule_id=w["rule_id"], object_key=w["object_key"], questions=w["questions"], source=w["source"],
                                  reason=w["reason"], private=w["private"],
                                  category=w.get("category") or ("calibration" if w["calibration"] else None),
                                  root=root, config=cfg, now=now, environ=environ)
        bucket = {"queued": "queued", "merged": "merged", "dropped": "dropped"}.get(res["status"])
        if bucket:
            report[bucket].append(res.get("item_id") or w["object_key"])
            if w["calibration"] and res["status"] == "queued":
                report["calibration"].append(res["item_id"])
        if w["rule_id"] == "self_consistency" and res["status"] == "queued":
            state["last_self_consistency"] = _iso(now)
            state["consistency_used"] = (list(state.get("consistency_used") or []) + [w["original"]])[-500:]
            report["self_consistency"] = res["item_id"]
    state.update(cursors=new_cursors, last_scan_at=_iso(now), delayed_done=sorted(done_delayed)[-2000:])
    state.setdefault("first_scan_at", _iso(now))
    _atomic_json(paths(root)["scan"], state)
    return report


def _calibration_this_week(root: Path, now: dt.datetime) -> int:
    since = now - dt.timedelta(days=7)
    rows = _load_queue(root)["items"] + _read_jsonl(paths(root)["history"])
    return sum(1 for r in rows if r.get("category") == "calibration" and r.get("status") != "dropped"
               and (_parse(r.get("created_at")) or since) > since)


def _recent_confident(root: Path, since: dt.datetime, cfg: dict, rng: random.Random):
    """兜底抽样的候选：近 idle_days 天里系统有把握（没进队列）的事项。"""
    out = []
    for reader, triage, builder in (
        (lambda: _kb_events(root, since, cfg)[0], _kb_triage, lambda ev: (_kb_question(ev), {})),
        (lambda: _preference_events(root, since, cfg)[0], _preference_triage, lambda ev: (_preference_question(ev, cfg), {})),
        (lambda: _pair_events(root, since, cfg)[0], _pair_triage, lambda ev: _pair_question(root, ev, rng)),
    ):
        try:
            for ev in reader():
                if not triage(ev, cfg) and (ev.get("source") != "preference" or (ev.get("text") and ev.get("quotes"))):
                    out.append((ev, builder))
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("human_checkup._recent_confident", quiet_exc)
            continue
    return out


def estimate(root: Path | None = None, days: int = 28, config: dict | None = None) -> dict:
    """只读估算：按分诊规则，近 days 天的事件里各规则会命中几条（不入队、不写任何文件）。按当前频率档位折算。"""
    root = Path(root or state_root())
    cfg = config or load_config()
    since = _now() - dt.timedelta(days=days)
    counts: dict[str, int] = {}
    totals: dict[str, int] = {}
    questions = 0
    fdata = _load_freq(root) if freq_cfg(cfg).get("enabled", True) else None
    calib = rule(cfg, "calibration_sample")
    rate = float(((calib or {}).get("params") or {}).get("rate", 0.0)) if calib else 0.0
    rate *= freq_ratio(cfg, fdata, "calibration_sample")
    usage = _Usage(root)
    for name, reader, triage in (("kb", lambda: _kb_events(root, since, cfg)[0], _kb_triage),
                                 ("preference", lambda: _preference_events(root, since, cfg)[0], _preference_triage),
                                 ("pair", lambda: _pair_events(root, since, cfg)[0], _pair_triage),
                                 ("retired", lambda: _retired_events(root, since, cfg, usage)[0], _retired_triage)):
        try:
            events = reader()
        except Exception as exc:  # noqa: BLE001
            totals[name] = -1
            counts[f"{name}:error:{type(exc).__name__}"] = 1
            continue
        totals[name] = len(events)
        for ev in events:
            hit = triage(ev, cfg)
            if hit and not frequency_allows(cfg, fdata, hit, ev["key"]):
                hit = None
            if not hit and name != "retired" and (name != "preference" or ev.get("quotes")) and _sampled(ev["key"], rate):
                hit = "calibration_sample"
            if hit:
                counts[hit] = counts.get(hit, 0) + 1
    if "calibration_sample" in counts:  # 校准抽样每周限量（与 scan 一致）
        cap = int(((calib or {}).get("params") or {}).get("max_per_week", 2))
        counts["calibration_sample"] = min(counts["calibration_sample"], cap * max(1, round(days / 7)))
    hits = sum(counts.values())
    qcfg = cfg.get("queue") or {}
    return {"days": days, "events": totals, "by_rule": counts, "per_week": round(hits * 7 / days, 1),
            "weekly_cap": int(qcfg.get("weekly_cap", 10)), "weekly_question_cap": int(qcfg.get("weekly_question_cap", 15)),
            "note": "每条通常 1 道题；延迟回看与自我一致性抽测不在估算内"}


RED_RENOTIFY_DAYS = 7


def daily_notice(root: Path | None, report: dict, now: dt.datetime | None = None, config: dict | None = None) -> tuple[str, str] | None:
    """每日检查发不发本机通知：这次有新条目入队就提醒一次；变红后每 7 天最多再提醒一次。只提醒，不拦任何流程。"""
    now = _now(now)
    cfg = config or load_config()
    view = overview(root, now, cfg)
    if not view["count"]:
        return None
    new = [i for i in report.get("queued") or []]
    state_path = paths(root)["scan"]
    state = _read_json(state_path, {}) or {}
    last_red = _parse(state.get("red_notified_at"))
    if new:
        msg = (f"EP 新挑出 {len(new)} 条需要你亲自判断的事，现在一共 {view['count']} 条。"
               "有空时到控制台“人工体检”复制提示词发给任意 Agent 即可。")
        return ("EP：有事需要你判断", msg)
    if view["color"] == "red" and (not last_red or (now - last_red).days >= RED_RENOTIFY_DAYS):
        state["red_notified_at"] = _iso(now)
        _atomic_json(state_path, state)
        return ("EP：待你判断的事等了挺久",
                f"还有 {view['count']} 条，最老一条等了 {view['oldest_wait_days']} 天。不处理也不影响自动流程，过期后系统会自行处理。")
    return None
