"""机制与常驻规则的触发日志（J10 的前提：先知道谁真的起过作用，才谈得上“有它/没它”的分歧区）。

每当一条登记在册的机制或常驻规则在某一轮“实际起了作用”（被注入、被命中、拦了什么）时追加一行：
  {"at": 时间, "id": 机制或规则标识, "host": 宿主, "changed_output": true/false/null, "detail": {...小字典}}
changed_output 拿不到就记 null（未知）。只记录，不改任何行为。

文件：<状态根>/audit/mechanism-fires/YYYY-MM-DD.jsonl（按本地日期滚动，只追加）；
保留由 scripts/ep-trace-lifecycle.py 的 mechanism_fires 段管理（默认 90 天后压缩归档，不删除）。

开关：环境变量 EVOLVING_PROFILE_MECHANISM_FIRE_LOG，默认开；设 0 / off / false 关闭。
钩子内调用：纯本地、无网络、无模型；任何异常都吞掉，绝不影响调用方。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
from pathlib import Path
from typing import Any

SWITCH_ENV = "EVOLVING_PROFILE_MECHANISM_FIRE_LOG"
ROOT_ENV = "EVOLVING_PROFILE_MECHANISM_FIRE_ROOT"
SCHEMA = "ep.mechanism_fire.v1"
_MAX_DETAIL_CHARS = 400


def enabled(environ=None) -> bool:
    value = str((os.environ if environ is None else environ).get(SWITCH_ENV, "1")).strip().lower()
    return value not in ("0", "off", "false", "no")


def fire_root() -> Path:
    explicit = os.environ.get(ROOT_ENV)
    if explicit:
        return Path(os.path.expanduser(explicit))
    base = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or (Path.home() / ".evolving-profile"))
    return base / "audit" / "mechanism-fires"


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
        if not mechanism_id or not enabled():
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
    except Exception:  # noqa: BLE001  日志失败绝不影响调用方
        return False


def read_rows(days: int = 30, *, root: Path | str | None = None, today: _dt.date | None = None) -> list[dict]:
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
            if isinstance(v, dict) and v.get("id"):
                rows.append(v)
    return rows


def summarize(days: int = 30, *, root: Path | str | None = None, today: _dt.date | None = None,
              registry_ids: list[str] | None = None) -> dict:
    """近 N 天每项的触发次数（及改变输出的次数、按宿主分布）。

    registry_ids 给出时，另列“这段时间一次都没触发”的登记项：它们等不来自然样本，判断去留要靠主动探针。"""
    rows = read_rows(days, root=root, today=today)
    per: dict[str, dict] = {}
    for r in rows:
        p = per.setdefault(r["id"], {"fires": 0, "changed": 0, "unchanged": 0, "unknown": 0, "hosts": {}, "last_at": None})
        p["fires"] += 1
        key = {True: "changed", False: "unchanged"}.get(r.get("changed_output"), "unknown")
        p[key] += 1
        h = str(r.get("host") or "unknown")
        p["hosts"][h] = p["hosts"].get(h, 0) + 1
        if not p["last_at"] or str(r.get("at")) > p["last_at"]:
            p["last_at"] = str(r.get("at"))
    out = {"days": int(days), "total": len(rows),
           "by_id": dict(sorted(per.items(), key=lambda kv: -kv[1]["fires"]))}
    if registry_ids is not None:
        out["never_fired"] = sorted(set(registry_ids) - set(per))
        out["note"] = ("never_fired 里的项近期没有自然触发记录：要么还没接触发日志（见报告的接入清单），"
                       "要么本来就很少触发，判断去留需要主动故障探针，不能等自然样本。")
    return out
