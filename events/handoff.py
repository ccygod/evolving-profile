"""G6：从六栏纪要确定性生成结构化交接卡（不调模型），供 C5 在上下文压缩后重新注入。

接口：
  build_card(doc, max_chars=None) -> dict      纯函数
  render_card(card) -> str                      注入用的短文本
  handoff_card(session_id, ...) -> dict         按会话 id 找纪要并生成；找不到返回 found=False
命令行：python handoff.py --session <host:id | id 前缀> [--format json|text] [--max-chars N]

卡片字段（约定，读路径按这些键取）：
  found, session_key, source("episode_v1"|"legacy"), degraded(bool, 旧格式降级)
  goal            [str]  当前目标（意图不变量里 kind=goal 且 active）
  prohibitions    [str]  不许做的事（kind=prohibition 且 active；永远优先保留，不被长度上限截掉）
  decisions       [str]  已做决定（含理由，最近更新优先）
  progress        [str]  进行到哪（timeline 中 in_progress 优先，其后最近完成的）
  next_steps      [str]  下一步（blockers_next.kind=next 且 active）与阻塞
  rejected        [str]  已否决的路（短）
  source_ids      [str]  关键来源 id（各条目锚点去重，按出现顺序）
  chars, truncated
长度上限：参数 max_chars，缺省取环境变量 EP_HANDOFF_MAX_CHARS，再缺省 1200。禁令不截断。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import episode_schema as es  # noqa: E402

DEFAULT_MAX_CHARS = 1200
SUMMARY_ROOT = os.path.expanduser(os.environ.get("EP_SUMMARY_ROOT") or "~/.evolving-profile/summaries")


def max_chars_default() -> int:
    try:
        return max(200, int(os.environ.get("EP_HANDOFF_MAX_CHARS", DEFAULT_MAX_CHARS)))
    except ValueError:
        return DEFAULT_MAX_CHARS


def _active(items):
    return [it for it in items if it.get("status", "active") == "active"]


def _line(it: dict, with_reason=False) -> str:
    t = (it.get("text") or "").strip()
    if with_reason and it.get("reason"):
        t += "（%s）" % it["reason"]
    if it.get("when_abs"):
        t += "（%s）" % it["when_abs"][:16].replace("T", " ")
    return t


def _by_recent(items):
    return sorted(items, key=lambda x: x.get("updated_at") or "", reverse=True)


def build_card(doc: dict, max_chars: int | None = None) -> dict:
    cap = max_chars or max_chars_default()
    legacy = bool(doc.get("legacy"))
    inv = _active(doc.get("intent_invariants", []))
    card = {
        "found": True, "source": "legacy" if legacy else "episode_v1", "degraded": legacy,
        "goal": [_line(i) for i in inv if i.get("kind", "goal") == "goal"],
        "prohibitions": [_line(i) for i in inv if i.get("kind") == "prohibition"],
        "decisions": [_line(i, True) for i in _by_recent(_active(doc.get("decisions", [])))],
        "progress": [], "next_steps": [], "rejected": [_line(i) for i in _by_recent(_active(doc.get("rejected_paths", [])))],
        "source_ids": [],
    }
    tl = doc.get("timeline", [])
    prog = [i for i in tl if i.get("state") == "in_progress" and i.get("status", "active") == "active"]
    done = [i for i in tl if i.get("state") != "in_progress"]
    card["progress"] = [("进行中：" + _line(i)) for i in _by_recent(prog)] + \
                       [("%s：%s" % ({"done": "已完成", "paused": "暂停", "abandoned": "放弃"}.get(i.get("state"), "已记"), _line(i)))
                        for i in (done[-3:] if legacy else _by_recent(done)[:3])]
    bn = _active(doc.get("blockers_next", []))
    card["next_steps"] = [("阻塞：" if i.get("kind") == "blocker" else "") + _line(i) for i in _by_recent(bn)]
    if legacy and doc.get("legacy_points"):
        # 旧格式没有分栏：不猜哪条是决定，只给最后几条要点当"进行到哪"的线索，并明说降级
        card["progress"] += ["（旧格式纪要，未分栏）" + p["text"] for p in doc["legacy_points"][-3:]]
    seen, ids = set(), []
    for col in ("intent_invariants", "decisions", "blockers_next", "timeline", "rejected_paths"):
        for it in _by_recent(_active(doc.get(col, []))):
            for a in es.item_anchors(it):
                if a not in seen:
                    seen.add(a)
                    ids.append(a)
    for it in doc.get("evidence_anchors", []):
        a = es.norm_anchor(it.get("anchor"))
        if a and a not in seen:
            seen.add(a)
            ids.append(a)
    card["source_ids"] = ids
    return _fit(card, cap)


_ORDER = ("goal", "prohibitions", "next_steps", "progress", "decisions", "rejected", "source_ids")
_DROP_FIRST = ("rejected", "decisions", "progress", "next_steps", "source_ids", "goal")  # 先砍的在前；禁令不砍


def _size(card):
    return len(render_card(card))


def _fit(card, cap):
    card["truncated"] = False
    while _size(card) > cap:
        for key in _DROP_FIRST:
            if len(card[key]) > (1 if key in ("goal", "next_steps", "progress") else 0):
                card[key] = card[key][:-1]
                card["truncated"] = True
                break
        else:
            break  # 只剩禁令与各栏第 1 条：不再砍，宁可略超
    card["chars"] = _size(card)
    return card


def render_card(card: dict) -> str:
    if not card.get("found"):
        return ""
    note = "（无纪要，由原始事件确定性拼出，信息有限）" if card.get("source") == "raw_events" else "（旧格式，信息有限）" if card.get("degraded") else ""
    lines = ["【交接卡】" + note]
    sect = (("当前目标", "goal"), ("不许做", "prohibitions"), ("已做决定", "decisions"), ("进行到哪", "progress"),
            ("下一步", "next_steps"), ("已否决", "rejected"))
    for title, key in sect:
        for v in card.get(key, []):
            lines.append("%s：%s" % (title, v))
    if card.get("source_ids"):
        lines.append("来源：" + " ".join("[%s]" % a for a in card["source_ids"]))
    return "\n".join(lines)


# ------------------------------------------------------------------ 按会话 id 取纪要
def _db_path_lookup(session_id: str) -> str | None:
    """用 summaries 表里的路径定位（按 key 取，不扫目录）。连库失败或没有行时返回 None，由调用方退回扫描。"""
    try:
        import summarize as sm
        conn = sm._open_readonly()
    except Exception:  # noqa: BLE001 - 读路径不能因库不可用而失败
        return None
    try:
        want = session_id.split(":", 1)[-1]
        cur = conn.cursor()
        cur.execute("SELECT path FROM ep_events.summaries WHERE level = 'session' AND (key = %s OR key = split_part(key, ':', 1) || ':' || %s "
                    "OR split_part(key, ':', 2) LIKE %s || '%%') AND status <> 'rejected' ORDER BY (key = %s) DESC, generated_at DESC LIMIT 1",
                    (session_id, want, want, session_id))
        row = cur.fetchone()
        return row[0] if row else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            conn.rollback()
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def find_summary_file(session_id: str, root: str | None = None, path_lookup=None) -> str | None:
    """先按 summaries 表的路径定位；用默认根目录时才连库（给了 root 的调用方如测试不连库），
    库里没有再退回线性扫描。path_lookup(session_id) 可注入（返回相对 root 的路径）。"""
    use_default_root = root is None
    root = root or SUMMARY_ROOT
    lookup = path_lookup if path_lookup is not None else (_db_path_lookup if use_default_root else None)
    if lookup is not None:
        rel = lookup(session_id)
        if rel:
            full = rel if os.path.isabs(rel) else os.path.join(root, rel)
            if os.path.isfile(full):
                return full
    base = os.path.join(root, "session")
    if not os.path.isdir(base):
        return None
    want = session_id.split(":", 1)[-1]
    hits = []
    for d, _dirs, files in os.walk(base):
        for f in files:
            if not f.endswith(".md"):
                continue
            p = os.path.join(d, f)
            try:
                with open(p, encoding="utf-8") as fh:
                    head = fh.read(600)
            except OSError:
                continue
            key = next((l[5:].strip() for l in head.splitlines() if l.startswith("key: ")), "")
            if key == session_id or key.split(":", 1)[-1] == want or key.split(":", 1)[-1].startswith(want):
                hits.append((p, key))
    if not hits:
        return None
    exact = [h for h in hits if h[1] == session_id or h[1].split(":", 1)[-1] == want]
    return (exact or hits)[0][0]


# ------------------------------------------------------------------ 没有纪要时：从原始事件确定性拼最小交接卡（不调模型）
RAW_WINDOW = 60          # 最多取最近多少条相关事件
RAW_BODY_CHARS = 400     # 每条正文最多取多少字符
RAW_DEADLINE_S = 1.5     # 整个回退路径的耗时上限（连接、查询都受限）
_NEG_CUE = re.compile(r"(?:不要|不许|禁止|严禁|不准|不得|不能|千万别|切勿|(?<![区特分告离辨差类派])别(?![人的处样家名想说扭墅致])|\bdon'?t\b|\bdo not\b|\bnever\b)", re.I)
_NEXT_CUE = re.compile(r"(?:接下来|然后再|之后(?:要|再)|还要|还得|待办|\bTODO\b|记得|别忘了|回头)", re.I)
_CLAUSE_END = "。！？!?\n；;"


def _clip(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def _clauses(text: str, cue):
    out, buf = [], ""
    for ch in text + "\n":
        if ch in _CLAUSE_END:
            if buf.strip() and cue.search(buf):
                out.append(_clip(buf.strip(), 80))
            buf = ""
        else:
            buf += ch
    return out


def build_raw_card(events: list[dict], key: str, max_chars: int | None = None) -> dict:
    """events：按时间正序的 [{event_id, event_type, body, at}]（user_message / assistant_final / turn_end / turn_abort）。
    只做规则：最近的用户目标、没答完/被中断的请求与"接下来…"类话、用户明说的禁令（出现过就记，最近的优先，至多 8 条）。"""
    users = [(i, e) for i, e in enumerate(events) if e.get("event_type") == "user_message" and (e.get("body") or "").strip()]
    card = {"found": True, "source": "raw_events", "degraded": True, "session_key": key, "goal": [], "prohibitions": [],
            "decisions": [], "progress": [], "next_steps": [], "rejected": [], "source_ids": []}
    if not users:
        return _fit(card, max_chars or max_chars_default())
    ids = []
    last = next(((i, e) for i, e in reversed(users) if len((e["body"] or "").strip()) >= 8), users[-1])
    card["goal"].append(_clip(last[1]["body"], 120))
    ids.append(last[1].get("event_id"))
    if len(users) > 3 and users[0][1] is not last[1]:
        card["goal"].append("起始请求：" + _clip(users[0][1]["body"], 80))
    seen = set()
    for _, e in reversed(users):
        for c in _clauses(e["body"] or "", _NEG_CUE):
            if c not in seen and len(card["prohibitions"]) < 8:
                seen.add(c)
                card["prohibitions"].append(c)
                ids.append(e.get("event_id"))
    li = users[-1][0]
    tail = events[li + 1:]
    answered = any(e.get("event_type") in ("assistant_final", "turn_end") for e in tail)
    aborted = any(e.get("event_type") == "turn_abort" for e in tail)
    if aborted:
        card["next_steps"].append("上一回合被中断：" + _clip(users[-1][1]["body"], 80))
    elif not answered:
        card["next_steps"].append("最近一条请求还没有得到回答：" + _clip(users[-1][1]["body"], 80))
    for _, e in reversed(users[-10:]):
        for c in _clauses(e["body"] or "", _NEXT_CUE):
            if len(card["next_steps"]) < 4 and c not in card["next_steps"]:
                card["next_steps"].append(c)
    at = events[-1].get("at")
    card["progress"].append("共 %d 条用户请求；最近活动 %s" % (len(users), str(at)[:16].replace("T", " ") if at else "时间未知"))
    for _, e in list(reversed(users[:-1]))[:2]:
        card["progress"].append("较早请求：" + _clip(e["body"], 60))
    card["source_ids"] = ["E:%s" % i[:12] for i in dict.fromkeys(x for x in ids if x)]
    return _fit(card, max_chars or max_chars_default())


def fetch_raw_events(session_id: str, deadline_s: float = RAW_DEADLINE_S):
    """只读库取最近的相关事件；连接与单条语句都带超时。失败或超时返回 (None, 原因)。"""
    t0 = time.monotonic()
    try:
        import envelope
        conn = envelope.connect(connect_timeout=max(1, int(deadline_s)), statement_timeout_ms=int(deadline_s * 1000))
    except Exception as e:  # noqa: BLE001
        return None, "db_unavailable:" + type(e).__name__
    try:
        cur = conn.cursor()
        cur.execute("SET TRANSACTION READ ONLY")
        want = session_id.split(":", 1)[-1]
        cur.execute("SELECT host, session_id, authoritative_source FROM ep_events.sessions WHERE host || ':' || session_id = %s "
                    "OR session_id = %s OR (length(%s) >= 8 AND session_id LIKE %s || '%%') ORDER BY (session_id = %s) DESC, last_at DESC LIMIT 1",
                    (session_id, want, want, want, want))
        row = cur.fetchone()
        if not row:
            return None, "no_such_session"
        host, sid, src = row
        cur.execute("SELECT event_id, event_type, left(body, %s), occurred_at FROM (SELECT event_id, event_type, body, occurred_at, seq "
                    "FROM ep_events.events WHERE host = %s AND session_id = %s AND source_kind = %s AND NOT is_automated AND NOT is_sidechain "
                    "AND event_type IN ('user_message','assistant_final','turn_end','turn_abort') ORDER BY seq DESC LIMIT %s) x ORDER BY seq",
                    (RAW_BODY_CHARS, host, sid, src, RAW_WINDOW))
        evs = [{"event_id": a, "event_type": b, "body": c, "at": d.isoformat() if d else None} for a, b, c, d in cur.fetchall()]
        if time.monotonic() - t0 > deadline_s:
            return None, "deadline_exceeded"
        return {"key": "%s:%s" % (host, sid), "events": evs}, None
    except Exception as e:  # noqa: BLE001
        return None, "query_failed:" + type(e).__name__
    finally:
        try:
            conn.rollback()
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def raw_fallback_enabled() -> bool:
    return os.environ.get("EP_HANDOFF_RAW_FALLBACK", "1").strip().lower() not in ("0", "false", "off", "no")


def handoff_card(session_id: str, root: str | None = None, max_chars: int | None = None, path_lookup=None,
                 events_fetch=None) -> dict:
    """有纪要读纪要；没有纪要时（默认根目录，或调用方给了 events_fetch）从原始事件确定性拼最小卡（source="raw_events"，
    degraded=True，不调模型，耗时 <= RAW_DEADLINE_S）。EP_HANDOFF_RAW_FALLBACK=0 可关闭回退。仍拼不出则 found=False 并带 reason。"""
    p = find_summary_file(session_id, root, path_lookup)
    if not p:
        miss = {"found": False, "session_key": session_id}
        if events_fetch is None and (root is not None or not raw_fallback_enabled()):
            return miss
        try:
            got, why = (events_fetch or fetch_raw_events)(session_id)
        except Exception as e:  # noqa: BLE001
            return dict(miss, reason="fetch_failed:" + type(e).__name__)
        if not got or not got.get("events"):
            return dict(miss, reason=why or "no_events")
        return build_raw_card(got["events"], got.get("key") or session_id, max_chars)
    with open(p, encoding="utf-8") as fh:
        text = fh.read()
    doc = es.load_any(text)
    card = build_card(doc, max_chars)
    head = text[:600]
    card["session_key"] = next((l[5:].strip() for l in head.splitlines() if l.startswith("key: ")), session_id)
    return card


def main(argv=None):
    ap = argparse.ArgumentParser(description="G6 handoff card")
    ap.add_argument("--session", required=True)
    ap.add_argument("--format", choices=("json", "text"), default="text")
    ap.add_argument("--max-chars", type=int)
    ap.add_argument("--root")
    a = ap.parse_args(argv)
    card = handoff_card(a.session, a.root, a.max_chars)
    print(json.dumps(card, ensure_ascii=False, indent=2) if a.format == "json" else (render_card(card) or "未找到该会话的纪要"))
    return 0 if card.get("found") else 1


if __name__ == "__main__":
    sys.exit(main())
