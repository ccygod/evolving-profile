"""知识平面的治理层（PRD 工作流 I）：路由与合并账本、提案自查、依赖与漂移检查、零结果分流、
使用信号、复核节奏、矛盾扫描、方法论质量度量。

约定：
* 本模块不在导入时依赖 knowledge_plane；所有函数显式收一个 ``kp``（knowledge_plane 模块），
  这样测试里 reload 之后拿到的是同一份状态目录。
* 检查器与报告全部只读：不改任何文档，不碰主库的 wiki/ 与 raw/。唯一的写入是
  路由开关打开后的“提案生效”流水线（走原有 _commit，可撤销）和 EP 自己状态目录里的追加日志。
* 每个会改变线上行为的功能都挂在配置 ``governance.*`` 开关下，默认关；纯报告类默认开。
* 需要模型的矛盾扫描只写代码：判官函数可注入，默认实现走 llm_entry.call_model(priority='background')。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable

try:
    from .quiet_failures import note as _note_quiet
except ImportError:  # some command-line tools import this directory's modules without the package
    from quiet_failures import note as _note_quiet  # type: ignore

GOV_DEFAULTS: dict[str, Any] = {
    "route_enabled": False,          # I2 四分支路由 + 合并账本（会改提案写入）
    "dedupe_enabled": False,         # I1 提案自查：纯重复自动驳回（会拒绝提案）
    "dedupe_min_chars": 40,          # 提案归一化后少于这个长度不做重复判定
    "dedupe_containment": 0.9,       # 提案内容被某篇现有文档覆盖的比例达到它即视为纯重复
    "dedupe_sentence_containment": 0.8,  # 融合分支逐句比对：一句话的 4 字片段有这么多出现在同一行里就算"近似原句"
    "merge_advice_similarity": 0.5,  # 无 target 的提案与现有文档相似度达到它时提示改走融合
    "parallel_similarity": 0.2,      # 达到它记为并列（互相关联）
    "signals_enabled": True,         # I3 使用信号回写到复盘 / 台账（只读汇总）
    "reports_enabled": True,         # I4 I5 I6 报告随复盘返回（只读）
    "cadence_enabled": False,        # I8 复核节奏影子清单（只出清单）。未接线：清单总是照出，改它无效（见 _notice_unwired）
    "cadence_top": 5,
    "cadence_days": {"high": 30, "medium": 90, "low": 180, "timeless": 365},
    "contradiction_enabled": False,  # I7 矛盾扫描（需模型）
    "contradiction_max_calls": 20,   # 每次扫描最多问模型几次，消耗入预算
    "contradiction_min_overlap": 0.2,
    "contradiction_model": {},       # {"base_url":..., "api_key_env":..., "model":...}
}

RETIRE_STATUSES = ("superseded", "stale")
HISTORY_HEADING = "## 历史"
HISTORICAL_WORDS = re.compile(r"(取代|替代|已退役|已废弃|已停用|被合并|历史|旧版|旧的|曾经|曾|原先|不再|过时|superseded|deprecated|retired|legacy|obsolete|supersedes)", re.I)
SHINGLE = 4


# --------------------------------------------------------------------------- 基础

_NOTICED: set = set()


def _notice_unwired(user_cfg: dict, stream=None) -> None:
    """cadence_enabled 没有读取方：review_cadence 不判它，复核节奏清单总是照出。写了就提示一次。"""
    if "cadence_enabled" in user_cfg and "cadence_enabled" not in _NOTICED:
        _NOTICED.add("cadence_enabled")
        print("[EP] governance.cadence_enabled 没有读取方：复核节奏影子清单（review_cadence）不看它，开或关都照出；"
              "翻了不会改变行为。", file=stream or sys.stderr)


def gcfg(kp, cfg: dict | None = None) -> dict:
    cfg = cfg or kp.load_config()
    out = json.loads(json.dumps(GOV_DEFAULTS))
    user = cfg.get("governance") or {}
    for k, v in user.items():
        out[k] = v
    _notice_unwired(user)
    return out


def _path(kp, name: str) -> Path:
    return kp.KP_ROOT / name


def _append(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _norm(text: str) -> str:
    text = re.sub(r"^---\s*\n.*?\n---\s*\n?", "", text or "", flags=re.S)
    text = re.sub(r"[`*_>#\-\[\]()|~!:：,，.。;；、\s\"'“”‘’]+", "", text)
    return text.casefold()


def _shingles(text: str, n: int = SHINGLE) -> set:
    t = _norm(text)
    if len(t) < n:
        return {t} if t else set()
    return {t[i:i + n] for i in range(len(t) - n + 1)}


def _containment(a: set, b: set) -> float:
    return len(a & b) / len(a) if a else 0.0


def _jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def _title_of(body: str, fm: dict, fallback: str) -> str:
    for key in ("title", "名称"):
        if fm.get(key):
            return str(fm[key])
    for line in (body or "").splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return fallback


def load_docs(kp, cfg: dict | None = None, mounts: list[str] | None = None) -> list[dict]:
    """把所有启用挂载点里被纳入的文档读成内存记录（只读，不碰索引库）。"""
    cfg = cfg or kp.load_config()
    out = []
    for m in cfg.get("mounts") or []:
        if not m.get("enabled", True) or (mounts and m["id"] not in mounts):
            continue
        root = Path(m["path"]).expanduser()
        if not root.is_dir():
            continue
        for p, rel, ok, _reason in kp._walk(m, cfg):
            if not ok or rel.startswith("inbox/"):  # inbox 里是待处理的提案，不算库里的现行文档
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            fm, body = kp.parse_frontmatter(text)
            ov = kp._override_for(cfg, m["id"], rel)
            status = str(ov.get("status") or fm.get("status") or kp._fm_derive(m, fm, "status") or "")
            vol = str(ov.get("volatility") or fm.get("volatility") or kp._fm_derive(m, fm, "volatility") or "")
            out.append({"mount": m["id"], "rel": rel, "key": f"{m['id']}:{rel}", "kb_id": str(fm.get("id") or ""),
                        "title": _title_of(body, fm, Path(rel).stem), "status": status, "volatility": vol,
                        "fm": fm, "body": body, "text": text, "role": m.get("role")})
    return out


def git_times(kp, cfg: dict | None = None) -> dict:
    """{ 'mount:rel': 最近一次提交的 unix 时间 }；没有 Git 的目录回退到文件修改时间。"""
    cfg = cfg or kp.load_config()
    out: dict[str, float] = {}
    for m in cfg.get("mounts") or []:
        if not m.get("enabled", True):
            continue
        root = Path(m["path"]).expanduser()
        if not root.is_dir():
            continue
        try:
            res = kp._git(str(root), "log", "--no-renames", "--format=%x00%ct", "--name-only", timeout=120)
        except Exception as quiet_exc:
            _note_quiet("kb_governance.git_times", quiet_exc)
            res = None
        if res is not None and res.returncode == 0:
            ts = 0.0
            for line in res.stdout.splitlines():
                if line.startswith("\x00"):
                    ts = float(line[1:] or 0)
                elif line.strip():
                    out.setdefault(f"{m['id']}:{line.strip()}", ts)
    return out


def _mtime(key: str, times: dict, kp, cfg: dict) -> float:
    if key in times:
        return times[key]
    mid, rel = key.split(":", 1)
    for m in cfg.get("mounts") or []:
        if m["id"] == mid:
            try:
                return (Path(m["path"]).expanduser() / rel).stat().st_mtime
            except OSError:
                return 0.0
    return 0.0


def _resolve_index(docs: list[dict]) -> dict:
    idx: dict[str, dict] = {}
    for d in docs:
        idx[d["key"]] = d
        idx.setdefault(d["rel"], d)
        if d["kb_id"]:
            idx.setdefault(d["kb_id"], d)
        idx.setdefault(Path(d["rel"]).stem, d)
    return idx


# --------------------------------------------------------------------------- I1 提案自查

_SENT_SPLIT = re.compile(r"[。！？!?；;\n]+")
_CITATION = re.compile(r"\[\[raw/|\braw/\S+\.md|https?://|\barXiv\b|\bdoi\b", re.I)
SENT_MIN_SHINGLE_CHARS = 8   # 句子归一化后短于它的只做整句子串匹配，不做 4 字片段近似


def _sentences(text: str) -> list[str]:
    """按句号/换行切句，丢掉归一化后为空的碎片（纯标点、分隔线）。"""
    return [p.strip() for p in _SENT_SPLIT.split(text or "") if _norm(p)]


def _locate(doc: dict, sent: str) -> dict:
    """在文档里找与该句最接近的一行，给出所在小节标题和片段，作为"重复于哪篇哪段"的指向。"""
    sh = _shingles(sent)
    heading, best = "", (0.0, "", "")
    for line in (doc.get("body") or "").splitlines():
        if line.lstrip().startswith("#"):
            heading = line.strip().lstrip("#").strip()
            continue
        if not _norm(line):
            continue
        c = _containment(sh, _shingles(line))
        if c > best[0]:
            best = (c, heading, line.strip())
    return {"doc": doc["key"], "rel": doc["rel"], "title": doc["title"], "section": best[1], "excerpt": best[2][:60]}


def _line_index(text: str) -> list[tuple[str, set]]:
    """文档按行建索引（归一化文本、4 字片段集）。"覆盖"只认单行，避免模板化文档里碎片拼凑出"全覆盖"的假象。"""
    out = []
    for line in (text or "").splitlines():
        n = _norm(line)
        if n:
            out.append((n, _shingles(line)))
    return out


def _covered_by(sent: str, lines: list[tuple[str, set]], thr: float) -> bool:
    n = _norm(sent)
    if not n:
        return True
    short = len(n) < SENT_MIN_SHINGLE_CHARS
    sh = None if short else _shingles(sent)
    for ln, lsh in lines:
        if short:
            if n in ln:
                return True
        elif _containment(sh, lsh) >= thr:
            return True
    return False


def _added_sentences(draft: str, base: str, thr: float) -> tuple[list[str], list[str]]:
    """修订稿相对原文的新增句（草稿里原文找不到近似行的）与删除句（原文里草稿找不到的）。"""
    dl, bl = _line_index(draft), _line_index(base)
    added = [s for s in _sentences(draft) if not _covered_by(s, bl, thr)]
    removed = [s for s in _sentences(base) if not _covered_by(s, dl, thr)]
    return added, removed


def dedupe_check(kp, title: str, body: str, target_kb_id: str | None = None, cfg: dict | None = None,
                 docs: list[dict] | None = None) -> dict | None:
    """能从现有文件直接查到的纯重复提案：返回 {duplicate_of, containment, reason, matches}；不重复返回 None。

    新文档提案：正文（归一化后的 4 字片段）被某一篇现有文档覆盖的比例 ≥ dedupe_containment，且不短于 dedupe_min_chars。
    融合提案（带 target）：按"新增片段"判定，不看全文相似度（大文档追加一小段时全文相似度必然很高）。
    把修订稿相对目标现文新增的句子切出来：新增为空且也没有删改，是空修订；新增句逐句都能在目标或库内其他文档里
    找到近似原句，是纯重复。只要有一句真新内容就放行（宁可放过，不误驳）。驳回时 matches 给出重复于哪篇哪节。
    """
    cfg = cfg or kp.load_config()
    g = gcfg(kp, cfg)
    norm = _norm(body)
    if len(norm) < int(g["dedupe_min_chars"]):
        return None
    thr = float(g["dedupe_containment"])
    sthr = float(g["dedupe_sentence_containment"])
    docs = docs if docs is not None else load_docs(kp, cfg)
    if target_kb_id:
        tgt = next((d for d in docs if d["kb_id"] == target_kb_id or d["key"] == target_kb_id), None)
        if not tgt:
            return None
        added, removed = _added_sentences(body, tgt["body"], sthr)
        if removed:
            return None  # 有删改的修订是真修订
        if not added:
            return {"duplicate_of": tgt["key"], "kb_id": tgt["kb_id"] or None, "containment": 1.0, "matches": [], "empty_revision": True,
                    "reason": f"融合修订稿相对目标 {tgt['rel']} 现文没有新增内容（每一句都已在原文里），没有实质修订"}
        if any(_CITATION.search(x) for x in added):
            return None  # 补出处不是重复：一份原文对应多篇整理稿时，每篇都会有同样句式的一句链接
        others = [d for d in docs if d["key"] != tgt["key"] and d["status"] not in RETIRE_STATUSES]
        cache: dict[str, list[tuple[str, set]]] = {}
        matches = []
        for s in added:
            hit = None
            for d in others:
                if d["key"] not in cache:
                    cache[d["key"]] = _line_index(d["body"])
                if _covered_by(s, cache[d["key"]], sthr):
                    hit = {**_locate(d, s), "sentence": s[:40]}
                    break
            if hit is None:
                return None  # 至少一句是真新内容
            matches.append(hit)
        m0 = matches[0]
        return {"duplicate_of": m0["doc"], "kb_id": next((d["kb_id"] for d in others if d["key"] == m0["doc"]), "") or None,
                "containment": 1.0, "matches": matches[:5],
                "reason": (f"融合修订稿相对目标 {tgt['rel']} 的 {len(added)} 句新增内容，逐句都已出现在库内其他文档里，"
                           f"属于纯重复：如「{m0['sentence']}」重复于 {m0['rel']}（{m0['title']}）"
                           f"{'「' + m0['section'] + '」节' if m0['section'] else ''}：{m0['excerpt']}")}
    mine = _shingles(body)
    best = None
    for d in docs:
        if d["status"] in RETIRE_STATUSES:
            continue
        c = _containment(mine, _shingles(d["body"]))
        if c >= thr and (best is None or c > best[0]):
            best = (c, d)
    if best:
        c, d = best
        # 指向：取提案里最长的一句，指出它在该文档的哪一节
        longest = max(_sentences(body), key=lambda x: len(_norm(x)), default=body[:40])
        loc = _locate(d, longest)
        return {"duplicate_of": d["key"], "kb_id": d["kb_id"] or None, "containment": round(c, 3),
                "matches": [{**loc, "sentence": longest[:40]}],
                "reason": (f"提案内容已有 {round(c * 100)}% 出现在现有文档 {d['rel']}（{d['title']}）里，属于纯重复"
                           f"{'，如「' + loc['section'] + '」节：' + loc['excerpt'] if loc['excerpt'] else ''}；"
                           "要补充请改走融合（target_kb_id）并只写新增的部分")}
    return None


def log_auto_reject(kp, host: str, title: str, verdict: dict) -> None:
    row = {"at": kp._now(), "host": host, "title": title, **verdict}
    _append(_path(kp, "proposal-checks.jsonl"), row)
    kp.audit("write", "propose_auto_rejected", host=host, title=title, duplicate_of=verdict.get("duplicate_of"),
             containment=verdict.get("containment"))


# --------------------------------------------------------------------------- I2 路由与合并账本

LEDGER_FILE = "merge-ledger.jsonl"


def route_proposal(kp, title: str, body: str, target_kb_id: str | None = None, supersedes: str | None = None,
                   cfg: dict | None = None, docs: list[dict] | None = None) -> dict:
    """判定提案走哪一支：supersede 取代 / merge 融合 / parallel 并列 / new 新建。只判定，不写。"""
    cfg = cfg or kp.load_config()
    g = gcfg(kp, cfg)
    prim = kp._primary(cfg)
    docs = [d for d in (docs if docs is not None else load_docs(kp, cfg, [prim["id"]]))]
    by_id = {d["kb_id"]: d for d in docs if d["kb_id"]}
    mine = _shingles(f"{title}\n{body}")
    sims = []
    for d in docs:
        if d["status"] in RETIRE_STATUSES or d["rel"].startswith("inbox/"):
            continue
        s = _jaccard(mine, _shingles(d["body"]))
        if _norm(d["title"]) == _norm(title):
            s = max(s, 0.3)
        if s:
            sims.append({"kb_id": d["kb_id"] or None, "path": d["rel"], "title": d["title"], "similarity": round(s, 3)})
    sims.sort(key=lambda x: -x["similarity"])
    out: dict[str, Any] = {"decision": "new", "similar": sims[:3], "target_kb_id": None, "supersedes": None, "related": []}
    if supersedes:
        old = by_id.get(supersedes)
        if not old:
            raise ValueError(f"supersedes_not_found:{supersedes}（写主库里某篇文档的 kb_id）")
        if target_kb_id:
            raise ValueError("supersedes_and_target_conflict:取代和融合是两条不同的路，只选一条")
        out.update(decision="supersede", supersedes=supersedes, old_path=old["rel"], old_title=old["title"])
    elif target_kb_id:
        out.update(decision="merge", target_kb_id=target_kb_id)
    elif sims and sims[0]["similarity"] >= float(g["parallel_similarity"]):
        out["decision"] = "parallel"
        out["related"] = [s["kb_id"] for s in sims[:2] if s["kb_id"] and s["similarity"] >= float(g["parallel_similarity"])]
        if sims[0]["similarity"] >= float(g["merge_advice_similarity"]):
            out["advice"] = (f"与 {sims[0]['path']}（{sims[0]['title']}）相似度 {sims[0]['similarity']}：多半该融合进去而不是并列新建；"
                             "本提案仍按并列处理并互相关联，需要合并可用 kb_propose 的 target_kb_id 重提。")
    return out


def ledger_rows(kp) -> list[dict]:
    return kp._read_jsonl(_path(kp, LEDGER_FILE), 5000)


def ledger_pending(kp, inbox_rel: str, route: dict, title: str, host: str) -> str:
    lid = "mg-" + hashlib.sha1(f"{inbox_rel}{kp._now()}".encode()).hexdigest()[:8]
    _append(_path(kp, LEDGER_FILE), {"at": kp._now(), "type": "route", "id": lid, "inbox": inbox_rel, "title": title,
                                      "host": host, "decision": route["decision"], "target_kb_id": route.get("target_kb_id"),
                                      "supersedes": route.get("supersedes"), "related": route.get("related") or [],
                                      "similar": route.get("similar") or []})
    return lid


def fm_set(text: str, updates: dict) -> str:
    """只改动 frontmatter 里指定的单行字段（没有就追加到结尾），其余原样保留。"""
    m = re.match(r"^(---\s*\n)(.*?)(\n---\s*\n?)", text, re.S)
    if not m:
        return text
    lines = m.group(2).split("\n")
    for k, v in updates.items():
        idx = next((i for i, ln in enumerate(lines) if re.match(rf"^{re.escape(k)}\s*:", ln)), None)
        if idx is None:
            lines.append(f"{k}: {v}")
        else:
            j = idx + 1
            while j < len(lines) and lines[j].startswith((" ", "\t", "- ")):  # 吃掉原来的列表续行
                j += 1
            lines[idx:j] = [f"{k}: {v}"]
    return m.group(1) + "\n".join(lines) + m.group(3) + text[m.end():]


def _alias_add(kp, mount: str, path: str, alias: str, tag: str) -> bool:
    cfg = kp.load_config()
    alias = alias.strip()
    if not alias or kp.is_change_note(alias):  # “改了什么”的提案标题不是叫法，不当别名
        return False
    rows = cfg.setdefault("aliases", [])
    row = next((r for r in rows if r.get("mount") == mount and r.get("path") == path), None)
    if row is None:
        row = {"mount": mount, "path": path, "aliases": [], "added": kp._ep_time.today().isoformat(), "evidence": f"merge-ledger:{tag}"}
        rows.append(row)
    if alias in row["aliases"] or len(row["aliases"]) >= kp.ALIAS_MAX_PER_DOC:
        return False
    row["aliases"].append(alias)
    row.setdefault("by_ledger", {})[alias] = tag
    kp._save_config(cfg)
    return True


def _alias_remove_tag(kp, tag: str) -> int:
    cfg = kp.load_config()
    n = 0
    for row in list(cfg.get("aliases") or []):
        by = row.get("by_ledger") or {}
        for alias, t in list(by.items()):
            if t == tag and alias in row.get("aliases", []):
                row["aliases"].remove(alias)
                del by[alias]
                n += 1
        if not row.get("aliases"):
            cfg["aliases"].remove(row)
    if n:
        kp._save_config(cfg)
    return n


def on_accept(kp, inbox_rel: str, result: dict, host: str = "auto") -> dict | None:
    """提案生效之后：把路由结果记进合并账本；融合与取代补别名；取代把旧文档标 superseded（单独一次提交，可单独撤销）。"""
    pend = next((r for r in reversed(ledger_rows(kp)) if r.get("type") == "route" and r.get("inbox") == inbox_rel), None)
    if not pend or not result.get("ok"):
        return None
    cfg = kp.load_config()
    prim = kp._primary(cfg)
    root = Path(prim["path"]).expanduser()
    tag = pend["id"]
    applied: dict[str, Any] = {"at": kp._now(), "type": "applied", "id": tag, "decision": pend["decision"], "title": pend.get("title"),
                               "commits": [result.get("commit")] if result.get("commit") else [], "target": result.get("target"),
                               "kb_id": result.get("kb_id"), "aliases": [], "superseded": None}
    title = str(pend.get("title") or "")
    changed = False
    if pend["decision"] == "merge" and result.get("target") and title:
        if _alias_add(kp, prim["id"], result["target"], title, tag):
            applied["aliases"].append({"mount": prim["id"], "path": result["target"], "alias": title})
            changed = True
    elif pend["decision"] == "supersede" and pend.get("supersedes"):
        old = next((d for d in load_docs(kp, cfg, [prim["id"]]) if d["kb_id"] == pend["supersedes"]), None)
        if old and result.get("kb_id"):
            full = root / old["rel"]
            before = full.read_text(encoding="utf-8")
            full.write_text(fm_set(before, {"status": "superseded", "superseded_by": result["kb_id"]}), encoding="utf-8")
            ok, commit, log = kp._commit(root, [old["rel"]], f"{(cfg.get('write') or {}).get('commit_prefix', 'kb(review):')} supersede {old['rel']} by {result['kb_id']}", host=host)
            if ok:
                applied["commits"].append(commit)
                applied["superseded"] = {"path": old["rel"], "kb_id": old["kb_id"], "commit": commit}
                if old["title"] and _alias_add(kp, prim["id"], result["target"], old["title"], tag):
                    applied["aliases"].append({"mount": prim["id"], "path": result["target"], "alias": old["title"]})
                changed = True
            else:
                full.write_text(before, encoding="utf-8")
                applied["supersede_error"] = log[-300:]
    _append(_path(kp, LEDGER_FILE), applied)
    kp.audit("write", "merge_ledger", host=host, id=tag, decision=pend["decision"], commits=applied["commits"])
    if changed:
        kp.index_build(prim["id"], vectors=True)
    return applied


def merge_ledger(kp, limit: int = 50) -> dict:
    """合并账本：每条路由结果与是否已撤销。只读。"""
    rows = ledger_rows(kp)
    undone = {r["id"] for r in rows if r.get("type") == "undo"}
    applied = [r for r in rows if r.get("type") == "applied"]
    items = [{**r, "undone": r["id"] in undone} for r in applied][-limit:]
    return {"items": items, "counts": {k: sum(1 for r in applied if r.get("decision") == k and r["id"] not in undone)
                                       for k in ("new", "merge", "parallel", "supersede")},
            "undone": len(undone), "pending_routes": sum(1 for r in rows if r.get("type") == "route") - len(applied)}


def merge_undo(kp, ledger_id: str, host: str = "console") -> dict:
    with kp._write_lock():
        return _merge_undo(kp, ledger_id, host)


def _merge_undo(kp, ledger_id: str, host: str) -> dict:
    """一步还原一次路由：倒序 revert 它的全部提交、撤掉它补的别名。账本只追加。干净还原才算成功，冲突则原样中止。"""
    rows = ledger_rows(kp)
    applied = next((r for r in reversed(rows) if r.get("type") == "applied" and r.get("id") == ledger_id), None)
    if not applied:
        raise ValueError(f"ledger_entry_not_found:{ledger_id}")
    if any(r.get("type") == "undo" and r.get("id") == ledger_id for r in rows):
        raise ValueError("already_undone")
    cfg = kp.load_config()
    prim = kp._primary(cfg)
    reverted = []
    for c in reversed(applied.get("commits") or []):
        res = kp._git(prim["path"], "revert", "--no-edit", c, timeout=180, env_extra=kp._unlock_env(host))
        if res.returncode != 0:
            kp._git(prim["path"], "revert", "--abort")
            kp.audit("write", "merge_undo", host=host, id=ledger_id, ok=False)
            return {"ok": False, "error": "revert_conflict", "reverted": reverted, "log": (res.stdout + res.stderr)[-800:]}
        reverted.append(c)
    removed = _alias_remove_tag(kp, ledger_id)
    # 还原后提案文件会回到 inbox：标成已撤销，避免被自动生效再次吃进去（与 review_undo 同一做法）
    state = kp._review_state()
    inbox_dir = (cfg.get("write") or {}).get("inbox_dir", "inbox/").rstrip("/") + "/"
    for line in kp._git(prim["path"], "log", "-%d" % max(1, len(reverted)), "--no-renames", "--name-status", "--format=").stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[0] == "A" and parts[1].startswith(inbox_dir):
            state[parts[1]] = {"held": True, "reason": f"合并账本 {ledger_id} 已撤销，不再自动生效"}
    kp._ensure_root()
    kp.REVIEW_STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    _append(_path(kp, LEDGER_FILE), {"at": kp._now(), "type": "undo", "id": ledger_id, "host": host, "reverted": reverted, "aliases_removed": removed})
    kp.audit("write", "merge_undo", host=host, id=ledger_id, ok=True, reverted=reverted)
    if hasattr(kp, "_rev_after_undo"):  # 修订血缘：关闭对应修订的生效时间窗，按开关处理后代（开关全关时什么都不写）
        kp._rev_after_undo(reverted, host)
    kp.index_build(prim["id"], vectors=True)
    return {"ok": True, "id": ledger_id, "reverted": reverted, "aliases_removed": removed}


# --------------------------------------------------------------------------- I4 依赖与级联复核

REVIEWS_FILE = "doc-reviews.jsonl"


def review_ack(kp, mount: str, path: str, host: str = "console", note: str = "") -> dict:
    """人或 Agent 声明“这篇我已按上游最新状态核过”：之后同一批上游变更不再标它待复核。"""
    _append(_path(kp, REVIEWS_FILE), {"at": kp._now(), "mount": mount, "path": path, "host": host, "note": note[:200]})
    return {"ok": True, "mount": mount, "path": path}


def _acks(kp) -> dict:
    out: dict[str, float] = {}
    for r in kp._read_jsonl(_path(kp, REVIEWS_FILE), 20000):
        t = kp._parse_at(r.get("at"))
        if t:
            out[f"{r.get('mount')}:{r.get('path')}"] = max(out.get(f"{r.get('mount')}:{r.get('path')}", 0), t.timestamp())
    return out


def _as_list(v) -> list[str]:
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x.strip() for x in re.split(r"[,，;；]", str(v or "")) if x.strip()]


def dependency_edges(kp, docs: list[dict], cfg: dict, implicit: bool = False) -> list[tuple[str, str, str]]:
    """(下游 key, 上游 key, 来源) 的依赖边。显式：frontmatter depends / EP 配置 dependencies；
    隐式（implicit=True）：frontmatter sources 与 target 里能解析到文档的引用。"""
    idx = _resolve_index(docs)
    edges: list[tuple[str, str, str]] = []
    for d in docs:
        refs = [("depends", r) for r in _as_list(d["fm"].get("depends"))]
        for row in cfg.get("dependencies") or []:
            if row.get("mount") == d["mount"] and row.get("path") == d["rel"]:
                refs += [("config", r) for r in _as_list(row.get("depends"))]
        if implicit:
            refs += [("sources", r) for r in _as_list(d["fm"].get("sources"))] + [("target", r) for r in _as_list(d["fm"].get("target"))]
        for src, ref in refs:
            ref = ref[len("path:"):] if ref.startswith("path:") else ref
            up = idx.get(ref) or idx.get(f"{d['mount']}:{ref}") or idx.get(ref.strip("[]"))
            if up and up["key"] != d["key"]:
                edges.append((d["key"], up["key"], src))
    return edges


def dependency_review(kp, implicit: bool = False, docs: list[dict] | None = None, times: dict | None = None,
                      cfg: dict | None = None) -> dict:
    """上游变更后，下游（含传递的下游）标“待复核”。不改任何文档。

    待复核 = 某个（传递）上游的最后修改时间晚于本文档的“已核时间”（取文档自己最后修改与最近一次 review_ack 的较大者）。
    """
    cfg = cfg or kp.load_config()
    docs = docs if docs is not None else load_docs(kp, cfg)
    times = times if times is not None else git_times(kp, cfg)
    acks = _acks(kp)
    by_key = {d["key"]: d for d in docs}
    edges = dependency_edges(kp, docs, cfg, implicit=implicit)
    ups: dict[str, list[tuple[str, str]]] = {}
    for down, up, src in edges:
        ups.setdefault(down, []).append((up, src))
    mt = {k: _mtime(k, times, kp, cfg) for k in by_key}

    def chain_changed(key: str, since: float, seen: set) -> tuple[str, float] | None:
        for up, _src in ups.get(key, []):
            if up in seen:
                continue
            seen.add(up)
            if mt.get(up, 0) > since:
                return up, mt[up]
            hit = chain_changed(up, since, seen)
            if hit:
                return hit
        return None

    pending = []
    for key, d in by_key.items():
        if key not in ups:
            continue
        since = max(mt.get(key, 0), acks.get(key, 0))
        hit = chain_changed(key, since, {key})
        if hit:
            direct = any(u == hit[0] for u, _ in ups[key])
            pending.append({"path": key, "title": d["title"], "changed_upstream": hit[0], "direct": direct,
                            "upstream_changed_at": _dt.datetime.fromtimestamp(hit[1]).astimezone().isoformat(timespec="seconds"),
                            "line": f"{d['rel']}：上游 {hit[0]} 在它最后一次修订之后变更过，{'直接' if direct else '经传递'}依赖，待复核"})
    rv = kp._rev() if hasattr(kp, "_rev") else None
    if rv:  # 撤销的修订在生效期间写出、只按时间窗圈到的文档：并入同一条待复核通道（开关 revision_lineage_cleanup 关时为空）
        have = {x["path"] for x in pending}
        pending += [x for x in rv.review_items(kp, cfg) if x["path"] not in have]
    return {"implicit": implicit, "docs": len(docs), "edges": len(edges), "declared_downstream": len(ups),
            "pending": sorted(pending, key=lambda x: x["path"])}


# --------------------------------------------------------------------------- I5 漂移检查

def _history_split(text: str) -> tuple[str, str]:
    i = text.find("\n" + HISTORY_HEADING)
    return (text, "") if i < 0 else (text[:i], text[i:])


def retired_tokens(kp, docs: list[dict]) -> list[dict]:
    """已退役的说法：状态为 superseded/stale 的整篇文档，以及“历史”区里已停用的规则条目编号。"""
    out = []
    for d in docs:
        if d["status"] in RETIRE_STATUSES or d["fm"].get("superseded_by"):
            toks = {d["rel"], Path(d["rel"]).stem}
            for k in ("id", "pitfall_id", "rule_id"):
                if d["fm"].get(k):
                    toks.add(str(d["fm"][k]))
            out.append({"kind": "doc", "owner": d["key"], "tokens": sorted(t for t in toks if len(t) >= 3),
                        "title": d["title"], "superseded_by": d["fm"].get("superseded_by") or None})
    live_ids: dict[str, set] = {}
    hist_ids: dict[str, str] = {}
    for d in docs:
        live, hist = _history_split(d["text"])
        for rid in re.findall(r"\[((?:[a-z]{1,3})-\d{2,3})\]", live):
            live_ids.setdefault(rid, set()).add(d["key"])
        for rid in re.findall(r"\[((?:[a-z]{1,3})-\d{2,3})\]", hist):
            hist_ids.setdefault(rid, d["key"])
    for rid, owner in hist_ids.items():
        if rid not in live_ids:  # 只在历史区出现 = 已停用或已合并
            out.append({"kind": "rule", "owner": owner, "tokens": [rid], "title": f"规则 {rid}", "superseded_by": None})
    return out


def drift_check(kp, docs: list[dict] | None = None, cfg: dict | None = None) -> dict:
    """现行文档把已退役的说法当现在时用：逐行报出。只读，不改文档。

    被报出的行：位于现行文档（非退役、非历史区）、点名了退役说法、且这一行没有“取代/已停用/历史/旧”这类历史语气。
    """
    cfg = cfg or kp.load_config()
    docs = docs if docs is not None else load_docs(kp, cfg)
    retired = retired_tokens(kp, docs)
    items = []
    for d in docs:
        if d["status"] in RETIRE_STATUSES or d["rel"].startswith(("raw/", "inbox/")):
            continue
        live, _hist = _history_split(d["text"])
        body = kp._strip_code(live)
        for r in retired:
            if r["owner"] == d["key"]:
                continue
            for tok in r["tokens"]:
                pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])")
                for n, line in enumerate(body.splitlines(), 1):
                    if pat.search(line) and not line.lstrip().startswith("#") and not HISTORICAL_WORDS.search(line):
                        items.append({"path": d["key"], "line_no": n, "retired": r["owner"], "token": tok, "kind": r["kind"],
                                      "superseded_by": r["superseded_by"], "text": line.strip()[:120],
                                      "line": f"{d['rel']}:{n}：现在时提到已退役的 {r['title']}（{tok}）"
                                              + (f"，应改指 {r['superseded_by']}" if r["superseded_by"] else "")})
                        break
                else:
                    continue
                break
    return {"docs": len(docs), "retired": len(retired), "items": items}


# --------------------------------------------------------------------------- I6 零结果分流

def zero_triage(kp, days: int = 30, rows: list[dict] | None = None, rescue_minutes: int = 30) -> dict:
    """把零结果与低置信（软零结果）查询分三类。只读回放审计日志。

    缺别名：之后同一宿主在窗口内读了某篇、或换说法查到了结果——说明库里有，只是这种问法没对上；给出补别名建议。
    缺内容：硬零结果且没有被救回——生成补写建议条目。
    最相近的也离题：低置信（向量相似度低于阈值）且没被救回——软零结果，单独记。
    """
    now = _dt.datetime.now().astimezone()
    since = now - _dt.timedelta(days=int(days))
    allrows = rows if rows is not None else kp._read_jsonl(kp.AUDIT_PATH, 100000)
    timed = []
    for r in allrows:
        t = kp._parse_at(r.get("at"))
        if t and t >= since:
            timed.append((t, r))
    timed.sort(key=lambda x: x[0])
    agent = lambda r: str(r.get("host") or "") not in ("console", "test", "schedule", "hook")  # noqa: E731
    out = {"missing_alias": [], "missing_content": [], "soft_zero": []}
    seen = set()
    for i, (t, r) in enumerate(timed):
        if r.get("kind") != "search" or not agent(r) or not r.get("query"):
            continue
        hard, soft = bool(r.get("zero")), bool(r.get("low_conf"))
        if not (hard or soft):
            continue
        key = (r.get("host"), r["query"])
        if key in seen:
            continue
        seen.add(key)
        rescue = None
        qt = set(kp.terms(r["query"]))
        for t2, r2 in timed[i + 1:]:
            if (t2 - t).total_seconds() > rescue_minutes * 60:
                break
            if r2.get("host") != r.get("host"):
                continue
            if r2.get("kind") == "read" and r2.get("path"):
                rescue = {"mount": r2.get("mount"), "path": r2["path"], "how": "read"}
                break
            if r2.get("kind") == "search" and r2.get("returned") and not r2.get("zero") and not r2.get("low_conf") and r2.get("top"):
                q2 = set(kp.terms(r2.get("query") or ""))
                if q2 and len(qt & q2) / len(qt | q2) >= 0.2:
                    mount, _, path = str(r2["top"][0]).partition(":")
                    rescue = {"mount": mount, "path": path, "how": "requery"}
                    break
        base = {"query": r["query"], "host": r.get("host"), "at": r.get("at")}
        if rescue:
            out["missing_alias"].append({**base, "suggest_alias": {"mount": rescue["mount"], "path": rescue["path"], "alias": r["query"]},
                                         "how": rescue["how"], "type": "hard" if hard else "soft"})
        elif hard:
            out["missing_content"].append({**base, "suggest_entry": {
                "title": re.sub(r"[？?。！!]+$", "", r["query"]).strip()[:40],
                "why": "查询零结果，之后也没有读到任何文档救场",
                "how": "确有内容价值时用 kb_propose 新建；先 kb_search 换两种说法确认真没有"}})
        else:
            out["soft_zero"].append({**base, "vec_top": r.get("vec_top"), "top": (r.get("top") or [])[:3]})
    out["counts"] = {k: len(v) for k, v in out.items()}
    out["window_days"] = days
    return out


# --------------------------------------------------------------------------- I3 使用信号

def doc_signals(kp, days: int = 90, rows: list[dict] | None = None, notes: list[dict] | None = None) -> dict:
    """文档生效之后的使用信号：被读（次数、宿主数、最近一次）、被纠正（kb_note 指向它的条数）、是否被撤销。只读汇总。"""
    allrows = rows if rows is not None else kp._read_jsonl(kp.AUDIT_PATH, 100000)
    since = _dt.datetime.now().astimezone() - _dt.timedelta(days=int(days))
    cfg = kp.load_config()
    if notes is None:
        try:
            notes = kp._meta_signals(Path(kp._primary(cfg)["path"]).expanduser(), since.isoformat())["notes"]
        except Exception as quiet_exc:
            _note_quiet("kb_governance.doc_signals", quiet_exc)
            notes = []
    undone = {r.get("commit") for r in allrows if r.get("action") == "undo" and r.get("ok")}
    docs: dict[str, dict] = {}
    for r in allrows:
        if r.get("action") == "accept" and r.get("target"):
            t = kp._parse_at(r.get("at"))
            if t and t >= since:
                docs[r["target"]] = {"path": r["target"], "kb_id": r.get("kb_id"), "accepted_at": r.get("at"), "mode": r.get("mode") or "new",
                                     "commit": r.get("commit"), "reads": 0, "hosts": [], "last_read": None, "corrections": 0,
                                     "undone": r.get("commit") in undone}
    by_id = {d["kb_id"]: d for d in docs.values() if d.get("kb_id")}
    for r in allrows:
        if r.get("kind") == "read" and r.get("action") == "kb_read" and str(r.get("host")) not in ("console", "test"):
            d = docs.get(r.get("path")) or by_id.get(r.get("kb_id"))
            if d and str(r.get("at") or "") >= str(d["accepted_at"]):
                d["reads"] += 1
                if r.get("host") and r["host"] not in d["hosts"]:
                    d["hosts"].append(r["host"])
                d["last_read"] = r.get("at")
    for n in notes or []:
        if n.get("kind") in ("correction", "conflict"):
            for ref in n.get("rules") or []:
                d = by_id.get(ref) or docs.get(ref)
                if d:
                    d["corrections"] += 1
    items = sorted(docs.values(), key=lambda d: (-d["corrections"], -d["reads"], d["path"]))
    return {"window_days": days, "items": items,
            "totals": {"docs": len(items), "read": sum(1 for d in items if d["reads"]), "corrected": sum(1 for d in items if d["corrections"]),
                       "never_read": sum(1 for d in items if not d["reads"]), "undone": sum(1 for d in items if d["undone"])}}


# --------------------------------------------------------------------------- I8 复核节奏（影子）

def review_cadence(kp, top: int | None = None, docs: list[dict] | None = None, times: dict | None = None,
                   now: float | None = None, cfg: dict | None = None, rows: list[dict] | None = None) -> dict:
    """按易变性分四级排复核优先级，只出“最该复核的 N 篇”。冷门不等于归档：被读次数只作很轻的同分排序。"""
    cfg = cfg or kp.load_config()
    g = gcfg(kp, cfg)
    top = int(top or g["cadence_top"])
    docs = docs if docs is not None else load_docs(kp, cfg)
    times = times if times is not None else git_times(kp, cfg)
    acks = _acks(kp)
    now = now if now is not None else time.time()
    reads: dict[str, int] = {}
    for r in (rows if rows is not None else kp._read_jsonl(kp.AUDIT_PATH, 100000)):
        if r.get("kind") == "read" and r.get("path"):
            k = f"{r.get('mount')}:{r['path']}"
            reads[k] = reads.get(k, 0) + 1
    scored = []
    levels = {"high": 0, "medium": 0, "low": 0, "timeless": 0}
    for d in docs:
        if d["status"] in RETIRE_STATUSES or d["rel"].startswith(("raw/", "inbox/")):
            continue
        vol = d["volatility"] if d["volatility"] in g["cadence_days"] else "medium"
        levels[vol] += 1
        last = max(_mtime(d["key"], times, kp, cfg), acks.get(d["key"], 0))
        age_days = max(0.0, (now - last) / 86400) if last else 9999.0
        ratio = age_days / float(g["cadence_days"][vol])
        scored.append({"path": d["key"], "title": d["title"], "level": vol, "labeled": bool(d["volatility"]),
                       "age_days": round(age_days, 1), "interval_days": g["cadence_days"][vol], "overdue_ratio": round(ratio, 3),
                       "reads": reads.get(d["key"], 0), "_s": ratio + 0.05 * math.log1p(reads.get(d["key"], 0))})
    scored.sort(key=lambda x: -x["_s"])
    for s in scored:
        s.pop("_s")
    return {"mode": "shadow", "levels": levels, "unlabeled": sum(1 for s in scored if not s["labeled"]),
            "overdue": sum(1 for s in scored if s["overdue_ratio"] >= 1), "top": scored[:top]}


# --------------------------------------------------------------------------- I7 矛盾扫描（需模型，默认关）

def contradiction_prompt(a: dict, b: dict) -> str:
    return ("下面是同一知识库里的两篇文档片段。判断它们对同一件事是否给出了互相冲突的结论或做法"
            "（只看事实性、规则性的冲突；表述不同、侧重点不同、一个更细都不算冲突）。\n"
            "只输出 JSON：{\"conflict\": true/false, \"claim_a\": \"...\", \"claim_b\": \"...\", \"reason\": \"一句话\"}\n\n"
            f"【A：{a['title']}】\n{a['body'][:1500]}\n\n【B：{b['title']}】\n{b['body'][:1500]}")


def default_judge(kp, cfg: dict) -> Callable[[str], dict]:
    """默认判官：走统一模型入口（后台优先级，受预算管控）。模型配置在 governance.contradiction_model。"""
    spec = gcfg(kp, cfg).get("contradiction_model") or {}

    def judge(prompt: str, opener=None) -> dict:
        import os
        import urllib.request
        try:
            from .llm_entry import call_model, chat_completions_url
        except ImportError:
            from llm_entry import call_model, chat_completions_url
        if not (spec.get("base_url") and spec.get("model")):
            raise ValueError("contradiction_model_not_configured")
        body = {"model": spec["model"], "messages": [{"role": "user", "content": prompt}], "temperature": 0,
                "max_tokens": 600, "response_format": {"type": "json_object"}}
        req = urllib.request.Request(chat_completions_url(spec["base_url"]), data=json.dumps(body, ensure_ascii=False).encode(),
                                     headers={"Authorization": "Bearer " + os.environ.get(spec.get("api_key_env") or "", ""),
                                              "Content-Type": "application/json"}, method="POST")
        with call_model(req, timeout=60, caller="kb_governance.contradiction", priority="background", opener=opener) as resp:
            answer = json.loads(resp.read())
        raw = str((((answer.get("choices") or [{}])[0]).get("message") or {}).get("content") or "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        return json.loads(raw)
    return judge


def contradiction_scan(kp, mode: str = "full", doc_key: str | None = None, judge: Callable[[str], dict] | None = None,
                       dry_run: bool = True, docs: list[dict] | None = None, cfg: dict | None = None) -> dict:
    """矛盾扫描。incremental：只查 doc_key 与相似文档；full：全库相似文档对。dry_run=True 只列要问的对，不调模型。

    候选对 = 同一挂载点内、归一化 4 字片段 Jaccard ≥ contradiction_min_overlap 的现行文档对（先便宜过滤，再花模型）。
    每次扫描最多问 contradiction_max_calls 次；超出的留到下次。判官异常（含预算暂停）就停下，已得结果保留。
    """
    cfg = cfg or kp.load_config()
    g = gcfg(kp, cfg)
    docs = [d for d in (docs if docs is not None else load_docs(kp, cfg)) if d["status"] not in RETIRE_STATUSES
            and not d["rel"].startswith(("raw/", "inbox/"))]
    sh = {d["key"]: _shingles(d["body"]) for d in docs}
    thr = float(g["contradiction_min_overlap"])
    pairs = []
    for i, a in enumerate(docs):
        if mode == "incremental" and a["key"] != doc_key and a["rel"] != doc_key:
            continue
        for b in docs:
            if a["key"] == b["key"] or a["mount"] != b["mount"]:
                continue
            if mode == "incremental" or a["key"] < b["key"]:
                s = _jaccard(sh[a["key"]], sh[b["key"]])
                if s >= thr:
                    pairs.append((s, a, b))
    pairs.sort(key=lambda x: -x[0])
    cap = int(g["contradiction_max_calls"])
    todo, deferred = pairs[:cap], max(0, len(pairs) - cap)
    out: dict[str, Any] = {"mode": mode, "dry_run": dry_run, "candidates": len(pairs), "calls": 0, "deferred": deferred,
                           "pairs": [{"a": a["key"], "b": b["key"], "overlap": round(s, 3)} for s, a, b in todo], "conflicts": [], "error": None}
    if dry_run:
        return out
    judge = judge or default_judge(kp, cfg)
    for s, a, b in todo:
        try:
            v = judge(contradiction_prompt(a, b))
        except Exception as error:  # 预算暂停、未配置、网络：停下，不重试
            out["error"] = f"{type(error).__name__}:{error}"[:200]
            break
        out["calls"] += 1
        if isinstance(v, dict) and v.get("conflict"):
            row = {"at": kp._now(), "a": a["key"], "b": b["key"], "overlap": round(s, 3), "claim_a": str(v.get("claim_a") or "")[:200],
                   "claim_b": str(v.get("claim_b") or "")[:200], "reason": str(v.get("reason") or "")[:200], "mode": mode}
            out["conflicts"].append(row)
            _append(_path(kp, "contradictions.jsonl"), row)
    kp.audit("ops", "contradiction_scan", mode=mode, calls=out["calls"], conflicts=len(out["conflicts"]), error=out["error"])
    return out


def incremental_hook(kp, accepted_path: str, mount: str) -> dict | None:
    """生效后的增量查：只在开关打开且配置了模型时才会真正问模型。任何失败都不影响提案生效。"""
    cfg = kp.load_config()
    g = gcfg(kp, cfg)
    if not g["contradiction_enabled"]:
        return None
    try:
        return contradiction_scan(kp, mode="incremental", doc_key=f"{mount}:{accepted_path}", dry_run=not g["contradiction_model"], cfg=cfg)
    except Exception as error:
        kp.audit("ops", "contradiction_scan", mode="incremental", error=str(error)[:200])
        return None


# --------------------------------------------------------------------------- I11 方法论质量五项度量

def method_quality(kp, days: int = 90) -> dict:
    """方法论质量五项度量的数据接口（看板另做）。每项 {value, n, basis}，没有数据时 value 为 None 并写明缺什么。

    1 有它没它的差值：任务级配对回放里“带知识库”与“不带”通过率之差（paired_summary）。
    2 跨项目复用率：近期被读文档里被 ≥2 个不同宿主读过的比例（审计日志没有项目字段，宿主是现有的最接近的代理）。
    3 不误伤邻近题：1 − “带了反而错”占配对任务的比例。
    4 规则密度：现行元认知条目数与每份文档上限的比，及每千字条目数。
    5 可追溯：现行条目里标了类别且有起源案例的比例；生效文档里写了 sources 的比例。
    """
    cfg = kp.load_config()
    out: dict[str, Any] = {"window_days": days, "at": kp._now()}
    try:
        paired = kp.paired_summary(days=days)
    except Exception as quiet_exc:
        _note_quiet("kb_governance.method_quality", quiet_exc)
        paired = {}
    counts = paired.get("counts") or {}
    total = sum(v for k, v in counts.items() if k != "inconclusive")
    if total:
        helps, hurts = counts.get("kb_helps", 0), counts.get("kb_hurts", 0)
        both_pass = counts.get("both_pass", 0)
        with_pass, without_pass = both_pass + helps, both_pass + hurts
        out["delta_with_vs_without"] = {"value": round((with_pass - without_pass) / total, 3), "n": total, "basis": "paired_replay"}
        out["no_collateral_damage"] = {"value": round(1 - hurts / total, 3), "n": total, "basis": "paired_replay kb_hurts"}
    else:
        out["delta_with_vs_without"] = {"value": None, "n": 0, "basis": "没有任务级配对回放结果（meta-replay.py --paired 先跑）"}
        out["no_collateral_damage"] = {"value": None, "n": 0, "basis": "同上"}
    since = _dt.datetime.now().astimezone() - _dt.timedelta(days=int(days))
    readers: dict[str, set] = {}
    for r in kp._read_jsonl(kp.AUDIT_PATH, 100000):
        t = kp._parse_at(r.get("at"))
        if r.get("kind") == "read" and r.get("path") and t and t >= since and str(r.get("host")) not in ("console", "test"):
            readers.setdefault(f"{r.get('mount')}:{r['path']}", set()).add(r.get("host"))
    out["cross_project_reuse"] = ({"value": round(sum(1 for h in readers.values() if len(h) >= 2) / len(readers), 3), "n": len(readers),
                                   "basis": "被 ≥2 个宿主读过的文档占比（宿主作项目的代理）"} if readers else
                                  {"value": None, "n": 0, "basis": "窗口内没有读取记录"})
    try:
        ledger = kp.rule_ledger(days=days)
        live = ledger["items"]
    except Exception as quiet_exc:
        _note_quiet("kb_governance.method_quality", quiet_exc)
        ledger, live = {"budget": {}}, []
    budget = int(((cfg.get("write") or {}).get("rule_budget")) or 0)
    per_doc = (ledger.get("budget") or {}).get("live") or {}
    if live:
        out["rule_density"] = {"value": round(max(per_doc.values()) / budget, 3) if budget and per_doc else None, "n": len(live),
                               "basis": f"最满的一份文档现行条目 / 上限 {budget}；各文档条数 {per_doc}"}
        traced = sum(1 for r in live if r.get("kind") != "unlabeled" and r.get("origin_case"))
        out["traceability"] = {"value": round(traced / len(live), 3), "n": len(live), "basis": "现行条目里“已标类别且有起源案例”的占比"}
    else:
        out["rule_density"] = {"value": None, "n": 0, "basis": "台账里没有现行条目"}
        out["traceability"] = {"value": None, "n": 0, "basis": "同上"}
    return out


# --------------------------------------------------------------------------- 汇总入口

def full_report(kp, implicit_deps: bool = True, days: int = 30) -> dict:
    """独立脚本与 kb_status 摘要用的整包只读报告。"""
    cfg = kp.load_config()
    docs = load_docs(kp, cfg)
    times = git_times(kp, cfg)
    return {"at": kp._now(), "docs": len(docs),
            "dependencies_explicit": dependency_review(kp, False, docs, times, cfg),
            "dependencies_implicit": dependency_review(kp, True, docs, times, cfg) if implicit_deps else None,
            "drift": drift_check(kp, docs, cfg), "zero_triage": zero_triage(kp, days),
            "cadence": review_cadence(kp, docs=docs, times=times, cfg=cfg), "doc_signals": doc_signals(kp, max(days, 90))}


def summary(report: dict) -> dict:
    return {"at": report["at"], "docs": report["docs"],
            "drift": len(report["drift"]["items"]),
            "pending_review_explicit": len(report["dependencies_explicit"]["pending"]),
            "pending_review_implicit": len((report.get("dependencies_implicit") or {}).get("pending") or []),
            "zero_triage": report["zero_triage"]["counts"], "cadence_overdue": report["cadence"]["overdue"]}


def dispatch(kp, what: str = "summary", **kw) -> dict:
    fns = {"merge_ledger": lambda: merge_ledger(kp, int(kw.get("limit") or 50)),
           "merge_undo": lambda: merge_undo(kp, str(kw.get("id") or ""), kw.get("host") or "console"),
           "review_ack": lambda: review_ack(kp, str(kw.get("mount") or ""), str(kw.get("path") or ""), kw.get("host") or "console", str(kw.get("note") or "")),
           "dependencies": lambda: dependency_review(kp, bool(kw.get("implicit"))),
           "drift": lambda: drift_check(kp),
           "zero_triage": lambda: zero_triage(kp, int(kw.get("days") or 30)),
           "signals": lambda: doc_signals(kp, int(kw.get("days") or 90)),
           "cadence": lambda: review_cadence(kp),
           "contradictions": lambda: contradiction_scan(kp, mode=kw.get("mode") or "full", doc_key=kw.get("doc_key"), dry_run=kw.get("dry_run", True)),
           "method_quality": lambda: method_quality(kp, int(kw.get("days") or 90)),
           "full_report": lambda: full_report(kp, days=int(kw.get("days") or 30)),
           "summary": lambda: summary(full_report(kp))}
    if what not in fns:
        return {"ok": False, "error": f"unknown_governance:{what}"}
    return {"ok": True, **fns[what]()}
