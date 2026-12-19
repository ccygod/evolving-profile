"""修订血缘：给自动生效的修订统一编号与生效时间窗，记下派生产物写入时的“当时生效的修订”，
撤销一条修订时沿血缘找出它的后代并分两档处理（R7 第 2 节第 1–2 条）。

为什么要有：只撤销规则本身不够——坏修订生效期间，系统按它写出的派生内容还在继续起作用。

概念
* 修订（revision）：一次自动生效、事后可撤销的改动。现在接入的是知识平面每一次生效（review_accept /
  融合修订 / 规则按条补丁 / 自动复盘，均可 review_undo）。编号形如 ``rev-<kind>-<YYYYmmddHHMMSS>-<6位>``，
  生效时间窗 = [effective_from, effective_to)，撤销时写 effective_to。
* 派生产物（artifact）：受修订影响的模块写出的内容。现在接入的是“知识平面生效的文档”（新文档与融合修订后的文档），
  键为 ``kb:<mount>:<rel>``，写入时记 ``active``（当时生效的修订编号集合）与 ``parents``（显式血缘：
  建在同一篇文档的生效修订之上，或正文 / 来源里点名了被修订文档的 kb_id）。只对新写入生效，不回填存量。
* 撤销一条修订时的后代：有显式血缘的（含传递）→ 标“待重建”：检索降权、注入时带说明、排入重建队列，
  原文与原始记录一律不删；只按“生效时间窗内、由受影响模块写入”圈到的 → 只标“待复核”，并入知识平面
  已有的待复核通道（kb_governance.dependency_review），不建人工待办。

开关（知识平面配置 ``revisions`` 段，缺省值在 DEFAULTS）：
* ``revision_lineage_cleanup``：默认 False。关着时撤销照旧，不打任何标记、检索不降权。
* 登记本身（registry 与 stamp）只在两个开关任一打开时进行（``recording_enabled``），全关时本模块不写任何文件。

存储（状态目录 ``knowledge-plane/revisions/``，只追加）：
  revisions.jsonl  修订事件：register / close / status
  lineage.jsonl    派生产物写入记录（stamp）
  marks.jsonl      待重建 / 待复核标记（mark / clear）
  rebuild-queue.jsonl  待重建队列
"""
from __future__ import annotations

import datetime as _dt
import difflib
import hashlib
import json
import re
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "revision_lineage_cleanup": False,  # 撤销时沿血缘处理后代（默认关）
    "revision_watch": "off",            # 新修订观察期：off / shadow（只记录会不会回滚）/ on（真回滚）。见 revision_watch.py
    "demote_factor": 0.3,               # 待重建文档在知识库检索里的分数乘数
    "window_affects": ["kb_propose"],   # 知识平面修订影响到的写入模块（时间窗圈定用）
}

DIR = "revisions"
REVISIONS = "revisions.jsonl"
LINEAGE = "lineage.jsonl"
MARKS = "marks.jsonl"
QUEUE = "rebuild-queue.jsonl"
KB_ID_RE = re.compile(r"\bkb-(?:\d{8}-\d{3}|meta-\d{3})\b")
HISTORY_HEAD = "\n## 历史"
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
FM_RE = re.compile(r"^---\s*\n.*?\n---\s*\n?", re.S)

# 撤销原因：由 revision_watch 在自动回滚前设置，review_undo 里的钩子读它（手动撤销时为空 = manual）
_UNDO_REASON: dict[str, str] = {}


# --------------------------------------------------------------------------- 配置与小工具

def rcfg(cfg: dict | None) -> dict:
    out = json.loads(json.dumps(DEFAULTS))
    for k, v in ((cfg or {}).get("revisions") or {}).items():
        out[k] = v
    return out


def watch_mode(cfg: dict | None) -> str:
    v = str(rcfg(cfg).get("revision_watch") or "off").strip().lower()
    return v if v in ("off", "shadow", "on") else "off"


def cleanup_enabled(cfg: dict | None) -> bool:
    return bool(rcfg(cfg).get("revision_lineage_cleanup"))


def recording_enabled(cfg: dict | None) -> bool:
    return cleanup_enabled(cfg) or watch_mode(cfg) != "off"


def now_dt() -> _dt.datetime:
    return _dt.datetime.now().astimezone()


def iso(d: _dt.datetime) -> str:
    return d.isoformat(timespec="seconds")


def parse(v: Any) -> _dt.datetime | None:
    s = str(v or "").strip()
    if not s:
        return None
    try:
        d = _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.astimezone()


def _dir(kp) -> Path:
    return Path(kp.KP_ROOT) / DIR


def _append(kp, name: str, row: dict) -> None:
    p = _dir(kp) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _rows(kp, name: str, limit: int = 200000) -> list[dict]:
    p = _dir(kp) / name
    try:
        lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            v = json.loads(line)
        except ValueError:
            continue
        if isinstance(v, dict):
            out.append(v)
    return out


def artifact_key(mount: str, rel: str) -> str:
    return f"kb:{mount}:{rel}"


def change_fingerprint(old_text: str, new_text: str) -> str:
    """一次改动的指纹：新增行（去掉“历史”区、日期、空白）排序后取哈希。同一改动再提一次得到同一指纹，用于“近期不再重提”。"""
    def live(t: str) -> list[str]:
        t = FM_RE.sub("", str(t or ""), count=1)  # frontmatter 不算（融合修订会把来源与理由并进去，每次都不同）
        return [re.sub(r"\s+", "", DATE_RE.sub("", l)) for l in t.split(HISTORY_HEAD, 1)[0].splitlines()]
    added = sorted({l[2:] for l in difflib.ndiff(live(old_text), live(new_text)) if l.startswith("+ ") and l[2:]})
    return hashlib.sha1("\n".join(added).encode("utf-8")).hexdigest()[:16] if added else ""


# --------------------------------------------------------------------------- 修订登记

def new_rev_id(kind: str, ref: str, at: _dt.datetime) -> str:
    return f"rev-{kind}-{at.strftime('%Y%m%d%H%M%S')}-{hashlib.sha1((ref + iso(at)).encode()).hexdigest()[:6]}"


def register(kp, *, kind: str, module: str, target: str, commit: str = "", undo: dict | None = None,
             affects: list[str] | None = None, cls: str | None = None, fingerprint: str = "", refs: list[str] | None = None,
             title: str = "", host: str = "", at: _dt.datetime | None = None) -> dict:
    """登记一条已生效的修订。target = 受修订的对象（文档键）；undo = 撤销方式，如 {"type": "review_undo", "commit": c}。"""
    at = at or now_dt()
    rev = {"rev": new_rev_id(kind, f"{target}|{commit}", at), "kind": kind, "module": module, "target": target,
           "commit": commit, "undo": undo or {}, "affects": list(affects or []), "cls": cls or target,
           "fingerprint": fingerprint, "refs": sorted(set(refs or [])), "title": title[:120], "host": host,
           "effective_from": iso(at)}
    _append(kp, REVISIONS, {"at": iso(at), "event": "register", **rev})
    return rev


def close(kp, rev_id: str, reason: str, at: _dt.datetime | None = None, **extra) -> None:
    at = at or now_dt()
    _append(kp, REVISIONS, {"at": iso(at), "event": "close", "rev": rev_id, "reason": reason, **extra})


def set_status(kp, rev_id: str, status: str, at: _dt.datetime | None = None, **extra) -> None:
    _append(kp, REVISIONS, {"at": iso(at or now_dt()), "event": "status", "rev": rev_id, "status": status, **extra})


def load(kp) -> dict[str, dict]:
    """折叠事件 → {rev: 当前状态}。status：active（生效中）/ closed（已撤销）；watch 状态另见 revision_watch。"""
    out: dict[str, dict] = {}
    for r in _rows(kp, REVISIONS):
        rid = r.get("rev")
        if not rid:
            continue
        ev = r.get("event")
        if ev == "register":
            out[rid] = {k: v for k, v in r.items() if k not in ("event", "at")}
            out[rid].update(status="active", effective_to=None)
        elif rid in out and ev == "close":
            if not out[rid].get("effective_to"):
                out[rid].update(status="closed", effective_to=r.get("at"), close_reason=r.get("reason"),
                                **{k: v for k, v in r.items() if k not in ("event", "at", "rev", "reason")})
        elif rid in out and ev == "status":
            out[rid].setdefault("history", []).append({"at": r.get("at"), "status": r.get("status")})
            out[rid]["last_status"] = r.get("status")
    return out


def find_by_commit(revs: dict[str, dict], commit: str) -> list[dict]:
    c = str(commit or "")
    return [r for r in revs.values() if c and r.get("commit") and (str(r["commit"]).startswith(c) or c.startswith(str(r["commit"])))]


def active_at(revs: dict[str, dict], at: _dt.datetime) -> list[dict]:
    out = []
    for r in revs.values():
        f, t = parse(r.get("effective_from")), parse(r.get("effective_to"))
        if f and f <= at and (t is None or at < t):
            out.append(r)
    return out


# --------------------------------------------------------------------------- 派生产物写入记录

def stamp(kp, *, artifact: str, artifact_kind: str, module: str, refs: list[str] | None = None, parents: list[str] | None = None,
          commit: str = "", rev: str = "", at: _dt.datetime | None = None, revs: dict | None = None) -> dict:
    """记一条派生产物写入：当时生效的修订集合 + 显式血缘。
    显式血缘 = 调用方给的 parents ∪ 当时生效、且 target 就是这件产物（建在它之上）或被 refs 点名（kb_id / 文档键）的修订。"""
    at = at or now_dt()
    revs = revs if revs is not None else load(kp)
    act = active_at(revs, at)
    refset = set(refs or [])
    explicit = set(parents or [])
    for r in act:
        if r.get("rev") == rev:
            continue
        if r.get("target") == artifact or (refset & ({r.get("target")} | set(r.get("refs") or []))):
            explicit.add(r["rev"])
    row = {"at": iso(at), "artifact": artifact, "artifact_kind": artifact_kind, "module": module, "commit": commit, "rev": rev,
           "active": sorted(r["rev"] for r in act if r.get("rev") != rev), "parents": sorted(explicit), "refs": sorted(refset)}
    _append(kp, LINEAGE, row)
    return row


def descendants(kp, rev_id: str, revs: dict | None = None, stamps: list[dict] | None = None,
                cfg: dict | None = None) -> dict:
    """一条修订的后代。explicit：沿 parents 传递（产物同时是另一条修订时继续往下追）；
    window：生效时间窗内、由受影响模块写入、又不在 explicit 里的产物。同一产物只按最强一档算一次。"""
    revs = revs if revs is not None else load(kp)
    stamps = stamps if stamps is not None else _rows(kp, LINEAGE)
    root = revs.get(rev_id)
    if not root:
        return {"found": False, "explicit": [], "window": []}
    explicit: dict[str, dict] = {}
    frontier, seen = [rev_id], {rev_id}
    depth = 0
    while frontier and depth < 10:
        nxt = []
        for rid in frontier:
            for s in stamps:
                if rid in (s.get("parents") or []):
                    key = s["artifact"]
                    if key not in explicit:
                        explicit[key] = {**s, "via": rid, "depth": depth + 1}
                    child = s.get("rev")
                    if child and child not in seen:
                        seen.add(child)
                        nxt.append(child)
        frontier, depth = nxt, depth + 1
    f, t = parse(root.get("effective_from")), parse(root.get("effective_to")) or now_dt()
    affects = list(root.get("affects") or rcfg(cfg).get("window_affects") or [])
    window: dict[str, dict] = {}
    for s in stamps:
        at = parse(s.get("at"))
        key = s.get("artifact")
        if not at or not f or key in explicit or key == root.get("target") or s.get("rev") == rev_id:
            continue
        if f <= at < t and any(str(s.get("module") or "").startswith(m) for m in affects):
            window.setdefault(key, s)
    return {"found": True, "revision": root, "explicit": list(explicit.values()), "window": list(window.values())}


def preview(kp, rev_id: str, cfg: dict | None = None) -> dict:
    """只读预演：撤销这条修订时会影响多少后代、各是什么类别。不写任何文件。"""
    d = descendants(kp, rev_id, cfg=cfg)
    if not d["found"]:
        return {"ok": False, "error": "revision_not_found", "rev": rev_id}

    def by_kind(items):
        out: dict[str, int] = {}
        for s in items:
            out[s.get("artifact_kind") or "unknown"] = out.get(s.get("artifact_kind") or "unknown", 0) + 1
        return out
    r = d["revision"]
    return {"ok": True, "rev": rev_id, "kind": r.get("kind"), "target": r.get("target"), "status": r.get("status"),
            "effective_from": r.get("effective_from"), "effective_to": r.get("effective_to"),
            "explicit": {"count": len(d["explicit"]), "by_kind": by_kind(d["explicit"]), "items": [s["artifact"] for s in d["explicit"]][:50]},
            "window": {"count": len(d["window"]), "by_kind": by_kind(d["window"]), "items": [s["artifact"] for s in d["window"]][:50]},
            "would": {"rebuild": len(d["explicit"]), "review": len(d["window"])},
            "cleanup_enabled": cleanup_enabled(cfg), "changes": "none"}


# --------------------------------------------------------------------------- 标记与两档处理

def marks(kp) -> dict[str, dict]:
    """当前有效的标记：{产物键: {state: rebuild|review, rev, at, reason}}。
    同一产物在标记之后又有新的写入（stamp）= 已重建 / 已复核，标记失效。"""
    cur: dict[str, dict] = {}
    for m in _rows(kp, MARKS):
        key = m.get("artifact")
        if not key:
            continue
        if m.get("event") == "clear":
            cur.pop(key, None)
        else:
            old = cur.get(key)
            if not old or (old.get("state") == "review" and m.get("state") == "rebuild"):
                cur[key] = m
    if cur:
        last_write: dict[str, _dt.datetime] = {}
        for s in _rows(kp, LINEAGE):
            at = parse(s.get("at"))
            if at and (s.get("artifact") not in last_write or at > last_write[s["artifact"]]):
                last_write[s["artifact"]] = at
        for key in list(cur):
            mt, wt = parse(cur[key].get("at")), last_write.get(key)
            if mt and wt and wt > mt:
                cur.pop(key, None)
    return cur


def cleanup(kp, rev_id: str, cfg: dict | None = None, reason: str = "", at: _dt.datetime | None = None) -> dict:
    """撤销后处理后代（开关 revision_lineage_cleanup，默认关；关着时什么都不写）。"""
    cfg = cfg if cfg is not None else kp.load_config()
    if not cleanup_enabled(cfg):
        return {"enabled": False}
    at = at or now_dt()
    d = descendants(kp, rev_id, cfg=cfg)
    if not d["found"]:
        return {"enabled": True, "found": False}
    for s in d["explicit"]:
        _append(kp, MARKS, {"at": iso(at), "event": "mark", "artifact": s["artifact"], "artifact_kind": s.get("artifact_kind"),
                            "state": "rebuild", "rev": rev_id, "via": s.get("via"), "reason": reason[:200]})
        _append(kp, QUEUE, {"at": iso(at), "artifact": s["artifact"], "rev": rev_id, "commit": s.get("commit")})
    for s in d["window"]:
        _append(kp, MARKS, {"at": iso(at), "event": "mark", "artifact": s["artifact"], "artifact_kind": s.get("artifact_kind"),
                            "state": "review", "rev": rev_id, "reason": reason[:200]})
    kp.audit("write", "revision_lineage_cleanup", rev=rev_id, rebuild=len(d["explicit"]), review=len(d["window"]))
    return {"enabled": True, "found": True, "rebuild": len(d["explicit"]), "review": len(d["window"])}


def rebuild_queue(kp) -> list[dict]:
    """仍待重建的产物（标记还有效的才算）。"""
    live = {k for k, v in marks(kp).items() if v.get("state") == "rebuild"}
    out, seen = [], set()
    for q in _rows(kp, QUEUE):
        if q.get("artifact") in live and q["artifact"] not in seen:
            seen.add(q["artifact"])
            out.append(q)
    return out


def review_items(kp, cfg: dict | None = None) -> list[dict]:
    """并入 dependency_review 的待复核条目（开关关时为空）。格式对齐 kb_governance.dependency_review 的 pending。"""
    if not cleanup_enabled(cfg if cfg is not None else kp.load_config()):
        return []
    out = []
    for key, m in sorted(marks(kp).items()):
        if m.get("state") != "review":
            continue
        _, _, rest = key.partition(":")
        mount, _, rel = rest.partition(":")
        out.append({"path": f"{mount}:{rel}", "title": rel, "changed_upstream": m.get("rev"), "direct": False,
                    "upstream_changed_at": m.get("at"), "source": "revision_lineage",
                    "line": f"{rel}：写于修订 {m.get('rev')} 生效期间，该修订已撤销，待复核"})
    return out


def search_adjust(kp, cfg: dict | None) -> dict[str, tuple[float, str]]:
    """检索用：{"mount:rel": (分数乘数, 说明)}。开关关或没有标记时返回空字典（检索与之前逐字一致）。"""
    if not cleanup_enabled(cfg):
        return {}
    factor = float(rcfg(cfg).get("demote_factor") or 0.3)
    out = {}
    for key, m in marks(kp).items():
        _, _, rest = key.partition(":")
        if m.get("state") == "rebuild":
            out[rest] = (factor, f"这篇写于修订 {m.get('rev')} 生效期间并直接依据它，该修订已撤销，待按现行版本重建；引用前先核对")
        else:
            out[rest] = (1.0, f"这篇写于修订 {m.get('rev')} 生效期间，该修订已撤销，待复核")
    return out


# --------------------------------------------------------------------------- 知识平面钩子

def _git_text(kp, root: str, spec: str) -> str:
    try:
        res = kp._git(root, "show", spec)
        return res.stdout if res.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def classify(kp, inbox_rel: str, res: dict, host: str, body: str) -> str:
    if "自动复盘" in str(inbox_rel):
        return "kb_auto_reflect"
    if res.get("mode") == "merge":
        return "kb_rule_revision" if kp.rule_ids(kp.parse_frontmatter(body)[1]) else "kb_doc_merge"
    return "kb_doc_new"


def after_accept(kp, m: dict, inbox_rel: str, res: dict, host: str, cfg: dict | None = None) -> dict | None:
    """知识平面一次生效之后：先按“当时生效的修订”给这篇产物记写入，再把这次生效登记成一条修订；观察开着时排入观察。"""
    cfg = cfg if cfg is not None else kp.load_config()
    if not recording_enabled(cfg) or not res.get("ok") or not res.get("commit"):
        return None
    commit, target = str(res["commit"]), str(res.get("target") or "")
    root = m["path"]
    new = _git_text(kp, root, f"{commit}:{target}")
    old = _git_text(kp, root, f"{commit}^:{target}") if res.get("mode") == "merge" else ""
    fm = kp.parse_frontmatter(new)[0] if new else {}
    refs = set(KB_ID_RE.findall(new))
    kb_id = str(res.get("kb_id") or fm.get("id") or "")
    refs.discard(kb_id)
    key = artifact_key(m["id"], target)
    kind = classify(kp, inbox_rel, res, host, new)
    revs = load(kp)
    at = now_dt()
    rev = register(kp, kind=kind, module=f"knowledge_plane:{host}", target=key, commit=commit,
                   undo={"type": "review_undo", "commit": commit}, affects=list(rcfg(cfg)["window_affects"]),
                   fingerprint=change_fingerprint(old, new), refs=[kb_id] if kb_id else [], title=Path(inbox_rel).name, host=host, at=at)
    stamp(kp, artifact=key, artifact_kind="kb_doc", module=f"kb_propose:{host}", refs=sorted(refs), commit=commit, rev=rev["rev"],
          at=at, revs=revs)
    _watch().on_register(kp, rev, cfg)
    return rev


def _watch():
    try:
        from . import revision_watch as rw  # type: ignore
    except ImportError:
        import revision_watch as rw  # type: ignore
    return rw


def undo_window_floor(kp, cfg: dict, commit: str) -> float:
    """观察中 / 排队中的修订：撤销窗口至少放到观察期结束（watch_days + 1 天），否则 0（不改原窗口）。"""
    if watch_mode(cfg) == "off":
        return 0.0
    rw = _watch()
    for r in find_by_commit(load(kp), commit):
        if r.get("status") == "active" and r.get("last_status") in (rw.WATCHING, rw.QUEUED, rw.SHADOW_FLAG):
            return (float(rw.wcfg(cfg)["watch_days"]) * 2 + 1) * 24
    return 0.0


def on_undone(kp, commits: list[str], host: str = "", cfg: dict | None = None) -> list[dict]:
    """撤销钩子（review_undo / merge_undo 成功后调用）：关闭对应修订的生效时间窗，按开关处理后代。幂等。"""
    cfg = cfg if cfg is not None else kp.load_config()
    if not recording_enabled(cfg):
        return []
    revs = load(kp)
    out = []
    for c in commits:
        for r in find_by_commit(revs, c):
            if r.get("status") == "closed":
                continue
            reason = _UNDO_REASON.get(r["rev"]) or f"undo:{host or 'unknown'}"  # 手动撤销记撤销方（console / ep 自动复盘的黄金题撤销等）
            close(kp, r["rev"], reason, host=host)
            out.append({"rev": r["rev"], "reason": reason, "cleanup": cleanup(kp, r["rev"], cfg, reason=reason)})
    return out
