"""机制退役：状态、生效、撤销、变更记录。判定（该不该退）在 lib/mechanism_ablation.py，这里只管执行。

生效方式：<状态根>/mechanisms/retired.json 记着“哪个机制、对哪几个模型档、把哪个开关设成什么”。钩子每轮开头
调 apply()，本轮模型属于这些档时用 setdefault 把开关设上——你在宿主环境或 switches.env 里明确写过的值永远优先。
只改当前进程的环境，不写任何配置文件；删掉那一条（restore）就完全恢复。

与 dormant.json（规则日落，没有读取方）分开放：那里的“休眠”不分档，混在一起会让退役误伤中、弱档。

硬规则（写在代码里，不靠登记表自觉）：
  wall（承重墙）与 fuse（保险丝）永不退役，手动命令也不行；
  自动退役只收 class=crutch、kind=model_workaround、且登记表 ablation.auto_retire=true 的机制，只对 strong 档。

开关：EP_MECHANISM_RETIRE=0   已退役的全部立即不生效（总回退）
      EP_MECHANISM_AUTO_RETIRE=0  不再自动退役，只给建议（见 mechanism_ablation）
"""
from __future__ import annotations

import datetime as _dt
import json
import os
from pathlib import Path
from typing import Any, Callable

from . import state_json as _state_json

ENV_APPLY = "EP_MECHANISM_RETIRE"
SCHEMA = "ep.mechanism_retire.v1"
AUTO_TIERS = ("strong",)
_OFF = {"0", "off", "false", "no"}


def apply_enabled(env=None) -> bool:
    return str((os.environ if env is None else env).get(ENV_APPLY, "1")).strip().lower() not in _OFF


def state_dir(root: Path | str | None = None) -> Path:
    base = Path(root) if root else Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
    return base / "mechanisms"


def load(root=None, *, for_update: bool = False) -> dict:
    data = (_state_json.read_for_update if for_update else _state_json.read)(state_dir(root) / "retired.json", {})
    items = data.get("retired") if isinstance(data, dict) else None
    return {k: v for k, v in items.items() if isinstance(v, dict)} if isinstance(items, dict) else {}


def _save(items: dict, root=None) -> None:
    path = state_dir(root) / "retired.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"schema": SCHEMA, "retired": items}, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _log(root, **row) -> dict:
    row = {"at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"), **row}
    path = state_dir(root) / "changes.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def changes(root=None, limit: int = 200) -> list[dict]:
    try:
        lines = (state_dir(root) / "changes.jsonl").read_text(encoding="utf-8").splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def apply(model: str | Callable[[], str] | None, *, env=None, root=None) -> list[str]:
    """本轮该关的机制设上关闭值，返回真正生效的机制。没有退役项时只多一次“文件不存在”的检查。"""
    env = os.environ if env is None else env
    if not apply_enabled(env):
        return []
    items = load(root)
    if not items:
        return []
    from .model_tiers import tier_for
    verdict = tier_for(model() if callable(model) else model)
    if verdict.get("layer") == "default":
        return []  # 没认出模型：按没退役处理
    done = []
    for mid, row in items.items():
        if verdict["tier"] not in (row.get("tiers") or []):
            continue
        switches = {str(k): str(v) for k, v in (row.get("env") or {}).items()}
        if switches and all(env.setdefault(k, v) == v for k, v in switches.items()):
            done.append(mid)
    return done


def off_env(mech: dict) -> dict:
    return dict((mech.get("ablation") or {}).get("off") or {})


def refusal(mech: dict | None, *, auto: bool) -> str | None:
    """不能退役的原因；可以返回 None。"""
    if not mech:
        return "登记表里没有这个机制"
    if mech.get("class") != "crutch":
        return f"{mech.get('class')} 类永不退役"
    if not off_env(mech):
        return "没有可按进程关闭的开关（登记表 ablation.off 为空），不能走退役"
    if auto and mech.get("kind") != "model_workaround":
        return f"kind={mech.get('kind')}：对比评测看不到它挡住的代价，只给建议"
    if auto and not (mech.get("ablation") or {}).get("auto_retire"):
        return "登记表没有允许自动退役"
    return None


def retire(mech: dict, *, reason: str, evidence: dict | None = None, auto: bool = False, tiers=AUTO_TIERS, root=None,
           today: _dt.date | None = None) -> dict:
    why = refusal(mech, auto=auto)
    if why:
        raise ValueError(f"{(mech or {}).get('id')}: {why}")
    items = load(root, for_update=True)
    row = {"tiers": list(AUTO_TIERS if auto else tiers), "env": off_env(mech), "since": (today or _dt.date.today()).isoformat(),
           "at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"), "by": "auto" if auto else "manual",
           "reason": reason, "evidence": evidence or {}}
    items[mech["id"]] = row
    _save(items, root)
    _log(root, action="retire", id=mech["id"], **{k: row[k] for k in ("tiers", "env", "by", "reason", "evidence")},
         undo=f"ep mechanisms restore {mech['id']}")
    return row


def restore(mechanism_id: str, *, reason: str, by: str = "manual", evidence: dict | None = None, root=None) -> bool:
    items = load(root, for_update=True)
    row = items.pop(mechanism_id, None)
    if row is None:
        return False
    _save(items, root)
    _log(root, action="restore", id=mechanism_id, by=by, reason=reason, evidence=evidence or {}, retired_since=row.get("since"))
    return True


def last_change(mechanism_id: str, action: str, root=None) -> dict | None:
    return next((r for r in reversed(changes(root)) if r.get("id") == mechanism_id and r.get("action") == action), None)


def view(root=None) -> list[dict[str, Any]]:
    return [{"id": k, **{f: v.get(f) for f in ("tiers", "since", "by", "reason")}} for k, v in sorted(load(root).items())]
