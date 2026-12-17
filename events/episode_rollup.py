"""G 余项：day / week / project 三层纪要的六栏汇总（确定性，默认关）。

原则：上层由下层的结构化条目汇总，**不对摘要再做摘要**。
- day：当天各 session 六栏条目按栏合并、去重，保留证据锚点与进行状态；
- week：当周各 day 六栏文档同样合并（同一事件跨天出现时取最近一次的状态）；
- project：按项目聚合其 session 文档，另维护"当前状态"栏（未关闭的进行中事项、阻塞与下一步、仍有效的禁令）。
合并只用确定性规则：同一栏内正文规范化后相同 = 同一条；锚点取并集；状态取最近一次出现的；
条目带 origins（来自哪篇下层文档的哪个条目）与 first_seen / last_seen / seen_in。永不物理删除条目。
"跨会话同一件事的不同表述"才需要模型：可选步骤 merge_same_thing，默认关（EP_EPISODE_ROLLUP_LLM），
模型只返回要合并的 id 分组，代码执行合并，锚点仍是并集。
旧格式（未分栏）纪要只能降级：证据锚点与原要点（legacy_points，原样保留、带来源会话）进入上层，
意图/决策/否决/阻塞栏不替它们猜——要完整需对该会话重生成六栏纪要（repair 钩子可从原始回合重修）。
开关：EP_EPISODE_ROLLUP（默认 0）。关闭时 summarize 对 day/week/project 的行为与此前完全一致。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime
from typing import Callable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import episode_schema as es  # noqa: E402

ROLLUP_VERSION = "H-rollup-v1"
_PUNCT = re.compile(r"[\s　，。、；：！？,.;:!?\"'“”‘’（）()\[\]【】《》<>\-—_*`#]+")


def enabled() -> bool:
    return os.environ.get("EP_EPISODE_ROLLUP", "0").strip().lower() in ("1", "true", "on", "yes")


def llm_merge_enabled() -> bool:
    return os.environ.get("EP_EPISODE_ROLLUP_LLM", "0").strip().lower() in ("1", "true", "on", "yes")


def _norm(text: str) -> str:
    return _PUNCT.sub("", (text or "").casefold())


def _item_key(col: str, it: dict) -> str:
    if col == "evidence_anchors":
        return es.norm_anchor(it.get("anchor") or "")
    return _norm(es._text_of(it))


def _child_order(child: dict):
    return (str(child.get("period_end") or ""), str(child.get("key") or ""))


def merge_children(children: list[dict], *, level: str, key: str, project: str = "", now: datetime | None = None) -> dict:
    """children: [{"key","period_end","doc"}]（doc 为 episode_schema 的 doc，新旧格式都可）。返回上层 doc。"""
    now = now or datetime.now().astimezone()
    stamp = now.isoformat()
    out = es.empty_doc()
    out["rollup"] = {"level": level, "key": key, "version": ROLLUP_VERSION}
    out["project"] = project
    out["degraded_children"] = []
    out["legacy_points"] = []
    out["children"] = []
    index: dict[tuple[str, str], dict] = {}
    for child in sorted(children, key=_child_order):
        doc = child.get("doc") or {}
        ckey = str(child.get("key"))
        seen_date = str(child.get("period_end") or "")[:10]
        out["children"].append(ckey)
        if doc.get("legacy"):
            out["degraded_children"].append(ckey)
            for point in doc.get("legacy_points", []):
                if point.get("anchors"):
                    out["legacy_points"].append({"text": point["text"], "anchors": list(point["anchors"]), "from": ckey})
        for col in es.COLUMNS:
            for it in doc.get(col, []):
                if not isinstance(it, dict):
                    continue
                k = _item_key(col, it)
                if not k:
                    continue
                slot = index.get((col, k))
                origin = "%s#%s" % (ckey, it.get("id") or "?")
                if slot is None:
                    new = {f: v for f, v in it.items() if f != "id"}
                    new.update(origins=[origin], first_seen=seen_date, last_seen=seen_date, seen_in=1)
                    if col != "evidence_anchors":
                        new["anchors"] = es.item_anchors(it)
                    index[(col, k)] = new
                    out[col].append(new)
                else:
                    slot["origins"].append(origin)
                    slot["seen_in"] += 1
                    slot["last_seen"] = seen_date
                    if col == "evidence_anchors":
                        continue
                    slot["anchors"] = sorted(set(slot.get("anchors", [])) | set(es.item_anchors(it)))
                    # 状态、进行状态、理由与时间表述取最近一次出现的（子文档已按时间排序）
                    for f in ("status", "state", "kind", "reason", "when_raw", "when_abs", "when_precision", "when_deadline", "updated_at"):
                        if it.get(f):
                            slot[f] = it[f]
    for col in es.COLUMNS:
        for n, it in enumerate(out[col], 1):
            it["id"] = "%s-%d" % (es._PREFIX[col], n)
            it.setdefault("status", "active")
            it.setdefault("updated_at", stamp)
    out["covered"] = sorted(out["children"])
    return out


def current_state(doc: dict) -> list[dict]:
    """project 层"当前状态"：未关闭的进行中事项、阻塞与下一步、仍有效的禁令/约束。确定性，不调模型。"""
    state = []
    for it in doc.get("timeline", []):
        if it.get("status", "active") == "active" and it.get("state") in ("in_progress", "paused"):
            state.append({"kind": "in_progress" if it["state"] == "in_progress" else "paused", "text": es._text_of(it), "anchors": es.item_anchors(it), "last_seen": it.get("last_seen")})
    for it in doc.get("blockers_next", []):
        if it.get("status", "active") == "active":
            state.append({"kind": it.get("kind", "next"), "text": es._text_of(it), "anchors": es.item_anchors(it), "last_seen": it.get("last_seen")})
    for it in doc.get("intent_invariants", []):
        if it.get("status", "active") == "active" and it.get("kind") in ("prohibition", "constraint"):
            state.append({"kind": it["kind"], "text": es._text_of(it), "anchors": es.item_anchors(it), "last_seen": it.get("last_seen")})
    return state


def merge_same_thing(doc: dict, llm: Callable[[str, str], str], stats: dict) -> dict:
    """可选模型步骤：让模型指出同一栏里"同一件事的不同表述"，代码执行合并（锚点并集，保留较早表述）。
    模型只返回 id 分组；未知 id、跨栏分组一律忽略；失败时原样返回。"""
    system = ("下面是某一栏里的条目（id 与正文）。找出其中表述不同但说的是同一件事的条目，只输出 JSON："
              "{\"groups\": [[\"id1\", \"id2\"], ...]}。拿不准的不要合并。不要改写正文。")
    for col in es.COLUMNS:
        if col == "evidence_anchors" or len(doc.get(col, [])) < 2:
            continue
        items = doc[col]
        user = json.dumps([{"id": it["id"], "text": es._text_of(it)} for it in items if it.get("status") != "superseded"], ensure_ascii=False)
        stats["calls"] = stats.get("calls", 0) + 1
        try:
            obj = json.loads(llm(system, user))
        except (ValueError, TypeError):
            continue
        by_id = {it["id"]: it for it in items}
        for group in (obj.get("groups") if isinstance(obj, dict) else None) or []:
            members = [by_id[g] for g in group if g in by_id and by_id[g].get("status") != "superseded"] if isinstance(group, list) else []
            if len(members) < 2:
                continue
            members.sort(key=lambda m: str(m.get("first_seen") or ""))
            head, rest = members[0], members[1:]
            for other in rest:
                head["anchors"] = sorted(set(head.get("anchors", [])) | set(es.item_anchors(other)))
                head["origins"] = head.get("origins", []) + other.get("origins", [])
                head["seen_in"] = int(head.get("seen_in", 1)) + int(other.get("seen_in", 1))
                head["last_seen"] = max(str(head.get("last_seen") or ""), str(other.get("last_seen") or ""))
                other["status"], other["superseded_by"] = "superseded", head["id"]
                head.setdefault("merged_by_model", []).append(other["id"])
    return doc


def render_rollup(doc: dict) -> str:
    out = es.render_text(doc)
    if doc.get("current_state") is not None:
        out += "\n## 当前状态\n"
        for it in doc["current_state"] or []:
            out += "- 【%s】%s %s\n" % (it["kind"], it["text"], es._mk(it["anchors"]))
        if not doc["current_state"]:
            out += "- 无\n"
    if doc.get("legacy_points"):
        out += "\n## 旧格式要点（未分栏，降级汇总）\n"
        for p in doc["legacy_points"]:
            out += "- %s %s\n" % (p["text"], es._mk(p["anchors"]))
    return out


def build_level(children: list[dict], *, level: str, key: str, project: str = "", now: datetime | None = None,
                llm: Callable[[str, str], str] | None = None,
                repair: Callable[[dict], dict | None] | None = None) -> dict:
    """汇总一层。repair(child)->doc 是"从原始事件重修"的钩子：下层文档不完整（schema_incomplete）或缺失时才调用。"""
    now = now or datetime.now().astimezone()
    stats = {"calls": 0, "repaired": 0}
    prepared = []
    for child in children:
        doc = child.get("doc")
        if repair and (doc is None or child.get("status") == "schema_incomplete"):
            fixed = repair(child)
            if fixed:
                doc, stats["repaired"] = fixed, stats["repaired"] + 1
        if doc is not None:
            prepared.append({**child, "doc": doc})
    merged = merge_children(prepared, level=level, key=key, project=project, now=now)
    if llm is not None and llm_merge_enabled():
        merge_same_thing(merged, llm, stats)
    if level == "project":
        merged["current_state"] = current_state(merged)
    merged["stats"] = stats
    return merged


def body_of(doc: dict) -> str:
    return render_rollup(doc) + "\n" + es.embed_json(doc) + "\n"


def input_hash_of(children: list[dict]) -> str:
    parts = sorted("%s:%s" % (c.get("key"), hashlib.sha256(json.dumps(c.get("doc"), sort_keys=True, ensure_ascii=False).encode()).hexdigest()) for c in children)
    return hashlib.sha256(("\n".join(parts) + "|" + ROLLUP_VERSION).encode()).hexdigest()


def load_child_docs(rows: list[dict], root: str) -> list[dict]:
    """按 summaries 表给出的路径读取下层文档（不扫目录）。"""
    kids = []
    for row in rows:
        path = os.path.join(root, row["path"])
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            continue
        kids.append({"key": row["key"], "period_end": row.get("period_end") or row.get("period_start"), "status": row.get("status"),
                     "doc": es.load_any(text)})
    return kids


def write_level(*, level: str, key: str, children: list[dict], store, root: str, rel_path: str, period: tuple[str, str],
                project_keys: list[str], now: datetime, project: str = "", llm=None, repair=None, model: str = "deterministic-rollup") -> dict:
    """落盘、git、upsert，与 generate_six 同一套锁与助手。下层没变（输入哈希相同）就跳过。"""
    import summarize as sm
    if not children:
        return {"action": "skipped", "calls": 0, "reason": "no_children"}
    h = input_hash_of(children)
    row = store.get(level, key)
    if row and row.get("status") in ("ok", "rebuilt") and row.get("input_hash") == h:
        return {"action": "skipped", "calls": 0}
    doc = build_level(children, level=level, key=key, project=project, now=now, llm=llm, repair=repair)
    # 覆盖写之前先取出用户手改的行（与旧 generate 路径同一做法）：改过的行和"用户确认"段原样保留在新文件末尾
    user_lines = sm.user_edited_lines(root, rel_path)
    version = (row.get("version") or 0) + 1 if row else 1
    fm = {"level": level, "key": key, "version": version, "period": "%s~%s" % period if period[0] != period[1] else period[0],
          "children": len(doc["children"]), "degraded_children": len(doc["degraded_children"]), "model": model,
          "prompt_version": ROLLUP_VERSION, "generated_at": now.isoformat(), "schema": es.SCHEMA_ID, "mode": "rollup", "valid_ratio": 1.0}
    full = os.path.join(root, rel_path)
    with sm._WRITE_LOCK:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            body = body_of(doc)
            if user_lines:
                body = body.rstrip("\n") + "\n\n" + sm.USER_SECTION + "\n" + "\n".join(user_lines) + "\n"
            fh.write(sm.render_front_matter(fm) + "\n" + body)
        sm._git(root, "add", "-A")
        sm._git(root, "commit", "-q", "-m", "summary: %s %s v%d" % (level, key, version))
        commit = sm._git(root, "rev-parse", "HEAD").strip()
        store.upsert(level, key, path=rel_path, version=version, input_hash=h, source_ids=sorted(doc["children"]),
                     period_start=period[0], period_end=period[1], project_keys=project_keys, model=model,
                     prompt_version=ROLLUP_VERSION, git_commit=commit, valid_ratio=1.0, status="ok", generated_at=now)
    return {"action": "written", "calls": doc["stats"]["calls"], "version": version, "children": len(doc["children"]),
            "degraded_children": len(doc["degraded_children"]), "user_lines_kept": len(user_lines)}


def dry_run_from_files(root: str) -> dict:
    """只读：按 session 纪要文件的 front matter 估算 day / project 层能汇出什么（不连库、不写文件、不调模型）。"""
    import glob
    import summarize as sm
    sessions = []
    for path in glob.glob(os.path.join(root, "session", "**", "*.md"), recursive=True):
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        fm = sm.read_front_matter(text)
        period = str(fm.get("period") or "")
        start, _, end = period.partition("~")
        sessions.append({"key": fm.get("key") or path, "period_start": start, "period_end": end or start, "doc": es.load_any(text),
                         "project": (es.load_any(text).get("project") or "")})
    days: dict[str, list] = {}
    projects: dict[str, list] = {}
    for s in sessions:
        d0, d1 = s["period_start"][:10], s["period_end"][:10]
        if d0:
            days.setdefault(d0, []).append(s)
            if d1 and d1 != d0:
                days.setdefault(d1, []).append(s)
        if s["project"] and "未归属" not in s["project"]:
            projects.setdefault(s["project"], []).append(s)
    legacy = sum(1 for s in sessions if s["doc"].get("legacy"))
    sample = [merge_children(v, level="day", key=k) for k, v in list(days.items())[:50]]
    return {"sessions": len(sessions), "legacy_sessions": legacy, "six_column_sessions": len(sessions) - legacy,
            "day_docs_possible": len(days), "project_docs_possible": len(projects),
            "sessions_without_project": sum(1 for s in sessions if not s["project"]),
            "day_sample_legacy_points": sum(len(d["legacy_points"]) for d in sample),
            "day_sample_evidence_anchors": sum(len(d["evidence_anchors"]) for d in sample),
            "classified_items_from_legacy": sum(len(d[c]) for d in sample for c in ("intent_invariants", "decisions", "rejected_paths", "blockers_next"))}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="纪要分层 dry-run（只读）")
    ap.add_argument("--root", default=os.path.expanduser("~/.evolving-profile/summaries"))
    print(json.dumps(dry_run_from_files(ap.parse_args().root), ensure_ascii=False, indent=2))
