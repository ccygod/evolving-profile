"""G1/G2：纪要六栏固定字段——结构化 schema、校验、渲染、旧格式兼容、按条目增量更新。

六栏（JSON 键 -> 中文栏名）：
  intent_invariants  意图不变量（目标 goal / 禁令 prohibition / 约束 constraint）
  decisions          决策与理由
  evidence_anchors   证据锚点（指向原始事件/来源 id 的清单，附一句说明）
  rejected_paths     已否决的路
  blockers_next      阻塞与下一步（kind=blocker|next）
  timeline           时间与进行状态（state=in_progress|done|paused|abandoned）

除 evidence_anchors 外，每个条目必须带 anchors（至少一个，且必须出现在本次材料的来源 id 集合里）。
条目带 status 与 updated_at：增量更新只动受影响的条目，"进行中"不会被一次笼统改写抹平。
纯函数，不调模型、不读写数据库；模型调用在 episode_six.py。
"""
from __future__ import annotations

import copy
import json
import re
from datetime import datetime

SCHEMA_ID = "ep-episode-v1"
COLUMNS = ("intent_invariants", "decisions", "evidence_anchors", "rejected_paths", "blockers_next", "timeline")
COLUMN_TITLES = {
    "intent_invariants": "意图不变量", "decisions": "决策与理由", "evidence_anchors": "证据锚点",
    "rejected_paths": "已否决的路", "blockers_next": "阻塞与下一步", "timeline": "时间与进行状态",
}
INTENT_KINDS = ("goal", "prohibition", "constraint")
BLOCKER_KINDS = ("blocker", "next")
TIMELINE_STATES = ("in_progress", "done", "paused", "abandoned")
ITEM_STATUS = ("active", "closed", "superseded")
JSON_OPEN, JSON_CLOSE = "<!--EP-EPISODE-JSON", "-->"

_ANCHOR = re.compile(r"[TS]:[^\s\[\]]+")


def empty_doc() -> dict:
    d = {"schema": SCHEMA_ID, "project": "", "merges_since_rebuild": 0}
    for c in COLUMNS:
        d[c] = []
    return d


def norm_anchor(a: str) -> str:
    a = (a or "").strip().strip("[]")
    return a


def item_anchors(item: dict) -> list[str]:
    raw = item.get("anchors") or []
    if isinstance(raw, str):
        raw = [raw]
    return [norm_anchor(a) for a in raw if norm_anchor(a)]


def _text_of(item: dict) -> str:
    return (item.get("text") or item.get("note") or "").strip()


# ------------------------------------------------------------------ 校验
def validate_doc(doc, allowed: set[str]) -> dict:
    """返回 {ok, missing_columns, bad_items:[(column, idx, why)], kept: 清理后的 doc, counts}。

    ok=True 当且仅当：六栏键都在；每个条目有非空文本、至少一个锚点且全部在 allowed 内；枚举值合法。
    kept 是去掉非法条目的副本（用于"能救多少救多少"）；ok 看原始输出，不看 kept。
    """
    res = {"ok": False, "missing_columns": [], "bad_items": [], "kept": empty_doc(), "total": 0, "valid": 0}
    if not isinstance(doc, dict):
        res["missing_columns"] = list(COLUMNS)
        return res
    kept = res["kept"]
    kept["project"] = str(doc.get("project") or "")
    for k in ("merges_since_rebuild", "last_rebuild"):
        if k in doc:
            kept[k] = doc[k]
    for col in COLUMNS:
        items = doc.get(col)
        if not isinstance(items, list):
            res["missing_columns"].append(col)
            continue
        for i, it in enumerate(items):
            res["total"] += 1
            why = _item_problem(col, it, allowed)
            if why:
                res["bad_items"].append((col, i, why))
                continue
            res["valid"] += 1
            kept[col].append(it)
    res["ok"] = not res["missing_columns"] and not res["bad_items"]
    return res


def _item_problem(col: str, it, allowed: set[str]) -> str | None:
    if not isinstance(it, dict):
        return "条目不是对象"
    if col == "evidence_anchors":
        a = norm_anchor(it.get("anchor") or "")
        if not a:
            return "证据锚点缺 anchor"
        if a not in allowed:
            return "锚点不在材料内: " + a
        return None
    if not _text_of(it):
        return "条目无文本"
    anchors = item_anchors(it)
    if not anchors:
        return "栏内条目无证据锚点"
    bad = [a for a in anchors if a not in allowed]
    if bad:
        return "锚点不在材料内: " + ",".join(bad)
    if col == "intent_invariants" and it.get("kind", "goal") not in INTENT_KINDS:
        return "kind 非法"
    if col == "blockers_next" and it.get("kind", "next") not in BLOCKER_KINDS:
        return "kind 非法"
    if col == "timeline" and it.get("state", "in_progress") not in TIMELINE_STATES:
        return "state 非法"
    if it.get("status", "active") not in ITEM_STATUS:
        return "status 非法"
    return None


def problems_text(v: dict, limit: int = 8) -> str:
    """给"退回重试一次"用的反馈文本。"""
    lines = []
    if v["missing_columns"]:
        lines.append("缺少栏目: " + ",".join(v["missing_columns"]))
    for col, idx, why in v["bad_items"][:limit]:
        lines.append("%s[%d]: %s" % (col, idx, why))
    if len(v["bad_items"]) > limit:
        lines.append("另有 %d 条问题" % (len(v["bad_items"]) - limit))
    return "\n".join(lines)


def turn_ref(turn_times: dict, default: datetime | None):
    """条目级参照时间：相对时间（"下周三"）按**条目所属回合**的时间换算，不是会话最后一回合。

    条目的锚点（[T:宿主/会话前8位/回合号]）若在 turn_times 里，取其中最早的回合时间（话是那时说的）；
    都不在则退回 default（会话最后一回合）。返回的可调用对象可作为 normalize/apply_ops 的 ref。"""
    def ref(item: dict):
        times = [turn_times[a] for a in item_anchors(item) if a in turn_times]
        return min(times) if times else default
    return ref


def _ref_for(ref, item: dict):
    return ref(item) if callable(ref) else ref


def normalize(doc: dict, now: datetime, ref: datetime | None = None) -> dict:
    """补默认值：条目 id、status、updated_at；绝对时间由确定性代码填（G4）。不改原话。"""
    import timeparse
    doc = copy.deepcopy(doc)
    doc.setdefault("schema", SCHEMA_ID)
    stamp = now.isoformat()
    for col in COLUMNS:
        for n, it in enumerate(doc.get(col, [])):
            if not isinstance(it, dict):
                continue
            it.setdefault("id", "%s-%d" % (_PREFIX[col], n + 1))
            it.setdefault("status", "active")
            it.setdefault("updated_at", stamp)
            if "anchors" in it:
                it["anchors"] = item_anchors(it)
            if col == "timeline":
                it.setdefault("state", "in_progress")
            item_ref = _ref_for(ref, it)
            if item_ref is not None and it.get("when_raw"):
                timeparse.annotate_when(it, item_ref)
    return doc


_PREFIX = {"intent_invariants": "I", "decisions": "D", "evidence_anchors": "E", "rejected_paths": "R",
           "blockers_next": "B", "timeline": "L"}


# ------------------------------------------------------------------ 渲染 / 解析
def _mk(anchors) -> str:
    return "".join("[%s]" % a for a in anchors)


def render_text(doc: dict) -> str:
    """六栏渲染为 Markdown；每个条目行以 [T:..] 锚点结尾，旧的锚点校验器与读路径可直接处理。"""
    out = []
    head = doc.get("project")
    if head:
        out.append("## 项目：%s" % head)
        out.append("")
    for col in COLUMNS:
        out.append("## " + COLUMN_TITLES[col])
        items = [it for it in doc.get(col, []) if it.get("status", "active") != "superseded"]
        if not items:
            out.append("- 无")
        for it in items:
            if col == "evidence_anchors":
                out.append("- %s %s" % (_text_of(it) or "（无说明）", _mk([norm_anchor(it.get("anchor"))])))
                continue
            tags = []
            if col == "intent_invariants" and it.get("kind"):
                tags.append({"goal": "目标", "prohibition": "禁令", "constraint": "约束"}[it["kind"]])
            if col == "blockers_next" and it.get("kind"):
                tags.append({"blocker": "阻塞", "next": "下一步"}[it["kind"]])
            if col == "timeline":
                tags.append({"in_progress": "进行中", "done": "已完成", "paused": "暂停", "abandoned": "放弃"}[it.get("state", "in_progress")])
            if it.get("status") == "closed":
                tags.append("已关闭")
            line = "- " + ("【%s】" % "/".join(tags) if tags else "") + _text_of(it)
            if it.get("reason"):
                line += "（理由：%s）" % it["reason"]
            if it.get("when_abs"):
                line += "（%s=%s）" % (it.get("when_raw") or "时间", it["when_abs"])
            elif it.get("when_raw"):
                line += "（%s）" % it["when_raw"]
            out.append(line + " " + _mk(item_anchors(it)))
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def embed_json(doc: dict) -> str:
    return "%s\n%s\n%s" % (JSON_OPEN, json.dumps(doc, ensure_ascii=False, sort_keys=True), JSON_CLOSE)


def extract_json(text: str) -> dict | None:
    i = text.find(JSON_OPEN)
    if i < 0:
        return None
    j = text.find(JSON_CLOSE, i + len(JSON_OPEN))
    if j < 0:
        return None
    try:
        d = json.loads(text[i + len(JSON_OPEN):j])
    except ValueError:
        return None
    return d if isinstance(d, dict) and d.get("schema") == SCHEMA_ID else None


_BULLET = re.compile(r"^\s*[-*]\s+(?P<t>.+?)\s*$")
_TURN_LINE = re.compile(r"^\s*(?:[-*]\s+)?T:(?P<n>\d+)\|(?P<t>.*)$")


def parse_legacy(body: str, host_sid: str = "") -> dict:
    """旧格式纪要（## 项目 / ## 要点 / ## 回合）只读映射。

    旧要点没有"意图/决策/否决"之分，不靠关键词硬猜：整体放进 `legacy_points`（保留原文与锚点），
    六栏里能确定映射的只有：项目名、证据锚点（要点末尾的 [T:..]）、时间与进行状态（回合行）。
    返回 doc，附 legacy=True 与 classified=False；handoff_card 对它走降级路径。
    """
    doc = empty_doc()
    doc["legacy"] = True
    doc["classified"] = False
    points, turns, section = [], [], ""
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("## "):
            section = s[3:].strip()
            if section.startswith("项目"):
                name = re.split(r"[:：]", s, 1)
                if len(name) == 2 and "未归属" not in name[1]:
                    doc["project"] = name[1].strip().strip("「」\"'")
            continue
        if section.startswith("要点"):
            m = _BULLET.match(line)
            if m and m.group("t") != "无":
                anchors = _ANCHOR.findall(m.group("t"))
                text = _ANCHOR_TAIL.sub("", m.group("t")).strip()
                points.append({"text": text, "anchors": anchors})
        elif section.startswith("回合"):
            m = _TURN_LINE.match(line)
            if m:
                turns.append((int(m.group("n")), m.group("t").strip()))
    doc["legacy_points"] = points
    seen = set()
    for p in points:
        for a in p["anchors"]:
            if a not in seen:
                seen.add(a)
                doc["evidence_anchors"].append({"anchor": a, "text": p["text"][:60]})
    prefix = ""
    if points and points[0]["anchors"]:
        prefix = points[0]["anchors"][0].rsplit("/", 1)[0]
    for n, t in turns:
        a = ["%s/%d" % (prefix, n)] if prefix else []
        doc["timeline"].append({"id": "L-%d" % n, "text": t, "state": "done", "status": "active", "anchors": a,
                                "turn": n})
    return doc


_ANCHOR_TAIL = re.compile(r"\s*(?:\[[TS]:[^\[\]]+\])+\s*$")


def load_any(text: str) -> dict:
    """读一篇纪要全文（含 front matter）：新格式取内嵌 JSON，旧格式走 parse_legacy。"""
    _, body = _split_fm(text)
    d = extract_json(body)
    if d is not None:
        return d
    return parse_legacy(body)


def _split_fm(text: str):
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end >= 0:
            return text[4:end], text[end + 5:]
    return "", text


def map_report(doc: dict) -> dict:
    """存量统计用：旧格式纪要能"无损"映射到六栏的程度。

    lossless = 全部原文条目（要点、回合）都被保留（在 legacy_points 或 timeline 里）；
    classified = 能否把要点分到意图/决策/否决/阻塞栏（旧格式没有此区分，恒 False，需模型重生成）。
    """
    pts = len(doc.get("legacy_points", []))
    anchored = sum(1 for p in doc.get("legacy_points", []) if p["anchors"])
    return {"points": pts, "anchored_points": anchored, "turn_lines": len(doc.get("timeline", [])),
            "lossless": pts == anchored, "classified": False}


# ------------------------------------------------------------------ G2 按条目增量更新
class OpError(ValueError):
    pass


def apply_ops(doc: dict, ops: list, allowed: set[str], now: datetime, ref: datetime | None = None) -> dict:
    """对 doc 应用条目级操作，返回 {doc, applied, rejected:[(op, why)], touched_columns}。

    op 形态：
      {"op":"add","column":"decisions","item":{...}}
      {"op":"update","column":"timeline","id":"L-2","set":{"state":"done","text":"..."},"anchors":["T:..."]}
      {"op":"close","column":"blockers_next","id":"B-1","anchors":["T:..."]}     # 状态 -> closed（有新证据才关）
      {"op":"supersede","column":"decisions","id":"D-1","by":{...item...}}      # 旧条目 superseded，新条目 add
    规则：
      - 新增/改动必须带 allowed 内的锚点；无锚点的操作被拒收，不改动原文。
      - 条目永不物理删除（只改 status），"进行中"只有带新证据的 update/close 才会改变。
      - 只有被操作的条目 updated_at 变化；其余字节不动。
    """
    doc = copy.deepcopy(doc)
    applied, rejected, touched = 0, [], set()
    stamp = now.isoformat()
    for op in ops or []:
        try:
            col = op.get("column")
            if col not in COLUMNS:
                raise OpError("未知栏目")
            kind = op.get("op")
            items = doc.setdefault(col, [])
            if kind == "add":
                it = _prepare_new(col, op.get("item"), allowed, stamp, items)
                items.append(it)
            elif kind in ("update", "close", "supersede"):
                target = next((x for x in items if x.get("id") == op.get("id")), None)
                if target is None:
                    raise OpError("找不到条目 " + str(op.get("id")))
                anchors = [norm_anchor(a) for a in (op.get("anchors") or [])]
                if kind == "supersede":
                    new = _prepare_new(col, op.get("by"), allowed, stamp, items)
                    target["status"], target["superseded_by"], target["updated_at"] = "superseded", new["id"], stamp
                    items.append(new)
                else:
                    if not anchors or any(a not in allowed for a in anchors):
                        raise OpError("更新缺少有效证据锚点")
                    if kind == "close":
                        target["status"] = "closed"
                        if col == "timeline" and target.get("state") == "in_progress":
                            target["state"] = "done"
                    else:
                        patch = {k: v for k, v in (op.get("set") or {}).items()
                                 if k in ("text", "reason", "state", "kind", "when_raw", "status")}
                        if not patch:
                            raise OpError("无可更新字段")
                        if "when_raw" in patch:
                            target.pop("when_abs", None)
                        target.update(patch)
                    target["anchors"] = sorted(set(item_anchors(target)) | set(anchors))
                    target["updated_at"] = stamp
                    probe = _item_problem(col, target, allowed | set(item_anchors(target)))
                    if probe:
                        raise OpError(probe)
            else:
                raise OpError("未知操作")
            touched.add(col)
            applied += 1
        except OpError as e:
            rejected.append((op, str(e)))
    if ref is not None:
        import timeparse
        for col in touched:
            for it in doc[col]:
                item_ref = _ref_for(ref, it)
                if it.get("when_raw") and item_ref is not None:
                    timeparse.annotate_when(it, item_ref)
    return {"doc": doc, "applied": applied, "rejected": rejected, "touched_columns": sorted(touched)}


def _prepare_new(col: str, item, allowed: set[str], stamp: str, items: list) -> dict:
    if not isinstance(item, dict):
        raise OpError("缺少 item")
    it = dict(item)
    why = _item_problem(col, it, allowed)
    if why:
        raise OpError(why)
    n = 1 + max([0] + [int(re.sub(r"\D", "", str(x.get("id", ""))) or 0) for x in items])
    it.setdefault("id", "%s-%d" % (_PREFIX[col], n))
    if any(x.get("id") == it["id"] for x in items):
        it["id"] = "%s-%d" % (_PREFIX[col], n)
    it.setdefault("status", "active")
    it.setdefault("updated_at", stamp)
    if col == "timeline":
        it.setdefault("state", "in_progress")
    if col != "evidence_anchors":
        it["anchors"] = item_anchors(it)
    return it


def anchors_in_doc(doc: dict) -> set[str]:
    s = set()
    for col in COLUMNS:
        for it in doc.get(col, []):
            if col == "evidence_anchors":
                if it.get("anchor"):
                    s.add(norm_anchor(it["anchor"]))
            else:
                s |= set(item_anchors(it))
    return s


def open_in_progress(doc: dict) -> list[dict]:
    return [it for it in doc.get("timeline", []) if it.get("state") == "in_progress" and it.get("status", "active") == "active"]
