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

try:  # 机制触发计数（只记账）；桥没装到位时照常工作
    from mechanism_fire_bridge import fire as _fire
except ImportError:
    def _fire(*_args, **_kwargs):
        return None

TIERS = ("silent", "preload", "brief", "interrupt")
BRIEF_CAP = 3
DEFAULT_LOG = "~/.evolving-profile/proactive/decisions.jsonl"  # 仅作文档；实际默认路径跟随 EVOLVING_PROFILE_STATE_ROOT


def mode() -> str:
    m = os.environ.get("EP_PROACTIVE_MODE", "off").strip().lower()
    return m if m in ("off", "shadow", "live") else "off"


def interrupt_enabled() -> bool:
    return os.environ.get("EP_PROACTIVE_INTERRUPT", "0").strip().lower() in ("1", "true", "on", "yes")


def log_path() -> str:
    explicit = os.environ.get("EP_PROACTIVE_LOG")
    if explicit:
        return os.path.expanduser(explicit)
    root = os.path.expanduser(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or "~/.evolving-profile")
    return os.path.join(root, "proactive", "decisions.jsonl")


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


def _tier_rows(candidates: list[dict], now: datetime, recent: list[dict], m: str) -> list[dict]:
    """逐条定档 + 冷却 + 简报条数上限，返回决策行（未落盘）。除机制触发计数外无副作用。"""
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
                     "confidence": c.get("confidence"), "source_ids": c.get("source_ids") or [], "_text": c.get("text")})
    if rows:  # shadow 只记账不送达，所以“改变输出”恒为否
        _fire("proactive_four_tier", any(r["delivered"] for r in rows))
    return rows


def decide(candidates: list[dict], now: datetime, recent: list[dict] | None = None, *, log_file: str | None = None) -> dict:
    """对一批候选逐条定档，并把每个决定（含不说）追加落盘（每个候选一行）。

    返回 {"mode", "decisions":[...], "brief":[spoken 的 ≤3 条], "deliver": bool}。
    off 模式：不判断不写盘，返回空。shadow：delivered 全为 false。
    recent：近期已发过的决策行（带 dedupe_key、at、spoken），用于冷却。
    读路径注入时请用 decide_turn（一次调用一行日志，异常不外泄）。
    """
    m = mode()
    if m == "off":
        return {"mode": "off", "decisions": [], "brief": [], "deliver": False}
    rows = _tier_rows(candidates, now, recent or [], m)
    for r in rows:
        r.pop("_text", None)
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


# ------------------------------------------------------------------ 读路径的稳定接口
_NEG = ("不要", "不许", "禁止", "别", "不能", "不得", "严禁", "不准", "千万别", "切勿", "勿")
_TIER_RANK = {"silent": 0, "preload": 1, "brief": 2, "interrupt": 3}


def _bg(s: str) -> set:
    s = "".join((s or "").split())
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _forbidden_phrase(prohibition: str) -> str:
    t = prohibition
    for w in sorted(_NEG, key=len, reverse=True):
        t = t.replace(w, "")
    return t.strip("，。；：、！? ")


def build_candidates(question: str, session: str, due: list[dict] | None, handoff: dict | None, event: str = "prompt") -> list[dict]:
    """把"本轮提问 + 到期意图 + 交接卡摘要"变成候选。纯规则，不调模型。

    - 到期意图：每条一个 intent_due（用户明说的触发）。
    - 断点：只在 session_start / post_compact 时由交接卡的"进行中"条目产生 stale_in_progress（旧格式/原始事件拼的卡置信度降低，只预加载）。
    - 禁令风险：提问里的 2 字片段与某条禁令的被禁行为重合度 >= 0.6 且 >= 3 个片段，且提问本身不含否定词（用户在重申禁令不算）。
    """
    out = candidates_from_intents(due or [])
    for c, d in zip(out, due or []):
        c["text"] = d.get("text")
    card = handoff if isinstance(handoff, dict) and handoff.get("found") else None
    if card:
        weak = bool(card.get("degraded"))
        if event in ("session_start", "post_compact"):
            for p in card.get("progress") or []:
                if str(p).startswith("进行中："):
                    out.append({"kind": "stale_in_progress", "confidence": 0.5 if weak else 0.75, "text": str(p)[4:],
                                "dedupe_key": "stale:%s:%s" % (session, str(p)[4:40]), "source_ids": list(card.get("source_ids") or [])[:3]})
        q = question or ""
        if q and not any(w in q for w in _NEG):
            qb = _bg(q)
            for pr in card.get("prohibitions") or []:
                fb = _bg(_forbidden_phrase(pr))
                if len(fb) < 3:
                    continue
                shared = len(fb & qb)
                ratio = shared / len(fb)
                if shared >= 3 and ratio >= 0.6:
                    out.append({"kind": "prohibition_at_risk", "confidence": round(0.4 + 0.6 * ratio, 2), "text": pr,
                                "dedupe_key": "prohib:%s:%s" % (session, pr[:30]), "source_ids": list(card.get("source_ids") or [])[:3]})
    return out


def _recent_from_log(path: str, tail_bytes: int = 65536) -> list[dict]:
    """读日志尾部，取最近"说过"的 dedupe_key（兼容逐候选行与逐调用行两种格式）。"""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - tail_bytes))
            lines = fh.read().decode("utf-8", "ignore").splitlines()[1 if size > tail_bytes else 0:]
    except OSError:
        return []
    out = []
    for l in lines:
        try:
            r = json.loads(l)
        except ValueError:
            continue
        for c in r.get("cands") or [r]:
            if c.get("spoken") and c.get("dedupe_key"):
                out.append({"dedupe_key": c["dedupe_key"], "at": r["at"], "spoken": True})
    return out


def decide_turn(question: str = "", session: str = "", due: list[dict] | None = None, handoff: dict | None = None, *,
                event: str = "prompt", now: datetime | None = None, log_file: str | None = None) -> dict:
    """读路径注入时的一行调用。输入：本轮提问、会话键（host:session_id）、到期意图（intents.due_for 的返回）、
    交接卡（handoff.handoff_card 的返回）、event（prompt|session_start|post_compact）。

    返回（键固定）：{"tier": silent|preload|brief|interrupt, "reason": str, "mode": off|shadow|live,
                    "delivered": bool, "brief": [{"kind","text","source_ids"}...]（仅 live 且 delivered 才非空）, "n_candidates": int}
    保证：
      off     —— 读一次环境变量即返回，不构造候选、不读文件、不写盘；
      shadow  —— 每次调用恰好追加一行 JSON 日志（含"决定不说"），delivered 恒为 false，brief 恒为空；
      任何异常都被吞掉，返回 tier=silent、reason 以 "error:" 开头，绝不抛出。
    日志路径：EP_PROACTIVE_LOG，否则 <EVOLVING_PROFILE_STATE_ROOT 或 ~/.evolving-profile>/proactive/decisions.jsonl。
    """
    m = mode()
    if m == "off":
        return {"tier": "silent", "reason": "off", "mode": "off", "delivered": False, "brief": [], "n_candidates": 0}
    try:
        now = now or datetime.now().astimezone()
        path = log_file or log_path()
        cands = build_candidates(question, session, due, handoff, event)
        rows = _tier_rows(cands, now, _recent_from_log(path) if cands else [], m)
        top = max(rows, key=lambda r: (_TIER_RANK[r["tier"]], float(r.get("confidence") or 0)), default=None)
        tier = top["tier"] if top else "silent"
        reason = top["reason"] if top else "没有候选，保持静默"
        brief = [{"kind": r["kind"], "text": r.pop("_text", None), "source_ids": r["source_ids"]}
                 for r in rows if r["delivered"]] if m == "live" else []
        for r in rows:
            r.pop("_text", None)
        delivered = bool(brief) and m == "live"
        line = {"at": now.isoformat(), "mode": m, "session": session, "event": event, "tier": tier, "reason": reason,
                "spoken": tier in ("brief", "interrupt"), "delivered": delivered, "n_candidates": len(rows),
                "cands": [{k: r[k] for k in ("kind", "tier", "spoken", "reason", "dedupe_key", "confidence", "downgraded_from")} for r in rows]}
        append_log([line], path)
        return {"tier": tier, "reason": reason, "mode": m, "delivered": delivered, "brief": brief, "n_candidates": len(rows)}
    except Exception as e:  # noqa: BLE001 - 注入路径上不允许因这里失败
        return {"tier": "silent", "reason": "error:" + type(e).__name__, "mode": m, "delivered": False, "brief": [], "n_candidates": 0}
