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
import sys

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
    lines = ["【交接卡】" + ("（旧格式，信息有限）" if card.get("degraded") else "")]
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


def handoff_card(session_id: str, root: str | None = None, max_chars: int | None = None, path_lookup=None) -> dict:
    p = find_summary_file(session_id, root, path_lookup)
    if not p:
        return {"found": False, "session_key": session_id}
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
