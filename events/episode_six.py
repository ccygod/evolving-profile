"""G1/G2 生成层：六栏纪要的模型调用、校验重试、增量更新、落盘。

开关：EP_EPISODE_SIX_COLUMN（默认 0=关）。关闭时 summarize.run_session 走原路径，行为不变。
模型一律经 summarize.call_llm -> guidance.llm_budget_guard.call_model；本模块自己不直连任何模型接口，
只接受注入的 llm(system, user) -> str，测试用假对象。

流程（generate_six）：
  1. 输入超限时按批：首批整篇生成，后续批用"条目级增量"追加（始终读原始回合，不读摘要）。
  2. 校验（episode_schema.validate_doc）；不合格退回重试一次（把问题清单附给模型）。
  3. 仍不合格：保留能通过校验的条目、附原始输出，front matter 标 schema_incomplete，状态写 schema_incomplete，不丢。
  4. 已有六栏纪要且只多了新回合：走 G2 增量（只改受影响条目）；回合内容变了或增量被大量拒收或合并满 N 次：从原始回合重修。
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import episode_schema as es  # noqa: E402
import summarize as sm  # noqa: E402
try:  # 机制触发计数（只记账）；桥没装到位时照常工作
    from mechanism_fire_bridge import fire as _fire
except ImportError:
    def _fire(*_args, **_kwargs):
        return None

PROMPT_VERSION = "M4-six-v1"
REBUILD_AFTER_MERGES = 10
OPS_REJECT_RATIO = 0.5


def enabled() -> bool:
    return os.environ.get("EP_EPISODE_SIX_COLUMN", "0").strip().lower() in ("1", "true", "on", "yes")


def read_prompt(name: str) -> str:
    with open(os.path.join(sm.PROMPT_DIR, name + ".txt"), encoding="utf-8") as fh:
        return fh.read()


_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```\s*$")


def parse_json_text(text: str):
    """容忍模型加了代码围栏或前后文字；解析不了返回 None。"""
    t = (text or "").strip()
    t = _FENCE.sub("", t).strip()
    try:
        return json.loads(t)
    except ValueError:
        pass
    i, j = t.find("{"), t.rfind("}")
    if 0 <= i < j:
        try:
            return json.loads(t[i:j + 1])
        except ValueError:
            return None
    return None


def _turn_ref_time(items, ref):
    return ref


def full_pass(items, llm, system, now, ref, stats, user_lines=None):
    """一次六栏生成 + 校验 + 至多一次重试。返回 (doc_normalized, validation, raw_last, retried)。"""
    allowed = sm._marker_ids(items)
    user = sm._user_msg(items, user_lines or [])
    stats["calls"] += 1
    raw = llm(system, user)
    v = es.validate_doc(parse_json_text(raw), allowed)
    retried = False
    if not v["ok"]:
        retried = True
        fb = es.problems_text(v) or "输出不是合法 JSON 对象"
        stats["calls"] += 1
        raw2 = llm(system, user + "\n\n上一次输出被拒收，问题如下，请只修正这些问题后重新输出完整 JSON：\n" + fb)
        v2 = es.validate_doc(parse_json_text(raw2), allowed)
        if v2["ok"] or v2["valid"] >= v["valid"]:
            raw, v = raw2, v2
    _fire("episode_six_column_validation", retried or bool(v["bad_items"]), host="background")
    doc = es.normalize(v["kept"], now, ref)
    return doc, v, raw, retried


def build_new_doc(items, llm, now, ref, stats, user_lines=None, batches=None):
    """从原始回合整篇生成。超限时第 1 批整篇、其余批条目级增量（读原始回合，不对摘要再做摘要）。"""
    system = read_prompt("session_six")
    parts = batches or sm.plan_batches(items, sm.INPUT_LIMIT)
    doc, v, raw, retried = full_pass(parts[0], llm, system, now, ref, stats, user_lines)
    complete, refused = v["ok"], []
    for b in parts[1:]:
        r = incremental_pass(doc, b, llm, now, ref, stats, allowed_extra=sm._marker_ids(items))
        doc = r["doc"]
        refused += r["rejected"]
    if refused:
        complete, raw = False, "%s\n%s" % (raw, rejected_text(refused))
    return doc, complete, raw, retried


def incremental_pass(doc, new_items, llm, now, ref, stats, allowed_extra=None):
    """G2：只把新回合（原始）和当前条目交给模型，拿回条目级 ops 并应用。"""
    system = read_prompt("session_six_delta")
    allowed = sm._marker_ids(new_items) | (allowed_extra or set())
    slim = {c: [{k: v for k, v in it.items() if k in ("id", "kind", "state", "text", "reason", "status", "anchor", "when_raw")}
                for it in doc.get(c, []) if it.get("status", "active") == "active"] for c in es.COLUMNS}
    user = "当前纪要条目：\n" + json.dumps(slim, ensure_ascii=False) + "\n\n" + sm._user_msg(new_items, [])
    r = _ask_ops(doc, llm, system, user, allowed, now, ref, stats)
    if not r["rejected"]:
        return r
    # 被拒的操作若就此丢掉，它对应的回合仍会记为已覆盖，以后不会再看：带着原因重试一次，只补被拒的部分。
    again = _ask_ops(r["doc"], llm, system, user + "\n\n上一次输出里下面这些操作被拒收（其余已生效，不要重复）。请只重新输出修正后的这几条；"
                     "确实没有依据的就不要再给，输出 {\"ops\":[]}：\n" + rejected_text(r["rejected"]), allowed, now, ref, stats)
    return {"doc": again["doc"], "applied": r["applied"] + again["applied"], "rejected": again["rejected"],
            "touched_columns": sorted(set(r["touched_columns"]) | set(again["touched_columns"]))}


def rejected_text(rejected, limit=8):
    return "\n".join("- %s：%s" % (why, json.dumps(op, ensure_ascii=False)[:400]) for op, why in rejected[:limit])


def _ask_ops(doc, llm, system, user, allowed, now, ref, stats):
    stats["calls"] += 1
    obj = parse_json_text(llm(system, user))
    ops = obj.get("ops") if isinstance(obj, dict) else None
    if not isinstance(ops, list):
        return {"doc": doc, "applied": 0, "rejected": [({}, "输出不是 ops 对象")], "touched_columns": []}
    return es.apply_ops(doc, ops, allowed, now, ref)


def needs_rebuild(doc, rejected_n, total_n):
    if int(doc.get("merges_since_rebuild", 0)) >= REBUILD_AFTER_MERGES:
        return True
    return total_n > 0 and rejected_n / total_n > OPS_REJECT_RATIO


def render_body(doc, raw=None, incomplete=False, user_lines=None):
    out = es.render_text(doc)
    if user_lines:
        out += "\n" + sm.USER_SECTION + "\n" + "\n".join(user_lines) + "\n"
    if incomplete and raw is not None:
        out += "\n<!--EP-EPISODE-RAW\n%s\n-->\n" % raw.replace("-->", "-- >")
    out += "\n" + es.embed_json(doc) + "\n"
    return out


def turn_hash(text):
    import hashlib
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:12]


def generate_six(*, key, items, llm, store, root, rel_path, model, header, period, project_keys, now, ref=None,
                 prompt_version=PROMPT_VERSION):
    """六栏版 generate()：落盘、git、upsert 与原路径一致（复用 summarize 的锁与 git 助手）。"""
    import hashlib
    row = store.get("session", key)
    full = os.path.join(root, rel_path)
    prev_text = open(full, encoding="utf-8").read() if os.path.exists(full) else ""
    prev_fm = sm.read_front_matter(prev_text) if prev_text else {}
    prev_doc = es.extract_json(sm.split_front_matter(prev_text)[1]) if prev_text else None
    user_lines = sm.user_edited_lines(root, rel_path)
    h = sm.input_hash(items + [("V:", prompt_version)] + [("U:%d" % n, l) for n, l in enumerate(user_lines)])
    if row and row.get("status") == "rejected":
        return {"action": "skipped", "calls": 0}
    if row and row.get("status") in ("ok", "rebuilt", "schema_incomplete") and row.get("input_hash") == h:
        return {"action": "skipped", "calls": 0}
    ref = ref or now
    stats = {"calls": 0}
    ids = [i for i, _ in items]
    mode = "full"
    doc = raw = None
    complete, retried = True, False
    covered = set(prev_doc.get("covered", [])) if prev_doc else set()
    if prev_doc and covered and covered <= set(ids) and not prev_doc.get("legacy"):
        # A turn already covered can change later (its real final answer arrived, a late event came in). It is read
        # again; before, its new text was hashed as seen and the old statement stayed until the next rebuild.
        known = prev_doc.get("turn_hashes") or {}
        new = [(i, t) for i, t in items if i not in covered or (i in known and known[i] != turn_hash(t))]
        if not new:
            mode = "rebuild"  # 回合内容变了（哈希变而 id 集合不变）：从原始回合重修
        else:
            r = incremental_pass(prev_doc, new, llm, now, ref, stats, allowed_extra=sm._marker_ids(items))
            if needs_rebuild(prev_doc, len(r["rejected"]), r["applied"] + len(r["rejected"])):
                mode = "rebuild"
            else:
                mode, doc = "incremental", r["doc"]
                doc["merges_since_rebuild"] = int(prev_doc.get("merges_since_rebuild", 0)) + 1
                complete = not r["rejected"]
                raw = rejected_text(r["rejected"]) or None  # 仍被拒的操作连同原因留在文件里，查得到
    elif prev_doc:
        mode = "rebuild"
    if doc is None:
        doc, complete, raw, retried = build_new_doc(items, llm, now, ref, stats)
        doc["merges_since_rebuild"] = 0
        doc["last_rebuild"] = now.date().isoformat()
    doc["covered"] = sorted(ids)
    doc["turn_hashes"] = {i: turn_hash(t) for i, t in items}
    doc["project"] = doc.get("project") or ""
    incomplete = not complete
    if not project_keys and doc["project"] and "未归属" not in doc["project"]:
        project_keys = [doc["project"]]
    version = (row.get("version") or 0) + 1 if row else 1
    fm = {"level": "session", "key": key, "version": version,
          "period": "%s~%s" % period if period[0] != period[1] else period[0], **header, "model": model,
          "prompt_version": prompt_version, "generated_at": now.isoformat(), "schema": es.SCHEMA_ID, "mode": mode,
          "valid_ratio": 0.0 if incomplete else 1.0}
    if incomplete:
        fm["schema_incomplete"] = "true"
    body = render_body(doc, raw, incomplete, user_lines)
    status = "schema_incomplete" if incomplete else ("rebuilt" if mode == "rebuild" else "ok")
    with sm._WRITE_LOCK:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(sm.render_front_matter(fm) + "\n" + body)
        sm._git(root, "add", "-A")
        sm._git(root, "commit", "-q", "-m", "summary: session %s v%d" % (key, version))
        commit = sm._git(root, "rev-parse", "HEAD").strip()
        store.upsert("session", key, path=rel_path, version=version, input_hash=h, source_ids=sorted(ids),
                     period_start=period[0], period_end=period[1], project_keys=project_keys, model=model,
                     prompt_version=prompt_version, git_commit=commit, valid_ratio=fm["valid_ratio"], status=status,
                     generated_at=now)
    return {"action": "written", "mode": mode, "calls": stats["calls"], "version": version, "status": status,
            "retried": retried}
