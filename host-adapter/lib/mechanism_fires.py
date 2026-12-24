"""机制与常驻规则的触发日志（J10 的前提：先知道谁真的起过作用，才谈得上“有它/没它”的分歧区）。

每当一条登记在册的机制或常驻规则在某一轮“实际起了作用”（被注入、被命中、拦了什么）时追加一行：
  {"at": 时间, "id": 机制或规则标识, "host": 宿主, "changed_output": true/false/null, "detail": {...小字典}}
changed_output 拿不到就记 null（未知）。只记录，不改任何行为。

文件：<状态根>/audit/mechanism-fires/YYYY-MM-DD.jsonl（按本地日期滚动，只追加）。两种行：
  record() 立即写一行（低频、想带 detail 的点）；
  fire() 只在内存里给计数加一，进程内所有机制合成一行再写：
    {"schema": "ep.mechanism_fire.v2", "at", "host", "tier", "synthetic", "fires": {标识: [改变, 未改变, 未知]}}
  一次钩子不管经过多少个机制都只多一次写盘；常驻进程（MCP）每 60 秒最多写一次。
测试与探针流量带 synthetic=true，汇总时默认不算。模型档在写盘时才查，不占钩子输出之前的时间。
保留由 scripts/ep-trace-lifecycle.py 的 mechanism_fires 段管理（默认 90 天后压缩归档，不删除）。

开关：环境变量 EVOLVING_PROFILE_MECHANISM_FIRE_LOG，默认开；设 0 / off / false 关闭。
钩子内调用：纯本地、无网络、无模型；任何异常都吞掉，绝不影响调用方。
"""
from __future__ import annotations

import atexit
import datetime as _dt
import json
import os
import importlib
import importlib.util
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any



def _sibling(name: str):
    """A module beside this file. guidance/ and events/ load this file by path, outside the package, where
    neither a relative nor a plain import finds its neighbours."""
    if __package__:
        return importlib.import_module("." + name, __package__)
    spec = importlib.util.spec_from_file_location("ep_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_note_quiet = _sibling("quiet_failures").note

SWITCH_ENV = "EVOLVING_PROFILE_MECHANISM_FIRE_LOG"
ROOT_ENV = "EVOLVING_PROFILE_MECHANISM_FIRE_ROOT"
SCHEMA = "ep.mechanism_fire.v1"
SCHEMA_BATCH = "ep.mechanism_fire.v2"
_MAX_DETAIL_CHARS = 400
FLUSH_SECONDS = 60.0
FLUSH_CALLS = 2000  # 常驻进程里极高频的点：不等满 60 秒也写一次，计数不会无限堆在内存里

# 同一进程里本文件可能以 lib.mechanism_fires 和 mechanism_fires 两个名字各导入一次；
# 计数放在共用的一处，否则宿主与档位只会设到其中一份上。
_STATE = sys.modules.setdefault("_ep_mechanism_fire_state", types.ModuleType("_ep_mechanism_fire_state"))
if not hasattr(_STATE, "lock"):
    _STATE.lock = threading.Lock()
    _STATE.counts, _STATE.context, _STATE.calls, _STATE.last_flush, _STATE.hooked = {}, {}, 0, time.monotonic(), False


def enabled(environ=None) -> bool:
    value = str((os.environ if environ is None else environ).get(SWITCH_ENV, "1")).strip().lower()
    return value not in ("0", "off", "false", "no")


def fire_root() -> Path:
    explicit = os.environ.get(ROOT_ENV)
    if explicit:
        return Path(os.path.expanduser(explicit))
    base = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or (Path.home() / ".evolving-profile"))
    return base / "audit" / "mechanism-fires"


def _writable() -> bool:
    # 测试里跑到真实钩子代码时不能往用户的审计目录写：没有显式指定目录就不写
    # （退出兜底写盘时 pytest 已清掉环境标记，所以还要看 pytest 是否加载在本进程里）
    testing = "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules
    return enabled() and not (testing and not os.environ.get(ROOT_ENV)
                              and not os.environ.get("EVOLVING_PROFILE_STATE_ROOT"))


def set_context(*, host: str | None = None, model=None, tier: str | None = None,
                synthetic: bool | None = None) -> None:
    """进程级上下文，各接入点就不必各自去认宿主与模型。只设给了值的项。
    model 可以是函数：认模型可能要读转录尾部，留到写盘时再做。"""
    try:
        with _STATE.lock:
            for key, value in (("host", host), ("model", model), ("tier", tier), ("synthetic", synthetic)):
                if value is not None:
                    _STATE.context[key] = value
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("mechanism_fires.set_context", quiet_exc)


def fire(mechanism_id: str, changed: bool | None = None, *, host: str | None = None, weight: int = 1) -> None:
    """高频点用：内存计数加一，不写盘、不抛错。changed：这次有没有真的改变输出；说不清就 None。

    weight=N：调用方自己抽样（每 N 次只记 1 次）时，这一次按 N 次计。"""
    try:
        with _STATE.lock:
            cell = _STATE.counts.setdefault(str(host or ""), {}).setdefault(str(mechanism_id), [0, 0, 0])
            cell[0 if changed is True else 1 if changed is False else 2] += max(1, int(weight))
            _STATE.calls += 1
            if not _STATE.hooked:
                _STATE.hooked = True
                atexit.register(flush)
            due = _STATE.calls >= FLUSH_CALLS or time.monotonic() - _STATE.last_flush >= FLUSH_SECONDS
        if due:
            flush()
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("mechanism_fires.fire", quiet_exc)


def _tier_of(context: dict) -> str | None:
    if context.get("tier"):
        return str(context["tier"])
    if not context.get("model"):
        return None
    try:
        model = context["model"]
        return _sibling("model_tiers").tier_for(model() if callable(model) else model)["tier"]
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("mechanism_fires._tier_of", quiet_exc)
        return None


def flush() -> bool:
    """把内存里的计数写成一行（每个宿主一行）。钩子在输出写完之后调；进程退出时兜底再调一次。"""
    try:
        with _STATE.lock:
            counts, _STATE.counts = _STATE.counts, {}
            _STATE.calls, _STATE.last_flush = 0, time.monotonic()
            context = dict(_STATE.context)
        if not counts or not _writable():
            return False
        now = _dt.datetime.now().astimezone()
        tier = _tier_of(context)
        synthetic = bool(context.get("synthetic") or os.environ.get("EP_SYNTHETIC_TYPE"))
        lines = []
        for host, fires in counts.items():
            row = {"schema": SCHEMA_BATCH, "at": now.isoformat(timespec="seconds"),
                   "host": host or str(context.get("host") or "unknown"), "tier": tier, "fires": fires}
            if synthetic:
                row["synthetic"] = True
            lines.append(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        root = fire_root()
        root.mkdir(parents=True, exist_ok=True)
        with (root / f"{now.date().isoformat()}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write("".join(lines))
        return True
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("mechanism_fires.flush", quiet_exc)
        return False


def _small(detail: Any) -> dict:
    if not isinstance(detail, dict):
        return {}
    out = {}
    for k, v in list(detail.items())[:8]:
        if isinstance(v, (int, float, bool)) or v is None:
            out[str(k)] = v
        else:
            out[str(k)] = str(v)[:120]
    text = json.dumps(out, ensure_ascii=False)
    return out if len(text) <= _MAX_DETAIL_CHARS else {"truncated": True}


def record(mechanism_id: str, *, host: str | None = None, changed_output: bool | None = None,
           detail: dict | None = None, now: _dt.datetime | None = None) -> bool:
    """追加一行；返回是否写入。开关关、标识为空或写盘失败都返回 False，从不抛错。"""
    try:
        if not mechanism_id or not _writable():
            return False
        now = now or _dt.datetime.now().astimezone()
        row = {"schema": SCHEMA, "at": now.isoformat(timespec="seconds"), "id": str(mechanism_id),
               "host": str(host or "unknown"), "changed_output": changed_output if isinstance(changed_output, bool) else None,
               "detail": _small(detail)}
        root = fire_root()
        root.mkdir(parents=True, exist_ok=True)
        with (root / f"{now.date().isoformat()}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception as quiet_exc:  # noqa: BLE001  日志失败绝不影响调用方
        _note_quiet("mechanism_fires.record", quiet_exc)
        return False


def _expand(row: dict):
    if row.get("id"):
        yield row
        return
    fires = row.get("fires")
    if not isinstance(fires, dict):
        return
    for mid, cell in fires.items():
        if not isinstance(cell, list) or len(cell) != 3:
            continue
        for changed, n in zip((True, False, None), cell):
            if isinstance(n, int) and n > 0:
                yield {"at": row.get("at"), "id": mid, "host": row.get("host"), "tier": row.get("tier"),
                       "changed_output": changed, "n": n, **({"synthetic": True} if row.get("synthetic") else {})}


def read_rows(days: int = 30, *, root: Path | str | None = None, today: _dt.date | None = None,
              include_synthetic: bool = True) -> list[dict]:
    """两种行统一展开成 {at, id, host, tier, changed_output, n}；record() 写的行没有 n，按 1 次算。"""
    base = Path(root) if root else fire_root()
    today = today or _dt.date.today()
    rows: list[dict] = []
    for i in range(max(1, int(days))):
        path = base / f"{(today - _dt.timedelta(days=i)).isoformat()}.jsonl"
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                v = json.loads(line)
            except ValueError:
                continue
            if isinstance(v, dict) and (include_synthetic or not v.get("synthetic")):
                rows.extend(_expand(v))
    return rows


# 不走 fire() 的机制：它们每轮做了什么已经写在现成的回执里，从那里数就行，不必再加记录点。
# 返回 None＝这一轮没轮到它；True/False＝轮到了、有没有改变输出。
RECEIPT_POINTS = {
    "query-controller.jsonl": {
        "hook_relevance_judge": lambda r: None if (r.get("relevance_judge") or {}).get("status") != "judged"
        else bool(r["relevance_judge"].get("dropped") or r["relevance_judge"].get("promoted")),
        "search_skip": lambda r: True if (r.get("working_set") or {}).get("decision") == "search_and_let_judge_decide" else None,
        "recall_prompt_scope": lambda r: bool(r["prompt_scope"]) if "prompt_scope" in r else None,
        "recall_one_pass": lambda r: bool(r["one_pass"]) if "one_pass" in r else None,
    },
    "recall-semantic.jsonl": {
        "hook_bare_command": lambda r: bool(r["bare_command"].get("held_back")) if r.get("bare_command") else None,
        "delivery_value": lambda r: bool(r["hook_relevance"]["no_value_ids"]) if "no_value_ids" in (r.get("hook_relevance") or {}) else None,
        "ask_outcome": lambda r: None if not ((r.get("hook_relevance") or {}).get("ask_outcome") or {}).get("enabled")
        else bool(r["hook_relevance"]["ask_outcome"].get("attached_ids") or r["hook_relevance"]["ask_outcome"].get("held_ids")),
    },
}


def receipt_rows(days: int = 30, *, audit: Path | str | None = None, now: _dt.datetime | None = None) -> list[dict]:
    """RECEIPT_POINTS 里各机制的触发，格式同 read_rows。回执会轮转，只数得到还在盘上的那几天。"""
    base = Path(audit) if audit else fire_root().parent
    since = ((now or _dt.datetime.now(_dt.timezone.utc)) - _dt.timedelta(days=days)).astimezone(_dt.timezone.utc).isoformat()
    counts: dict[tuple, dict] = {}
    for name, points in RECEIPT_POINTS.items():
        try:
            fh = (base / name).open(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        with fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or str(row.get("at") or "") < since or row.get("prompt_origin") == "test_probe":
                    continue
                for mid, read in points.items():
                    changed = read(row)
                    if changed is None:
                        continue
                    cell = counts.setdefault((mid, changed), {"id": mid, "host": "receipt", "tier": None, "changed_output": changed, "n": 0})
                    cell["n"] += 1
                    cell["at"] = row["at"]
    return list(counts.values())


def summarize(days: int = 30, *, root: Path | str | None = None, today: _dt.date | None = None,
              registry_ids: list[str] | None = None, extra_rows: list[dict] | None = None) -> dict:
    """近 N 天每项的触发次数（及改变输出的次数、按宿主与按模型档分布）。测试与探针流量不算。

    registry_ids 给出时，另列“这段时间一次都没触发”的登记项：它们等不来自然样本，判断去留要靠主动探针。"""
    rows = read_rows(days, root=root, today=today, include_synthetic=False) + (extra_rows or [])
    per: dict[str, dict] = {}
    total = 0
    for r in rows:
        n = int(r.get("n") or 1)
        total += n
        p = per.setdefault(r["id"], {"fires": 0, "changed": 0, "unchanged": 0, "unknown": 0, "hosts": {}, "tiers": {},
                                     "last_at": None})
        p["fires"] += n
        key = {True: "changed", False: "unchanged"}.get(r.get("changed_output"), "unknown")
        p[key] += n
        h = str(r.get("host") or "unknown")
        p["hosts"][h] = p["hosts"].get(h, 0) + n
        t = p["tiers"].setdefault(str(r.get("tier") or "unknown"), {"fires": 0, "changed": 0, "unchanged": 0, "unknown": 0})
        t["fires"] += n
        t[key] += n
        if not p["last_at"] or str(r.get("at")) > p["last_at"]:
            p["last_at"] = str(r.get("at"))
    out = {"days": int(days), "total": total,
           "by_id": dict(sorted(per.items(), key=lambda kv: -kv[1]["fires"]))}
    if registry_ids is not None:
        out["never_fired"] = sorted(set(registry_ids) - set(per))
        out["note"] = ("never_fired 里的项近期没有自然触发记录：要么还没接触发日志（见报告的接入清单），"
                       "要么本来就很少触发，判断去留需要主动故障探针，不能等自然样本。")
    return out
