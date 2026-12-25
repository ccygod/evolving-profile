"""G3：前瞻意图寄存器（"以后要做某事"）。

- 触发条件只记用户明说的：时间点（原话由模型抽，绝对时间由 timeparse 确定性解析）、事件条件（原话+关键词）。
  没说触发条件的记为 trigger=none（不替用户补）。
- 淘汰必须有证据（已完成 / 被用户取消 / 被新意图取代，带来源锚点）；淘汰只改状态并留痕，行不删。
- due_intents(now, context)：到点或条件满足的未淘汰意图；取出会写一条 surfaced 日志。
- 存储：IntentStore 协议。MemoryStore 用于测试和 dry-run；DbStore 对应 ddl/002_forward_intents.sql（未执行）。

调用点（事件侧）：summarize_pending 在会话纪要写出成功后调 after_session（确定性地从六栏的"阻塞与下一步/时间与进行状态"
中带用户原话时间用语的条目抽取；EP_FORWARD_INTENTS_LLM=1 时再走一次模型抽取，经同一模型入口并计入该次纪要预算，默认 0）。
默认存储 FileStore（追加型 jsonl，不建表）；EP_FORWARD_INTENTS_STORE=db 才用 DbStore（需先执行 ddl/002）。
读路径用 due_for(...)：只读、不写日志、有耗时上限、任何异常返回空。

开关：EP_FORWARD_INTENTS（默认 0）。关闭时 extract_and_store/due_intents 直接返回空，不碰存储。
补的短板（原则 10）：模型跨会话不会自发记得"用户说过下周三要做 X"；到点提醒与时间换算不应靠模型心算。
关闭办法：EP_FORWARD_INTENTS=0；数据只追加，关闭后不再抽取/取出，已写入的行保留。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import timeparse  # noqa: E402
try:  # 机制触发计数（只记账）；桥没装到位时照常工作
    from mechanism_fire_bridge import fire as _fire
except ImportError:
    def _fire(*_args, **_kwargs):
        return None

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


def _iso(v):
    return v.isoformat() if isinstance(v, datetime) else v


def _json_default(v):
    if isinstance(v, datetime):
        return v.isoformat()
    raise TypeError(type(v).__name__)


def _dt(v):
    return datetime.fromisoformat(v) if isinstance(v, str) and v else v


_DT_FIELDS = ("created_at", "trigger_at", "status_at")


def store_path() -> str:
    root = os.path.expanduser(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or "~/.evolving-profile")
    return os.path.expanduser(os.environ.get("EP_FORWARD_INTENTS_FILE") or os.path.join(root, "intents", "forward-intents.jsonl"))


class FileStore:
    """不建表的本地存储：追加型 jsonl（insert / retire / surfaced 三种记录），状态靠回放得到。
    行不删除；淘汰必须带证据（由 retire() 保证）；追加时持 flock。读取按 (大小, 修改时间) 缓存。"""

    def __init__(self, path=None):
        self.path = path or store_path()
        self._cache = None  # (sig, rows, log)

    def _append(self, rec):
        import platform_lock as fcntl
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            line = json.dumps(rec, ensure_ascii=False, sort_keys=True, default=_json_default) + "\n"
            fh.write(line)
        self._cache = None
        return len(line.encode("utf-8"))

    def _load(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return {}, []
        sig = (st.st_size, st.st_mtime_ns)
        if self._cache and self._cache[0] == sig:
            return self._cache[1], self._cache[2]
        rows, log = {}, []
        with open(self.path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue  # 半行（并发写到一半）忽略
                op = rec.get("op")
                if op == "insert":
                    r = rec["row"]
                    for f in _DT_FIELDS:
                        r[f] = _dt(r.get(f))
                    rows.setdefault(r["intent_id"], r)
                elif op == "retire" and rec.get("intent_id") in rows:
                    r = rows[rec["intent_id"]]
                    if r["status"] == "open":
                        r.update(status=rec["status"], status_evidence=rec.get("evidence") or [], status_at=_dt(rec.get("at")),
                                 superseded_by=rec.get("superseded_by"))
                log.append(rec)
        self._cache = (sig, rows, log)
        return rows, log

    def insert(self, row):
        rows, _ = self._load()
        before = self._cache
        if row["intent_id"] in rows:
            return False
        n = self._append({"op": "insert", "row": row})
        try:  # 就地更新缓存（仅当期间没有别的进程写入），批量写入不必每条重放整个文件
            st = os.stat(self.path)
            if before and st.st_size == before[0][0] + n:
                rows[row["intent_id"]] = dict(row)
                self._cache = ((st.st_size, st.st_mtime_ns), rows, before[2])
        except OSError:
            pass
        return True

    def get(self, intent_id):
        r = self._load()[0].get(intent_id)
        return dict(r) if r else None

    def open_rows(self):
        return [dict(r) for r in self._load()[0].values() if r["status"] == "open"]

    def all_rows(self):
        return [dict(r) for r in self._load()[0].values()]

    def retire(self, intent_id, status, evidence, at, superseded_by=None, note=None):
        self._append({"op": "retire", "intent_id": intent_id, "status": status, "evidence": list(evidence), "at": at,
                      "superseded_by": superseded_by, "note": note})

    def note_surfaced(self, intent_id, at, note):
        self._append({"op": "surfaced", "intent_id": intent_id, "at": at, "note": note})

    def log(self):
        return self._load()[1]


def default_store():
    if os.environ.get("EP_FORWARD_INTENTS_STORE", "file").strip().lower() == "db":
        import envelope
        return DbStore(envelope.connect())
    return FileStore()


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


# ------------------------------------------------------------------ 事件侧调用点：纪要写出后
_REQ = re.compile(r"请求:\s*(.*?)(?:\n最终回答:|\n产物:|\Z)", re.S)
_SENT = re.compile(r"[^。！？!?；;\n]+")


def _user_quote(text: str, raw: str):
    """在某回合材料的"请求:"（用户原话）里找含有时间用语的那一句；助手回答里的不算。"""
    m = _REQ.search(text or "")
    if not m:
        return None
    for seg in _SENT.findall(m.group(1)):
        if _norm(raw) in _norm(seg):
            return seg.strip()[:200]
    return None


def intents_from_doc(doc: dict, items, ref, *, host="", session_id="", project_key="", extractor="doc-rules-v1") -> dict:
    """六栏纪要 -> 行。只取"下一步/进行中/暂停"条目里带用户原话时间用语（when_raw）的；quote 取自锚点回合的用户请求。
    没有时间用语的计划不当作"用户明说要以后做"，不入库。ref 可为 datetime 或按条目取参照时间的可调用对象。"""
    texts = dict(items)
    rows, rejected = [], []
    for col in ("blockers_next", "timeline"):
        for it in doc.get(col, []):
            if not isinstance(it, dict) or it.get("status", "active") != "active" or not it.get("when_raw"):
                continue
            if col == "blockers_next" and it.get("kind", "next") != "next":
                continue
            if col == "timeline" and it.get("state", "in_progress") not in ("in_progress", "paused"):
                continue
            anchors = [a for a in (it.get("anchors") or []) if a in texts]
            quote = next((q for a in anchors for q in [_user_quote(texts[a], it["when_raw"])] if q), None)
            if not anchors or not quote:
                rejected.append((it.get("id"), "时间用语不在用户原话里"))
                continue
            r = ref(it) if callable(ref) else ref
            built = build_rows({"intents": [{"text": it["text"], "quote": quote, "anchors": anchors,
                                             "trigger": {"kind": "time", "raw": it["when_raw"]}}]}, items, r,
                               host=host, session_id=session_id, project_key=project_key, extractor=extractor)
            rows += built["rows"]
            rejected += [(it.get("id"), why) for _, why in built["rejected"]]
    return {"rows": rows, "rejected": rejected}


def _bigrams(s):
    s = _norm(s)
    return {s[i:i + 2] for i in range(len(s) - 1)}


def match_open_strict(store, about: str, host: str, session_id: str, threshold: float = 0.5):
    """确定性关闭用：只在同一会话的未淘汰意图里找，双字片段 Jaccard >= threshold；拿不准不淘汰。"""
    a = _bigrams(about)
    best, score = None, 0.0
    for r in store.open_rows():
        if r.get("host") != host or r.get("session_id") != session_id:
            continue
        b = _bigrams(r["text"])
        j = len(a & b) / len(a | b) if a | b else 0.0
        if j > score:
            best, score = r, j
    return best if score >= threshold else None


def closures_from_doc(doc: dict, store, host: str, session_id: str, at: datetime) -> int:
    """纪要里已完成/放弃/关闭的条目，若与本会话的未淘汰意图高度重合，则以该条目的锚点为证据淘汰。"""
    n = 0
    for col in ("timeline", "blockers_next"):
        for it in doc.get(col, []):
            if not isinstance(it, dict) or not it.get("anchors"):
                continue
            reason = {"done": "done", "abandoned": "cancelled"}.get(it.get("state")) if col == "timeline" else None
            if it.get("status") == "closed":
                reason = reason or "done"
            if not reason:
                continue
            tgt = match_open_strict(store, it.get("text") or "", host, session_id)
            if tgt and retire(store, tgt["intent_id"], reason, it["anchors"], at, note="doc-closure"):
                n += 1
    return n


def llm_step_enabled() -> bool:
    return os.environ.get("EP_FORWARD_INTENTS_LLM", "0").strip().lower() in ("1", "true", "on", "yes")


def after_session(ctx: dict, store, llm=None, root: str | None = None) -> dict:
    """纪要写出成功后的调用点。ctx 来自 summarize.run_session 的 hook。开关关闭时什么都不做。
    返回 {"inserted","retired","rejected","llm"}；意图抽取失败不影响纪要（调用方已吞异常）。"""
    if not enabled():
        return {"skipped": "disabled"}
    import episode_schema as es
    host, sid = ctx["host"], ctx["session_id"]
    full = os.path.join(root or os.path.expanduser(os.environ.get("EP_SUMMARY_ROOT") or "~/.evolving-profile/summaries"), ctx["rel_path"])
    out = {"inserted": 0, "retired": 0, "rejected": 0, "llm": 0}
    project = (ctx.get("projects") or [""])[0]
    try:
        with open(full, encoding="utf-8") as fh:
            doc = es.load_any(fh.read())
    except OSError:
        doc = None
    if doc and not doc.get("legacy"):
        ref = es.turn_ref(ctx.get("turn_times") or {}, ctx["last_turn_at"])
        built = intents_from_doc(doc, ctx["items"], ref, host=host, session_id=sid, project_key=project)
        out["inserted"] += sum(1 for r in built["rows"] if store.insert(r))
        out["rejected"] += len(built["rejected"])
        out["retired"] += closures_from_doc(doc, store, host, sid, ctx["now"])
    if llm is not None and llm_step_enabled():
        r = extract_and_store(ctx["items"], llm, store, ctx["last_turn_at"], host=host, session_id=sid, project_key=project,
                              extractor="llm-intents-v1")
        out["llm"] = r.get("inserted", 0)
        out["inserted"] += r.get("inserted", 0)
        out["retired"] += r.get("retired", 0)
        _fire("forward_intents_llm_extract", bool(r.get("inserted") or r.get("retired")), host="background")
    _fire("forward_intents", bool(out["inserted"] or out["retired"]), host="background")
    return out


# ------------------------------------------------------------------ 读路径接口（只读）
def due_for(*, session: str | None = None, project: str | None = None, now: datetime | None = None, text: str = "",
            store=None, lead: timedelta = timedelta(0), limit: int = 5, max_ms: int = 200,
            include_other_projects: bool = False) -> list[dict]:
    """给读路径的只读查询：到点（时间触发）或条件命中（事件触发，用 text 与 project 比对）的未淘汰意图。

    session = "host:session_id"（可空）；project = 项目键（可空）。范围：本会话产生的 -> scope "session"；同项目的 ->
    "project"；没有项目键的 -> "unscoped"（宁多勿漏，但标注）；别的项目的默认不返回（include_other_projects=True 才给，scope "other"）。
    不写任何日志（取出后要记账请调 mark_surfaced）；超过 max_ms 毫秒就返回已得结果；任何异常返回 []；EP_FORWARD_INTENTS 关闭返回 []。
    返回元素：{intent_id, text, quote, due_reason(time|event), trigger_kind, trigger_raw, trigger_at(ISO)|None, overdue_hours|None,
    scope, project_key, session_key, source_ids, created_at(ISO)}，按 scope 优先级（session > project > unscoped > other）再按触发时间排序，最多 limit 条。
    """
    if not enabled():
        return []
    import time as _t
    t0 = _t.monotonic()
    try:
        store = store or FileStore()
        now = now or datetime.now(timezone.utc)
        now = now if now.tzinfo else now.replace(tzinfo=timeparse.tz())
        rank = {"session": 0, "project": 1, "unscoped": 2, "other": 3}
        out = []
        ctx = {"text": text, "project": project or ""}
        for r in store.open_rows():
            if (_t.monotonic() - t0) * 1000 > max_ms:
                break
            skey = "%s:%s" % (r.get("host"), r.get("session_id"))
            if session and skey == session:
                scope = "session"
            elif project and r.get("project_key") == project:
                scope = "project"
            elif not r.get("project_key"):
                scope = "unscoped"
            elif include_other_projects:
                scope = "other"
            else:
                continue
            why = None
            if r["trigger_kind"] == "time" and r.get("trigger_at") is not None and r["trigger_at"] <= now + lead:
                why = "time"
            elif r["trigger_kind"] == "event" and _kw_hit(r, ctx):
                why = "event"
            if not why:
                continue
            ta = r.get("trigger_at")
            out.append({"intent_id": r["intent_id"], "text": r["text"], "quote": r.get("quote"), "due_reason": why,
                        "trigger_kind": r["trigger_kind"], "trigger_raw": r.get("trigger_raw"),
                        "trigger_at": _iso(ta), "overdue_hours": round((now - ta).total_seconds() / 3600, 1) if why == "time" and ta else None,
                        "scope": scope, "project_key": r.get("project_key") or "", "session_key": skey,
                        "source_ids": list(r.get("source_ids") or []), "created_at": _iso(r.get("created_at"))})
        out.sort(key=lambda d: (rank[d["scope"]], d["trigger_at"] or "", d["intent_id"]))
        return out[:max(0, limit)]
    except Exception:  # noqa: BLE001 - 读路径不能因这里失败
        return []


def mark_surfaced(intent_ids, now: datetime, note: str = "", store=None) -> int:
    """读路径真的把某些意图给出去之后记账（可选）。"""
    if not enabled():
        return 0
    try:
        store = store or FileStore()
        for i in intent_ids:
            store.note_surfaced(i, now, note)
        return len(list(intent_ids))
    except Exception:  # noqa: BLE001
        return 0
