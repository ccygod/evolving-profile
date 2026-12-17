"""G5：四档主动动作（影子模式，默认关）。

四档：silent 静默记账 / preload 后台预加载 / brief 断点轻简报（一次 ≤3 条）/ interrupt 强打断（单独开关，默认关）。
每一次决定（包括"决定不说"）都追加一行 JSON 到决策日志；影子模式只记不发（delivered 恒为 false）。

开关：
  EP_PROACTIVE_MODE      off（默认，decide 不做事不写盘）| shadow（只记不发）| live（brief/preload 的结果可交给读路径，目前读路径未接）
  EP_PROACTIVE_INTERRUPT 0（默认）| 1：只有它为 1 且 mode=live，interrupt 档才会真发；否则降级为 brief 并记 downgraded_from
  EP_PROACTIVE_LOG       决策日志路径，默认 ~/.evolving-profile/proactive/decisions.jsonl
  EP_PROACTIVE_COOLDOWN_H 同一 dedupe_key 的重复提示冷却小时数，默认 6

原则 10 登记：
  补的短板：模型无法跨会话自发记起"到点要提醒的事、断掉的进行中任务"，也不会自己克制打扰频率。
  属于"限制它怎么做"的一类（条数上限、冷却、打扰分档）——所以只作影子运行，换模型后要做有无对照，没增益就下线。
  关闭：EP_PROACTIVE_MODE=off。日志为追加文件，关闭后不再写，已写部分保留作评估材料。
评估口径（影子两周）：误打扰率 = 若发送则会被用户忽略/反对的决定占比，由人抽检 decisions.jsonl 中 spoken=true 的行。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta

TIERS = ("silent", "preload", "brief", "interrupt")
BRIEF_CAP = 3
DEFAULT_LOG = "~/.evolving-profile/proactive/decisions.jsonl"


def mode() -> str:
    m = os.environ.get("EP_PROACTIVE_MODE", "off").strip().lower()
    return m if m in ("off", "shadow", "live") else "off"


def interrupt_enabled() -> bool:
    return os.environ.get("EP_PROACTIVE_INTERRUPT", "0").strip().lower() in ("1", "true", "on", "yes")


def log_path() -> str:
    return os.path.expanduser(os.environ.get("EP_PROACTIVE_LOG") or DEFAULT_LOG)


def cooldown() -> timedelta:
    try:
        return timedelta(hours=float(os.environ.get("EP_PROACTIVE_COOLDOWN_H", "6")))
    except ValueError:
        return timedelta(hours=6)


def classify(c: dict, now: datetime) -> tuple[str, str]:
    """单条候选 -> (档位, 理由)。纯规则，不调模型。

    候选字段：kind(intent_due|stale_in_progress|prohibition_at_risk|preload_hint|note)、confidence(0..1)、
    due_reason、overdue_hours、explicit(用户明说的触发)、source_ids、dedupe_key。
    """
    kind, conf = c.get("kind", "note"), float(c.get("confidence", 0.5))
    if kind == "intent_due" and c.get("explicit", True):
        if conf >= 0.8 and c.get("urgent"):
            return "interrupt", "用户明说的时间/条件已到且标记紧急"
        if conf >= 0.6:
            return "brief", "用户明说的触发已满足"
        return "preload", "触发满足但置信度低，只预加载"
    if kind == "stale_in_progress":
        return ("brief", "进行中的事项断点") if conf >= 0.7 else ("preload", "断点置信度一般，只预加载")
    if kind == "prohibition_at_risk":
        return ("brief", "当前动作可能碰到用户禁令") if conf >= 0.7 else ("preload", "可能碰禁令，置信度低")
    if kind == "preload_hint":
        return "preload", "相关记忆提前取好"
    return "silent", "只记账"


def decide(candidates: list[dict], now: datetime, recent: list[dict] | None = None, *, log_file: str | None = None) -> dict:
    """对一批候选逐条定档，并把每个决定（含不说）追加落盘。

    返回 {"mode", "decisions":[...], "brief":[spoken 的 ≤3 条], "deliver": bool}。
    off 模式：不判断不写盘，返回空。shadow：delivered 全为 false。
    recent：近期已发过的决策行（带 dedupe_key、at、spoken），用于冷却。
    """
    m = mode()
    if m == "off":
        return {"mode": "off", "decisions": [], "brief": [], "deliver": False}
    recent = recent or []
    cd = cooldown()
    decisions = []
    for c in candidates:
        tier, reason = classify(c, now)
        downgraded = None
        if tier == "interrupt" and not (interrupt_enabled() and m == "live"):
            downgraded, tier, reason = "interrupt", "brief", reason + "；强打断未开启，降为轻简报"
        key = c.get("dedupe_key")
        if tier in ("brief", "interrupt") and key:
            last = [r for r in recent if r.get("dedupe_key") == key and r.get("spoken")]
            if last and now - _t(max(last, key=lambda r: r["at"])["at"]) < cd:
                tier, reason = "silent", "冷却期内已提示过"
        decisions.append({"tier": tier, "spoken": tier in ("brief", "interrupt"), "reason": reason, "downgraded_from": downgraded,
                          "cand": c})
    # 简报条数上限：按置信度取前 3，其余落盘为"不说"
    spoken = [d for d in decisions if d["tier"] == "brief"]
    spoken.sort(key=lambda d: -float(d["cand"].get("confidence", 0)))
    for d in spoken[BRIEF_CAP:]:
        d.update(tier="silent", spoken=False, reason="简报超出 %d 条上限" % BRIEF_CAP)
    rows = []
    for d in decisions:
        c = d["cand"]
        rows.append({"at": now.isoformat(), "mode": m, "tier": d["tier"], "spoken": d["spoken"],
                     "delivered": bool(d["spoken"] and m == "live"), "reason": d["reason"],
                     "downgraded_from": d["downgraded_from"], "kind": c.get("kind"), "dedupe_key": c.get("dedupe_key"),
                     "confidence": c.get("confidence"), "source_ids": c.get("source_ids") or []})
    append_log(rows, log_file)
    brief = [r for r in rows if r["tier"] in ("brief", "interrupt") and r["delivered"]]
    return {"mode": m, "decisions": rows, "brief": brief, "deliver": bool(brief)}


def _t(s):
    return datetime.fromisoformat(s)


def append_log(rows: list[dict], path: str | None = None) -> None:
    if not rows:
        return
    p = path or log_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")


def read_log(path: str | None = None, limit: int = 500) -> list[dict]:
    p = path or log_path()
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as fh:
        rows = [json.loads(l) for l in fh if l.strip()]
    return rows[-limit:]


def candidates_from_intents(due: list[dict]) -> list[dict]:
    """把 intents.due_intents 的结果转成候选。"""
    out = []
    for d in due:
        out.append({"kind": "intent_due", "confidence": 0.9 if d.get("trigger_kind") == "time" else 0.7, "explicit": True,
                    "urgent": bool(d.get("trigger_deadline")) and (d.get("overdue_hours") or 0) >= 0,
                    "dedupe_key": "intent:" + d["intent_id"], "source_ids": d.get("source_ids") or [],
                    "due_reason": d.get("due_reason"), "overdue_hours": d.get("overdue_hours")})
    return out
