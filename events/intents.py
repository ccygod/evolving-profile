"""G3：前瞻意图寄存器（"以后要做某事"）。

- 触发条件只记用户明说的：时间点（原话由模型抽，绝对时间由 timeparse 确定性解析）、事件条件（原话+关键词）。
  没说触发条件的记为 trigger=none（不替用户补）。
- 淘汰必须有证据（已完成 / 被用户取消 / 被新意图取代，带来源锚点）；淘汰只改状态并留痕，行不删。
- due_intents(now, context)：到点或条件满足的未淘汰意图；取出会写一条 surfaced 日志。
- 存储：IntentStore 协议。MemoryStore 用于测试和 dry-run；DbStore 对应 ddl/002_forward_intents.sql（未执行）。

开关：EP_FORWARD_INTENTS（默认 0）。关闭时 extract_and_store/due_intents 直接返回空，不碰存储。
补的短板（原则 10）：模型跨会话不会自发记得"用户说过下周三要做 X"；到点提醒与时间换算不应靠模型心算。
关闭办法：EP_FORWARD_INTENTS=0；数据只追加，关闭后不再抽取/取出，已写入的行保留。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import timeparse  # noqa: E402

STATUSES = ("open", "done", "cancelled", "superseded")


def enabled() -> bool:
    return os.environ.get("EP_FORWARD_INTENTS", "0").strip().lower() in ("1", "true", "on", "yes")


def _id(text: str, quote: str, anchors) -> str:
    return "fi-" + hashlib.sha1(json.dumps([text, quote, sorted(anchors)], ensure_ascii=False).encode()).hexdigest()[:12]


# ------------------------------------------------------------------ 存储
class MemoryStore:
    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.log: list[dict] = []

    def insert(self, row):
        if row["intent_id"] in self.rows:
            return False
        self.rows[row["intent_id"]] = dict(row)
        self.log.append({"intent_id": row["intent_id"], "at": row["created_at"], "action": "created", "evidence": row["source_ids"]})
        return True

    def get(self, intent_id):
        return self.rows.get(intent_id)

    def open_rows(self):
        return [dict(r) for r in self.rows.values() if r["status"] == "open"]

    def all_rows(self):
        return [dict(r) for r in self.rows.values()]

    def retire(self, intent_id, status, evidence, at, superseded_by=None, note=None):
        r = self.rows[intent_id]
        r.update(status=status, status_evidence=list(evidence), status_at=at)
        if superseded_by:
            r["superseded_by"] = superseded_by
        self.log.append({"intent_id": intent_id, "at": at, "action": status, "evidence": list(evidence), "note": note})

    def note_surfaced(self, intent_id, at, note):
        self.log.append({"intent_id": intent_id, "at": at, "action": "surfaced", "note": note})


class DbStore:
    """对 ddl/002 的薄封装（cursor 由调用方给；本模块不建连接，也不在测试里运行）。"""

    COLS = ("intent_id", "created_at", "host", "session_id", "source_ids", "project_key", "text", "quote", "trigger_kind",
            "trigger_raw", "trigger_at", "trigger_precision", "trigger_deadline", "trigger_keywords", "status",
            "status_evidence", "status_at", "superseded_by", "extractor")

    def __init__(self, conn):
        self.conn = conn

    def insert(self, row):
        cur = self.conn.cursor()
        cols = [c for c in self.COLS if c in row]
        cur.execute("INSERT INTO ep_events.forward_intents (%s) VALUES (%s) ON CONFLICT (intent_id) DO NOTHING" % (
            ", ".join(cols), ", ".join(["%s"] * len(cols))), [row[c] for c in cols])
        ok = cur.rowcount == 1
        if ok:
            cur.execute("INSERT INTO ep_events.forward_intent_log (intent_id, at, action, evidence) VALUES (%s,%s,'created',%s)",
                        (row["intent_id"], row["created_at"], row["source_ids"]))
        self.conn.commit()
        return ok

    def _rows(self, where):
        cur = self.conn.cursor()
        cur.execute("SELECT %s FROM ep_events.forward_intents %s" % (", ".join(self.COLS), where))
        return [dict(zip(self.COLS, r)) for r in cur.fetchall()]

    def get(self, intent_id):
        rows = [r for r in self._rows("WHERE intent_id = '%s'" % intent_id.replace("'", ""))]
        return rows[0] if rows else None

    def open_rows(self):
        return self._rows("WHERE status = 'open'")

    def all_rows(self):
        return self._rows("")

    def retire(self, intent_id, status, evidence, at, superseded_by=None, note=None):
        cur = self.conn.cursor()
        cur.execute("UPDATE ep_events.forward_intents SET status=%s, status_evidence=%s, status_at=%s, superseded_by=%s "
                    "WHERE intent_id=%s", (status, list(evidence), at, superseded_by, intent_id))
        cur.execute("INSERT INTO ep_events.forward_intent_log (intent_id, at, action, evidence, note) VALUES (%s,%s,%s,%s,%s)",
                    (intent_id, at, status, list(evidence), note))
        self.conn.commit()

    def note_surfaced(self, intent_id, at, note):
        cur = self.conn.cursor()
        cur.execute("INSERT INTO ep_events.forward_intent_log (intent_id, at, action, note) VALUES (%s,%s,'surfaced',%s)",
                    (intent_id, at, note))
        self.conn.commit()


# ------------------------------------------------------------------ 抽取（模型）+ 确定性后处理
def _norm(s: str) -> str:
    return "".join((s or "").split())


def build_rows(obj, items, ref: datetime, *, host="", session_id="", project_key="", extractor="") -> dict:
    """把模型输出（intents/closures）变成可入库的行。items=[(anchor, 原始文本)]，用来校验原话与锚点。

    拒收：原话不是材料原文片段（不是用户明说）、锚点不在材料内、事件触发没有关键词。
    时间触发：raw 必须出现在 quote 里；绝对时间由 timeparse 解析，解析不了则退成 trigger none 并保留原话。
    返回 {rows, closures, rejected:[(item, why)]}。
    """
    texts = {a: t for a, t in items}
    alltext = _norm("\n".join(texts.values()))
    rows, closures, rejected = [], [], []
    if not isinstance(obj, dict):
        return {"rows": rows, "closures": closures, "rejected": [(obj, "输出不是 JSON 对象")]}
    for it in obj.get("intents") or []:
        try:
            text, quote = (it.get("text") or "").strip(), (it.get("quote") or "").strip()
            anchors = [a.strip("[]") for a in (it.get("anchors") or [])]
            if not text or not quote or not anchors:
                raise ValueError("缺 text/quote/anchors")
            if any(a not in texts for a in anchors):
                raise ValueError("锚点不在材料内")
            if _norm(quote) not in _norm("\n".join(texts[a] for a in anchors)) and _norm(quote) not in alltext:
                raise ValueError("原话不在材料内（不是用户明说）")
            trig = it.get("trigger") or None
            kind, raw, at, prec, dl, kws = "none", None, None, None, False, None
            if trig and trig.get("kind") == "time":
                raw = (trig.get("raw") or "").strip()
                if not raw or _norm(raw) not in _norm(quote):
                    raise ValueError("时间用语不在原话里")
                r = timeparse.resolve_phrase(raw, ref)
                if r:
                    kind, at, prec, dl = "time", datetime.fromisoformat(r["abs"]), r["precision"], r["deadline"]
                # 解析不了：保留 none + 原话，不心算
            elif trig and trig.get("kind") == "event":
                kws = [k.strip() for k in (trig.get("keywords") or []) if k and k.strip()]
                raw = (trig.get("condition") or "").strip()
                if not kws or not raw:
                    raise ValueError("事件触发缺条件/关键词")
                kind = "event"
            rows.append({"intent_id": _id(text, quote, anchors), "created_at": ref, "host": host, "session_id": session_id,
                         "source_ids": anchors, "project_key": project_key, "text": text, "quote": quote,
                         "trigger_kind": kind, "trigger_raw": raw, "trigger_at": at, "trigger_precision": prec,
                         "trigger_deadline": dl, "trigger_keywords": kws, "status": "open", "extractor": extractor})
        except ValueError as e:
            rejected.append((it, str(e)))
    for c in obj.get("closures") or []:
        anchors = [a.strip("[]") for a in (c.get("anchors") or [])]
        if c.get("reason") in ("done", "cancelled") and anchors and all(a in texts for a in anchors) and c.get("about"):
            closures.append({"about": c["about"], "reason": c["reason"], "anchors": anchors, "quote": c.get("quote", "")})
        else:
            rejected.append((c, "closure 缺证据或原因非法"))
    return {"rows": rows, "closures": closures, "rejected": rejected}


def extract_and_store(items, llm, store, ref: datetime, **meta) -> dict:
    """调模型一次抽取并入库。开关关闭直接返回（不调模型）。llm(system, user) -> str，注入。"""
    if not enabled():
        return {"skipped": "disabled"}
    from episode_six import parse_json_text, read_prompt
    user = "材料：\n\n" + "\n\n".join("### %s\n%s" % (a, t) for a, t in items)
    obj = parse_json_text(llm(read_prompt("intents"), user))
    built = build_rows(obj, items, ref, **meta)
    inserted = sum(1 for r in built["rows"] if store.insert(r))
    retired = 0
    for c in built["closures"]:
        tgt = match_open(store, c["about"])
        if tgt:
            retire(store, tgt["intent_id"], c["reason"], c["anchors"], ref)
            retired += 1
    return {"inserted": inserted, "retired": retired, "rejected": len(built["rejected"]), "closures": len(built["closures"])}


def match_open(store, about: str):
    """closure 指向哪条未淘汰意图：关键词重合度最高者（要求至少共享 2 个字符的片段），拿不准不淘汰。"""
    a = _norm(about)
    best, score = None, 0
    for r in store.open_rows():
        t = _norm(r["text"])
        s = sum(1 for i in range(len(a) - 1) if a[i:i + 2] in t)
        if s > score:
            best, score = r, s
    return best if score >= 2 else None


# ------------------------------------------------------------------ 淘汰与查询
def retire(store, intent_id: str, status: str, evidence, at: datetime, superseded_by: str | None = None, note: str | None = None):
    if status not in ("done", "cancelled", "superseded"):
        raise ValueError("非法淘汰状态")
    if not evidence:
        raise ValueError("淘汰必须带证据锚点")
    row = store.get(intent_id)
    if row is None:
        raise KeyError(intent_id)
    if row["status"] != "open":
        return False
    store.retire(intent_id, status, evidence, at, superseded_by, note)
    return True


def supersede(store, old_id: str, new_row: dict, evidence, at):
    """新意图取代旧意图：先入新行，再以新行的锚点为证据淘汰旧行。"""
    store.insert(new_row)
    return retire(store, old_id, "superseded", evidence or new_row["source_ids"], at, superseded_by=new_row["intent_id"])


def _kw_hit(row, context: dict):
    hay = _norm(" ".join([str(context.get("text") or "")] + [str(e) for e in context.get("events") or []] +
                         [str(context.get("project") or "")]))
    kws = row.get("trigger_keywords") or []
    return bool(kws) and all(_norm(k) in hay for k in kws)


def due_intents(now: datetime, context: dict | None = None, store=None, lead: timedelta = timedelta(0),
                record: bool = True) -> list[dict]:
    """取出到点或条件满足的未淘汰意图。

    时间触发：trigger_at <= now + lead。事件触发：context 里 text/events/project 同时包含全部关键词。
    不会自动淘汰（逾期未做的意图仍然留着，状态靠证据改）；每次取出写 surfaced 日志。
    """
    if not enabled() or store is None:
        return []
    context = context or {}
    now = now if now.tzinfo else now.replace(tzinfo=timeparse.tz())
    out = []
    for r in store.open_rows():
        why = None
        if r["trigger_kind"] == "time" and r.get("trigger_at") is not None and r["trigger_at"] <= now + lead:
            why = "time"
        elif r["trigger_kind"] == "event" and _kw_hit(r, context):
            why = "event"
        if why:
            d = dict(r)
            d["due_reason"] = why
            d["overdue_hours"] = round((now - r["trigger_at"]).total_seconds() / 3600, 1) if why == "time" else None
            out.append(d)
            if record:
                store.note_surfaced(r["intent_id"], now, why)
    out.sort(key=lambda x: (x.get("trigger_at") or now, x["intent_id"]))
    return out
