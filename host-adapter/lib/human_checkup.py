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
  已过期、系统自行处理）、``events.jsonl``（入队/合并/丢弃流水）、``scan-state.json``（事件源游标）。
- 总开关 ``EP_HUMAN_CHECKUP``（默认开；off/0/false 关闭）。关闭时 scan 不入队、MCP 不列出工具。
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
import tempfile
from pathlib import Path
from typing import Any, Callable

SCHEMA = "ep.human_check.item.v1"
SWITCH_ENV = "EP_HUMAN_CHECKUP"
_LIB = Path(__file__).resolve().parent
CONFIG_PATH = _LIB.parents[1] / "config" / "human-checkup.json"
OFF_VALUES = {"0", "off", "false", "no", "disabled"}
OPEN_STATES = ("pending", "in_progress", "submitted")
CATEGORIES = ("uncertain", "user_only", "high_impact", "incident", "calibration")
QUESTION_TYPES = ("judge", "pick2", "pick3", "spot")
TYPE_LABELS = {"judge": "判断对错", "pick2": "二选一", "pick3": "三选一", "spot": "挑问题"}
CATEGORY_LABELS = {"uncertain": "系统拿不准", "user_only": "只有你知道", "high_impact": "影响面大",
                   "incident": "出过事", "calibration": "校准抽样"}

_FALLBACK_CONFIG: dict = {
    "queue": {"weekly_cap": 10, "expire_days": 30, "first_scan_lookback_days": 7, "max_questions_per_item": 3,
              "color": {"red_after_wait_days": 14, "red_high_priority_after_days": 3}},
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
            except Exception:  # noqa: BLE001 — 开关文件坏了按缺省处理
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
            "scan": base / "scan-state.json", "lock": base / ".lock",
            "pair_labels": root / "eval" / "utility" / "human-labels.jsonl",
            "preference_labels": root / "eval" / "human-checkup" / "preference-labels.jsonl",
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
        item = {"schema": SCHEMA, "id": _item_id(now, object_key), "created_at": _iso(now), "rule": rule_id, "category": cat,
                "reason": reason or spec.get("reason") or "", "priority": prio, "object_key": object_key, "source": source,
                "expires_at": _iso(now + dt.timedelta(days=int(qcfg.get("expire_days", 30)))), "status": "pending",
                "calibration": cat == "calibration", "questions": questions[:max_q], "private": private or {}}
        cap = int(qcfg.get("weekly_cap", 10))
        if len(recent) >= cap:
            victims = sorted((row for row in data["items"] if row.get("status") == "pending" and row in recent),
                             key=lambda row: (int(row.get("priority", 1)), row.get("created_at", "")))
            victim = victims[0] if victims and int(victims[0].get("priority", 1)) < prio else None
            if victim is None:
                _log(root, "dropped_over_cap", now, rule=rule_id, object_key=object_key, priority=prio,
                     note="本周名额已满，系统自行处理：保留自动结果")
                return {"status": "dropped", "reason": "weekly_cap"}
            data["items"].remove(victim)
            _finish(root, victim, "dropped", now, system_note="本周名额已满、被更重要的条目替换：系统自行处理，保留自动结果")
        data["items"].append(item)
        _save_queue(root, data)
        _log(root, "queued", now, item_id=item["id"], rule=rule_id, category=cat, priority=prio, object_key=object_key)
        return {"status": "queued", "item_id": item["id"]}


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
    views = []
    for item in open_items:
        view = public_item(item)
        view["wait_days"] = (now - (_parse(item.get("created_at")) or now)).days
        view["prompt"] = prompt_for([item])
        views.append(view)
    history = [public_item(row) for row in reversed(_read_jsonl(paths(root)["history"]))][:history_limit]
    qcfg = cfg.get("queue") or {}
    return {"enabled": enabled(), "count": len(open_items), **color, "weekly_cap": int(qcfg.get("weekly_cap", 10)),
            "week_used": len(_week_rows(root, data, now)), "items": views, "history": history,
            "prompt_all": prompt_for(open_items) if open_items else None,
            "rules": [{k: r.get(k) for k in ("id", "category", "enabled", "priority", "when", "exit")} for r in cfg.get("rules") or []],
            "color_rule": ((qcfg.get("color") or {}).get("rule")), "checked_at": _iso(now)}


# --------------------------------------------------------------------------- 提示词

def _cli() -> str:
    """提示词里的命令行写法：用本机实际的 ep-cli.py 路径，Agent 不必知道 ep 是否在 PATH 上。"""
    cli = _LIB.parent / "ep-cli.py"
    return f'python3 "{cli}" checkup' if cli.exists() else "ep checkup"


def prompt_for(items: list[dict]) -> str:
    """可复制的提示词（两部分：给 Agent 的操作说明 + 回复格式）。一条或多条都用这个。"""
    ids = [i["id"] for i in items]
    id_text = "、".join(ids)
    n_q = sum(len(i.get("questions") or []) for i in items)
    lines = [
        "【第一部分：给你（Agent）的操作说明】",
        f"我要清掉 EP（我的本机记忆系统）里 {len(ids)} 条待我判断的事项，编号：{id_text}，一共约 {n_q} 道题。",
        "这些题是 EP 自己挑出来、它判断不好、需要我本人判断的。请你按下面的步骤带我做完：",
        f"1. 领题：调用 EP 的 MCP 工具 human_checkup，参数 {{\"action\":\"start\",\"ids\":{json.dumps(ids)}}}"
        "（工具列表里看不到时也可以直接按名字调用）。调用不了就在终端运行："
        f"{_cli()} start {' '.join(ids)} --json ，后面的 submit / undo / complete 也用这个命令（见 --help）。",
        "2. 现场补测（可选，最多 2 道）：如果某条事项和“记忆有没有帮上忙”有关，你可以现场用 EP 的检索工具（ep_find 或 user_recall）"
        "问一两个相关问题，把 EP 返回的内容原样整理成一道“挑问题”题，编号 L1、L2，放在最后。",
        "3. 按第二部分的格式把所有题一次发给我，然后停下来等我作答。",
        "4. 我答完后，按每条事项分别提交：human_checkup，{\"action\":\"submit\",\"item_id\":\"编号\",\"answers\":{\"q1\":\"A\",…},"
        "\"comment\":\"我的评语原话\",\"live\":[现场补测题与我的答案]}（命令行：checkup submit 编号 --answers '{\"q1\":\"A\"}' --comment …）。",
        "5. 改善：提交结果里的 followups 是 EP 建议的改善动作。标了 undo 的，用 {\"action\":\"undo\",\"item_id\":…,\"qid\":…} 执行撤销"
        "（撤销自动执行，不用再问我）；其余按建议做，做不了的写明原因。",
        "6. 结项：每条事项调用 {\"action\":\"complete\",\"item_id\":\"编号\",\"summary\":\"你做了哪些改善（一两句话）\"}。全部结项后告诉我清掉了几条。",
        "不许做的事：不许替我作答或替我猜答案；不许跳题；盲测题不许透露、也不许猜测哪个回答用了记忆；不要把题目里的内部编号念给我。",
        "",
        "【第二部分：回复格式】",
        "请严格按这个格式发给我（每条事项一节，题号连续编）：",
        "—— 事项 1/N：<入队理由，一句话> ——",
        "第 1 题（判断对错 / 二选一 / 三选一 / 挑问题）：<题面原文>",
        "  A. <选项>",
        "  B. <选项>",
        "  C. <选项>（如有）",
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
    """领题：ids 为编号列表或 "all"。返回题包（对外视图，不含盲测映射）与提示词。"""
    now = _now(now)
    with _locked(root):
        data = _load_queue(root)
        if ids in (None, "all", ["all"]):
            chosen = [i for i in data["items"] if i.get("status") in ("pending", "in_progress")]
        else:
            chosen = [_find(data, str(i)) for i in (ids if isinstance(ids, list) else [ids])]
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
    return {"ok": True, "items": [public_item(i) for i in chosen], "count": len(chosen),
            "prompt": prompt_for(chosen) if chosen else None,
            "next": "把题按回复格式发给用户；用户答完后逐条 submit，再按 followups 改善，最后 complete。"}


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
        for qid, q in questions.items():
            result = _write_back(item, q, normalized[qid], host, now, sinks)
            if result.get("write"):
                writes.append(result["write"])
            if result.get("followup"):
                followups.append({"qid": qid, **result["followup"]})
        item["followups"] = followups
        item["writes"] = writes
        _save_queue(root, data)
    _log(root, "submitted", now, item_id=item_id, host=host)
    return {"ok": True, "item_id": item_id, "followups": followups, "writes": writes,
            "next": "按 followups 改善（undo 类用 action=undo 执行），然后 action=complete 写改善摘要。"}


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
    if kind == "kb_revision":
        verdict = {"A": "right", "B": "wrong", "C": "unsure"}.get(choice)
        if ref.get("incident"):  # 退回类题：A=退回得对 B=原修订其实是对的
            verdict = {"A": "rollback_right", "B": "rollback_wrong", "C": "unsure"}.get(choice)
        out: dict = {"write": {"store": "none", "verdict": verdict}}
        if verdict == "wrong":
            text = f"人工体检判定一次自动修订改错了：{ref.get('doc_title') or ref.get('target') or '知识库文档'}。" + (f"用户补充：{answer['note']}" if answer.get("note") else "")
            res = sinks.kb_signal(text=text[:600], rules=ref.get("rule_ids") or [], evidence=f"commit {ref.get('commit') or '-'}；{item['id']}/{question['qid']}",
                                  host=host, event=f"{item['id']}-{question['qid']}")
            out["write"] = {"store": "kb_meta_note", "kind": "correction", "result": res}
            if ref.get("commit"):
                out["followup"] = {"type": "undo", "commit": ref.get("commit"), "status": "suggested",
                                   "why": "用户判定这次自动修订改错了，建议撤销（自动执行，不等待）"}
        elif verdict == "rollback_wrong":
            out["followup"] = {"type": "advice", "status": "suggested",
                               "why": "用户认为被退回的修订其实是对的：请在知识库里用 kb_propose 重新提出这条修订，并在说明里注明人工体检认为退回有误"}
        return out
    if kind == "preference":
        verdict = {"A": "long_term", "B": "one_off", "C": "wrong"}.get(choice)
        row = {"schema": "ep.human_check.preference_label.v1", **base, "unit_id": ref.get("unit_id"), "revision": ref.get("revision"),
               "verdict": {"long_term": "good", "one_off": "irrelevant", "wrong": "harmful"}[verdict], "answer": verdict}
        sinks.preference_label(row)
        out = {"write": {"store": "preference_labels", "unit_id": ref.get("unit_id")}}
        if verdict == "wrong":
            out["followup"] = {"type": "advice", "status": "suggested",
                               "why": "用户说这条偏好不对：请用 EP 现有的偏好纠正入口（ep 偏好纠正 / manual_preference_correction.py）按用户补充的说法纠正"}
        elif verdict == "one_off":
            out["followup"] = {"type": "advice", "status": "suggested",
                               "why": "用户说这只是那一次的要求：请用偏好纠正入口把它限定到当时的情境，不再当长期习惯"}
        return out
    if kind == "memory":
        verdict = {"A": "good", "B": "irrelevant", "C": "harmful"}.get(choice)
        row = {"schema": "ep.spot_check.v1", "check_id": ref.get("check_id"), "verdict": verdict, "note": answer.get("note") or "",
               "missed": "", "judged_at": _iso(now), "checkup_item": item["id"], "memory_id": ref.get("memory_id")}
        sinks.memory_judgment(row)
        return {"write": {"store": "memory_judgments", "check_id": ref.get("check_id")}}
    return {}


def undo(item_id: str, qid: str, *, host: str = "unknown", root: Path | None = None, now: dt.datetime | None = None,
         sinks: "Sinks | None" = None) -> dict:
    """执行提交结果里标了 undo 的改善建议（走知识库现有的撤销通道）。只能撤用户判了“改错了”的那条。"""
    now = _now(now)
    sinks = sinks or Sinks(root)
    with _locked(root):
        data = _load_queue(root)
        item = _find(data, item_id)
        follow = next((f for f in item.get("followups") or [] if f.get("qid") == qid and f.get("type") == "undo"), None)
        if follow is None:
            raise CheckupError(f"{item_id}/{qid} has no undo suggestion")
        if follow.get("status") == "done":
            return {"ok": True, "already": True, "result": follow.get("result")}
        try:
            result = sinks.kb_undo(str(follow["commit"]))
            follow.update(status="done" if (result or {}).get("ok", True) else "failed", result=result, done_at=_iso(now), by=host)
        except Exception as exc:  # noqa: BLE001 — 撤销失败照实记下，交给 Agent 在摘要里说明
            follow.update(status="failed", result={"ok": False, "error": str(exc)[:300]}, done_at=_iso(now), by=host)
        _save_queue(root, data)
    _log(root, "undo", now, item_id=item_id, qid=qid, status=follow["status"])
    return {"ok": follow["status"] == "done", "status": follow["status"], "result": follow.get("result")}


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


# --------------------------------------------------------------------------- 事件源与分诊

def _clip(text, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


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
        text = f"系统自动改了{head}，随后又自动退回了这次修改。改动是：\n" + "\n".join(shown) + more + "\n退回得对吗？"
        return make_question("q1", "judge", text, [("A", "退回得对，原来那样就好"), ("B", "退回错了，这次修改其实是对的"), ("C", "说不清")], ref)
    text = f"系统自动改了{head}：\n" + "\n".join(shown) + more + "\n这样改对吗？"
    return make_question("q1", "judge", text, [("A", "改得对"), ("B", "改错了或改坏了"), ("C", "说不清")], ref)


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


def _preference_events(root: Path, since: dt.datetime) -> tuple[list[dict], dt.datetime | None]:
    db = _guidance_db(root)
    if db is None:
        return [], None
    events, latest = [], None
    try:
        with contextlib.closing(_ro(db)) as conn:
            rows = conn.execute("SELECT unit_id, revision, created_at, payload_json FROM unit_revisions WHERE active=1 AND created_at > ?",
                                (since.timestamp(),)).fetchall()
    except sqlite3.Error:
        return [], None
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except ValueError:
            continue
        at = _parse(row["created_at"])
        latest = max(latest, at) if latest and at else (at or latest)
        gov = payload.get("governance") or {}
        reason = str(payload.get("derived_reason") or "")
        events.append({"source": "preference", "key": f"pref:{row['unit_id']}", "at": at, "unit_id": row["unit_id"],
                       "revision": row["revision"], "tier": gov.get("tier"), "promoted": "promot" in reason,
                       "derived": bool(reason), "text": payload.get("text") or payload.get("statement") or "",
                       "applies_when": payload.get("applies_when") or ""})
    return events, latest


def _preference_triage(ev: dict, cfg: dict) -> str | None:
    spec = rule(cfg, "preference_long_term")
    if not spec or not ev["text"]:
        return None
    tiers = (spec.get("params") or {}).get("tiers") or ["stable"]
    if ev["tier"] in tiers and (ev["promoted"] or not ev["derived"]):
        return "preference_long_term"
    return None


def _preference_question(ev: dict) -> dict:
    when = f"（适用场合：{_clip(ev['applies_when'], 80)}）" if ev["applies_when"] else ""
    text = f"系统记下了你的一条习惯：“{_clip(ev['text'], 220)}”{when}\n这是你的长期习惯吗？"
    return make_question("q1", "pick3", text, [("A", "是，这是我的长期习惯"), ("B", "只是那一次的要求"), ("C", "不对，我不是这样")],
                         {"kind": "preference", "unit_id": ev["unit_id"], "revision": ev["revision"]})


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
    if len(answers) < 2:
        return None
    order = ["with", "without"]
    rng.shuffle(order)
    full = {"with": answers["with_memory"], "without": answers["without_memory"]}
    text = (f"同一个问题，两个回答哪个更好？\n问题：“{_clip(task.get('prompt'), 300)}”\n"
            f"回答甲：“{_clip(full[order[0]], 600)}”\n回答乙：“{_clip(full[order[1]], 600)}”")
    q = make_question("q1", "pick3", text, [("A", "回答甲更好"), ("B", "回答乙更好"), ("C", "差不多")],
                      {"kind": "pair", "task_id": ev["task_id"], "check_id": ev["check_id"], "batch_id": ev["batch_id"],
                       "judge_outcome": ev["outcome"], "judge_delta": ev["delta"], "judge_consistent": ev["consistent"]})
    return q, {"blind": {"q1": {"A": order[0], "B": order[1]}}}


def scan(root: Path | None = None, now: dt.datetime | None = None, config: dict | None = None, *, write: bool = True,
         rng: random.Random | None = None, environ=None) -> dict:
    """每日检查调用：过期处理 → 读各事件源的新事件 → 分诊 → 入队；最后做“久无校准”兜底。"""
    now = _now(now)
    root = Path(root or state_root())
    cfg = config or load_config()
    if not enabled(environ):
        return {"enabled": False}
    rng = rng or random.Random()
    expired = expire_due(root, now) if write else []
    state = _read_json(paths(root)["scan"], {}) or {}
    lookback = now - dt.timedelta(days=int((cfg.get("queue") or {}).get("first_scan_lookback_days", 7)))
    cursors = state.get("cursors") or {}
    since = {k: (_parse(cursors.get(k)) or lookback) for k in ("kb", "preference", "pair")}
    report: dict[str, Any] = {"expired": expired, "considered": {}, "queued": [], "merged": [], "dropped": [], "calibration": [],
                              "skipped_no_text": 0}
    pending_writes: list[dict] = []
    confident: list[dict] = []

    def plan(rule_id: str, ev: dict, build: Callable[[], tuple[dict, dict] | None], calibration: bool = False):
        built = build()
        if built is None:
            report["skipped_no_text"] += 1
            return
        question, private = built
        spec = rule_any(cfg, rule_id) or {}
        reason = spec.get("reason")
        pending_writes.append({"rule_id": rule_id, "object_key": ev["key"], "questions": [question], "private": private,
                               "source": {"module": ev["source"], "event": rule_id, "at": _iso(ev["at"]) if ev.get("at") else None},
                               "reason": reason, "calibration": calibration})

    calib = rule(cfg, "calibration_sample")
    rate = float(((calib or {}).get("params") or {}).get("rate", 0.0)) if calib else 0.0
    # 校准抽样单独限量：量大的事件源（如一次批量提炼出几百条偏好）不能把每周名额都占成抽样
    calib_cap = int(((calib or {}).get("params") or {}).get("max_per_week", 2))
    calib_left = [max(0, calib_cap - _calibration_this_week(root, now))]
    new_cursors = dict(cursors)
    for name, reader, triage, builder in (
        ("kb", lambda s: _kb_events(root, s, cfg), _kb_triage, lambda ev: (_kb_question(ev), {})),
        ("preference", lambda s: _preference_events(root, s), _preference_triage, lambda ev: (_preference_question(ev), {})),
        ("pair", lambda s: _pair_events(root, s, cfg), _pair_triage, lambda ev: _pair_question(root, ev, rng)),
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
            if hit:
                plan(hit, ev, lambda ev=ev: builder(ev))
            elif name == "preference" and not ev.get("text"):
                continue
            else:
                confident.append({"ev": ev, "builder": builder})
                if calib and calib_left[0] > 0 and _sampled(ev["key"], rate):
                    calib_left[0] -= 1
                    plan("calibration_sample", ev, lambda ev=ev: builder(ev), calibration=True)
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
            pool = confident or [{"ev": ev, "builder": b} for ev, b in _recent_confident(root, now - dt.timedelta(days=idle_days), cfg, rng)]
            rng.shuffle(pool)
            for row in pool[: int(p.get("batch", 2))]:
                plan("idle_calibration", row["ev"], lambda row=row: row["builder"](row["ev"]), calibration=True)
            state["last_idle_fallback"] = _iso(now)
    if not write:
        report["would_queue"] = [{k: w[k] for k in ("rule_id", "object_key", "calibration")} for w in pending_writes]
        return report
    for w in sorted(pending_writes, key=lambda w: -int((rule_any(cfg, w["rule_id"]) or {}).get("priority", 1))):
        res = enqueue_human_check(rule_id=w["rule_id"], object_key=w["object_key"], questions=w["questions"], source=w["source"],
                                  reason=w["reason"], private=w["private"], category="calibration" if w["calibration"] else None,
                                  root=root, config=cfg, now=now, environ=environ)
        bucket = {"queued": "queued", "merged": "merged", "dropped": "dropped"}.get(res["status"])
        if bucket:
            report[bucket].append(res.get("item_id") or w["object_key"])
            if w["calibration"] and res["status"] == "queued":
                report["calibration"].append(res["item_id"])
    state.update(cursors=new_cursors, last_scan_at=_iso(now))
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
        (lambda: _preference_events(root, since)[0], _preference_triage, lambda ev: (_preference_question(ev), {})),
        (lambda: _pair_events(root, since, cfg)[0], _pair_triage, lambda ev: _pair_question(root, ev, rng)),
    ):
        try:
            for ev in reader():
                if not triage(ev, cfg) and (ev.get("source") != "preference" or ev.get("text")):
                    out.append((ev, builder))
        except Exception:  # noqa: BLE001
            continue
    return out


def estimate(root: Path | None = None, days: int = 28, config: dict | None = None) -> dict:
    """只读估算：按分诊规则，近 days 天的事件里各规则会命中几条（不入队、不写任何文件）。"""
    root = Path(root or state_root())
    cfg = config or load_config()
    since = _now() - dt.timedelta(days=days)
    counts: dict[str, int] = {}
    totals: dict[str, int] = {}
    calib = rule(cfg, "calibration_sample")
    rate = float(((calib or {}).get("params") or {}).get("rate", 0.0)) if calib else 0.0
    for name, reader, triage in (("kb", lambda: _kb_events(root, since, cfg)[0], _kb_triage),
                                 ("preference", lambda: _preference_events(root, since)[0], _preference_triage),
                                 ("pair", lambda: _pair_events(root, since, cfg)[0], _pair_triage)):
        try:
            events = reader()
        except Exception as exc:  # noqa: BLE001
            totals[name] = -1
            counts[f"{name}:error:{type(exc).__name__}"] = 1
            continue
        totals[name] = len(events)
        for ev in events:
            hit = triage(ev, cfg) or ("calibration_sample" if _sampled(ev["key"], rate) else None)
            if hit:
                counts[hit] = counts.get(hit, 0) + 1
    if "calibration_sample" in counts:  # 校准抽样每周限量（与 scan 一致）
        cap = int(((calib or {}).get("params") or {}).get("max_per_week", 2))
        counts["calibration_sample"] = min(counts["calibration_sample"], cap * max(1, round(days / 7)))
    hits = sum(counts.values())
    return {"days": days, "events": totals, "by_rule": counts, "per_week": round(hits * 7 / days, 1),
            "weekly_cap": int((cfg.get("queue") or {}).get("weekly_cap", 10))}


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
