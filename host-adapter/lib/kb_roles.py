"""知识库“角色”解析：把元认知文档、说明书、防退化通则、证据文档从配置里按角色找出来。

代码里不写任何具体库名与文档编号。解析顺序（先到先得）：

1. 配置 ``roles``（知识平面 config.json 顶层）：
   ``{"guide": {"mount": ID, "kb_id"|"path": ...}, "anti_regression": {...},
     "extra_meta_docs": [{"mount", "kb_id"|"path", "role"}], "evidence_docs": [{"kb_id", "topic"}]}``
2. 文档 frontmatter 的 ``kb_role: guide | anti_regression | evidence``（起步模板就这么标）。
3. 约定兜底（老库不补配置也能解析）：
   - 说明书：主库 ``rules_docs`` 里带编号条目的文档；或主库里条目编号前缀为 ``g-`` 的文档；
   - 防退化通则：主库里文件名含“防退化 / anti-regression”且带编号条目的文档；或条目前缀为 ``r-`` 的文档；
   - 参考库自己的演进规范：参考库 ``rules_docs`` 里文件名含“防退化 / 演进规范 / anti-regression”的文档（按该库自己的流程修订）；
   - 证据文档：两份元认知文档里引用到的、主库里存在的其他文档编号（最多 EVIDENCE_MAX 篇）。
   ``raw/``、``inbox/`` 与隐藏目录一律不参与约定匹配。

解析不到的角色记进 ``missing``，各功能据此降级并说明缺什么，不抛异常、不指向不存在的文档。
本模块只读文件，不写任何东西；不依赖 knowledge_plane，flywheel 侧脚本也能直接用。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

ROLE_LABELS = {
    "guide": "怎么沉淀、提炼、读取（飞轮的主要修订对象）",
    "anti_regression": "怎么防止越改越差（修订元认知时的底线）",
}
ROLE_TITLES = {"guide": "沉淀与提炼说明书", "anti_regression": "防退化通则"}
FIX_HINTS = {
    "primary": "还没有主库：运行 `ep kb-init <目录>` 生成起步主库，或在控制台「知识库 → 设置」里添加一个 role=primary 的挂载点。",
    "guide": "在主库里放一份带编号条目（- [g-01] …）的说明书，并在 frontmatter 写 `kb_role: guide`；或在配置 roles.guide 里指明 {mount, kb_id|path}。`ep kb-init <主库目录>` 会补上起步版。",
    "anti_regression": "在主库里放一份带编号条目（- [r-01] …）的防退化通则，并在 frontmatter 写 `kb_role: anti_regression`；或在配置 roles.anti_regression 里指明。`ep kb-init <主库目录>` 会补上起步版。",
}
EVIDENCE_MAX = 15
NOT_EVIDENCE_TYPES = {"index", "moc", "hub", "log"}  # 目录、索引页不算修订依据
SCAN_MAX_FILES = 6000
HEAD_BYTES = 6000
SKIP_TOP = ("raw/", "inbox/")
ANTI_NAME_RE = re.compile(r"(防退化|anti[-_ ]?regression)", re.I)
REF_RULES_NAME_RE = re.compile(r"(防退化|演进规范|anti[-_ ]?regression)", re.I)
GUIDE_NAME_RE = re.compile(r"(说明书|curation[-_ ]?guide)", re.I)
AGENT_ENTRY_NAMES = {"agents.md", "claude.md", "gemini.md", "readme.md"}
RULE_ENTRY_RE = re.compile(r"^(\s*)(?:[-*]|\d+\.)\s+(?:\*\*)?\[([a-z]{1,3})-(\d{2,3})\](?:\*\*)?\s?", re.M)
KBID_RE = re.compile(r"\bkb-[0-9a-z]+(?:-[0-9a-z]+)+\b")
FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.S)
HISTORY_RE = re.compile(r"^## (历史|History)\b.*$", re.M)

_CACHE: dict[str, tuple[float, dict]] = {}
CACHE_TTL_S = 30.0


def _fm(text: str) -> dict:
    m = FM_RE.match(text)
    out: dict[str, Any] = {}
    if not m:
        return out
    key = None
    for raw in m.group(1).splitlines():
        if raw.lstrip().startswith("- ") and key:
            out.setdefault(key, [])
            if isinstance(out[key], list):
                out[key].append(raw.strip()[2:].strip().strip("'\""))
            continue
        if ":" in raw and not raw.startswith(" "):
            key, value = raw.split(":", 1)
            key = key.strip()
            value = value.split(" #", 1)[0].strip().strip("'\"")
            out[key] = value if value else None
    return out


def _title(text: str, rel: str) -> str:
    body = FM_RE.sub("", text, count=1)
    return next((l[2:].strip() for l in body.splitlines() if l.startswith("# ")), Path(rel).stem)


def _live_body(text: str) -> str:
    body = FM_RE.sub("", text, count=1)
    m = HISTORY_RE.search(body)
    return body[:m.start()] if m else body


def rule_prefixes(text: str) -> set[str]:
    return {m.group(2) for m in RULE_ENTRY_RE.finditer(_live_body(text))}


def _mounts(cfg: dict) -> list[dict]:
    return [m for m in (cfg.get("mounts") or []) if m.get("enabled", True) and m.get("id") and m.get("path")]


def primary_mount(cfg: dict) -> dict | None:
    ms = _mounts(cfg)
    return next((m for m in ms if m.get("role") == "primary"), ms[0] if ms else None)


def _skip(rel: str) -> bool:
    return rel.startswith(SKIP_TOP) or any(p.startswith(".") for p in rel.split("/"))


def _scan(mount: dict) -> list[dict]:
    """主库里每篇 .md 的 frontmatter 摘要（只读文件头）。"""
    root = Path(str(mount["path"])).expanduser()
    out: list[dict] = []
    if not root.is_dir():
        return out
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        rel_dir = "" if rel_dir == "." else rel_dir
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d != "node_modules")
        for name in sorted(filenames):
            if not name.endswith(".md"):
                continue
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if _skip(rel):
                continue
            n += 1
            if n > SCAN_MAX_FILES:
                return out
            try:
                with open(root / rel, "r", encoding="utf-8", errors="ignore") as fh:
                    head = fh.read(HEAD_BYTES)
            except OSError:
                continue
            fm = _fm(head)
            out.append({"rel": rel, "kb_id": str(fm.get("id") or ""), "kb_role": str(fm.get("kb_role") or "").strip().lower(),
                        "type": str(fm.get("type") or "").strip().lower(), "head": head})
    return out


def _read(root: Path, rel: str) -> str | None:
    try:
        return (root / rel).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _doc(mount: dict, rel: str, text: str, source: str, key: str | None = None) -> dict:
    fm = _fm(text)
    out = {"mount": mount["id"], "kb_id": str(fm.get("id") or ""), "path": rel, "title": _title(text, rel), "source": source}
    if key:
        out["key"] = key
    return out


def _by_spec(cfg: dict, spec: Any, docs_by_mount: dict) -> tuple[dict, str, str] | None:
    """配置里的 {mount, kb_id|path} → (mount, rel, text)。找不到返回 None。"""
    if not isinstance(spec, dict):
        return None
    mounts = {m["id"]: m for m in _mounts(cfg)}
    mid = spec.get("mount")
    cands = [mounts[mid]] if mid in mounts else list(mounts.values())
    for m in cands:
        root = Path(str(m["path"])).expanduser()
        if spec.get("path"):
            rel = str(spec["path"]).lstrip("/")
            text = _read(root, rel)
            if text is not None:
                return m, rel, text
        elif spec.get("kb_id"):
            for d in docs_by_mount(m):
                if d["kb_id"] == spec["kb_id"]:
                    text = _read(root, d["rel"])
                    if text is not None:
                        return m, d["rel"], text
    return None


def resolve(cfg: dict, use_cache: bool = True) -> dict:
    """按角色解析元认知相关文档。返回结构见模块说明；永不抛异常（异常记进 missing）。"""
    try:
        key = json.dumps({"m": cfg.get("mounts"), "r": cfg.get("roles"), "t": _tree_stamp(cfg)}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        key = str(id(cfg))
    now = time.time()
    if use_cache and key in _CACHE and now - _CACHE[key][0] < CACHE_TTL_S:
        return json.loads(json.dumps(_CACHE[key][1]))
    try:
        res = _resolve(cfg)
    except Exception as error:  # 解析失败不能拖垮调用方
        res = {"primary": None, "guide": None, "anti_regression": None, "meta_docs": [], "evidence_docs": [],
               "missing": [{"role": "roles", "why": f"角色解析出错：{error}", "fix": "检查知识平面配置的 mounts / roles"}]}
    _CACHE[key] = (now, res)
    return json.loads(json.dumps(res))


def _tree_stamp(cfg: dict) -> list:
    """缓存键的一部分：各库根目录与一级子目录的修改时间（增删文件会变）。"""
    out = []
    for m in _mounts(cfg):
        root = Path(str(m["path"])).expanduser()
        try:
            out.append(root.stat().st_mtime_ns)
            out += [p.stat().st_mtime_ns for p in sorted(root.iterdir()) if p.is_dir() and not p.name.startswith(".")]
        except OSError:
            out.append(None)
    return out


def clear_cache() -> None:
    _CACHE.clear()


def _resolve(cfg: dict) -> dict:
    roles_cfg = cfg.get("roles") if isinstance(cfg.get("roles"), dict) else {}
    prim = primary_mount(cfg)
    scans: dict[str, list[dict]] = {}

    def docs_of(m: dict) -> list[dict]:
        if m["id"] not in scans:
            scans[m["id"]] = _scan(m)
        return scans[m["id"]]

    out: dict[str, Any] = {"primary": ({"id": prim["id"], "name": prim.get("name") or prim["id"], "path": prim["path"]} if prim else None),
                           "guide": None, "anti_regression": None, "meta_docs": [], "evidence_docs": [], "missing": []}
    if not prim:
        out["missing"].append({"role": "primary", "why": "还没有挂载任何知识库", "fix": FIX_HINTS["primary"]})
        return out
    proot = Path(str(prim["path"])).expanduser()
    if not proot.is_dir():
        out["missing"].append({"role": "primary", "why": f"主库路径不可用：{prim['path']}", "fix": FIX_HINTS["primary"]})
        return out

    for role in ("guide", "anti_regression"):
        hit = _by_spec(cfg, roles_cfg.get(role), docs_of)
        if hit:
            out[role] = _doc(hit[0], hit[1], hit[2], "config")
            continue
        if roles_cfg.get(role):
            out["missing"].append({"role": role, "why": f"配置 roles.{role} 指向的文档不存在：{json.dumps(roles_cfg.get(role), ensure_ascii=False)}",
                                   "fix": FIX_HINTS[role]})
        d = next((d for d in docs_of(prim) if d["kb_role"] == role), None)
        if d:
            text = _read(proot, d["rel"]) or d["head"]
            out[role] = _doc(prim, d["rel"], text, "frontmatter")
            continue
        out[role] = _convention(prim, proot, role, docs_of(prim))
    # 同一篇不能身兼两职
    if out["guide"] and out["anti_regression"] and out["guide"]["path"] == out["anti_regression"]["path"]:
        out["anti_regression"] = None
    for role in ("guide", "anti_regression"):
        if out[role]:
            out["meta_docs"].append({**out[role], "key": role, "role": ROLE_LABELS[role], "revise": "auto"})
        elif not any(x["role"] == role for x in out["missing"]):
            out["missing"].append({"role": role, "why": f"主库里找不到{ROLE_TITLES[role]}", "fix": FIX_HINTS[role]})

    # 参考库自己的演进规范：只登记，按各库自己的流程修订
    for m in _mounts(cfg):
        if m["id"] == prim["id"]:
            continue
        root = Path(str(m["path"])).expanduser()
        for rel in m.get("rules_docs") or []:
            if REF_RULES_NAME_RE.search(Path(str(rel)).name):
                text = _read(root, str(rel))
                if text is not None:
                    out["meta_docs"].append({**_doc(m, str(rel), text, "convention"), "key": "reference",
                                             "role": f"{m.get('name') or m['id']} 的演进规范（按该库自己的流程修订）", "revise": "own_process"})
    for spec in roles_cfg.get("extra_meta_docs") or []:
        hit = _by_spec(cfg, spec, docs_of)
        if hit and not any(x["mount"] == hit[0]["id"] and x["path"] == hit[1] for x in out["meta_docs"]):
            own = hit[0]["id"] != prim["id"] or hit[0].get("write_mode") == "own_process"
            out["meta_docs"].append({**_doc(hit[0], hit[1], hit[2], "config"), "key": "reference" if own else "extra",
                                     "role": str(spec.get("role") or "元认知文档"), "revise": "own_process" if own else "auto"})

    out["evidence_docs"] = _evidence(cfg, roles_cfg, prim, proot, out, docs_of)
    return out


def _convention(prim: dict, root: Path, role: str, docs: list[dict]) -> dict | None:
    rules_docs = [str(r) for r in (prim.get("rules_docs") or [])]
    want_prefix = "g" if role == "guide" else "r"
    name_re = GUIDE_NAME_RE if role == "guide" else ANTI_NAME_RE
    texts: dict[str, str] = {}

    def text(rel: str) -> str:
        if rel not in texts:
            texts[rel] = _read(root, rel) or ""
        return texts[rel]

    def numbered(rel: str) -> bool:
        return bool(rule_prefixes(text(rel)))

    order: list[str] = []
    if role == "guide":
        order += [r for r in rules_docs if Path(r).name.lower() not in AGENT_ENTRY_NAMES and not _skip(r)]
    order += [d["rel"] for d in docs if name_re.search(Path(d["rel"]).name)]
    for rel in order:
        if (root / rel).is_file() and numbered(rel) and (role != "guide" or not ANTI_NAME_RE.search(Path(rel).name)):
            return _doc(prim, rel, text(rel), "convention")
    # 最后按条目编号前缀：g- 是说明书，r- 是防退化通则
    for d in docs:
        if "[" not in d["head"] and len(d["head"]) < HEAD_BYTES:
            continue  # 整篇都读进文件头了，连方括号都没有，不可能有编号条目
        if want_prefix in rule_prefixes(text(d["rel"])):
            return _doc(prim, d["rel"], text(d["rel"]), "convention")
    return None


def _evidence(cfg: dict, roles_cfg: dict, prim: dict, root: Path, out: dict, docs_of) -> list[dict]:
    ids_in_primary = {d["kb_id"]: d for d in docs_of(prim) if d["kb_id"]}
    meta_ids = {x.get("kb_id") for x in out["meta_docs"] if x.get("kb_id")}
    meta_ids |= {d["kb_id"] for d in docs_of(prim) if d["kb_id"] and d["kb_role"] in ("guide", "anti_regression")}
    res: list[dict] = []
    seen: set[str] = set()

    def add(kid: str, topic: str, source: str) -> None:
        if not kid or kid in seen or kid in meta_ids:
            return
        d = ids_in_primary.get(kid)
        if not d or (source == "convention" and d.get("type") in NOT_EVIDENCE_TYPES):
            return
        seen.add(kid)
        res.append({"kb_id": kid, "topic": topic or _title(_read(root, d["rel"]) or "", d["rel"]),
                    "mount": prim["id"], "path": d["rel"], "source": source})

    if isinstance(roles_cfg.get("evidence_docs"), list) and roles_cfg["evidence_docs"]:
        for e in roles_cfg["evidence_docs"]:
            if isinstance(e, dict):
                add(str(e.get("kb_id") or ""), str(e.get("topic") or ""), "config")
        return res
    for d in docs_of(prim):
        if d["kb_role"] == "evidence":
            add(d["kb_id"], "", "frontmatter")
    if res:
        return res[:EVIDENCE_MAX]
    for role in ("guide", "anti_regression"):
        doc = out.get(role)
        if not doc:
            continue
        text = _read(root, doc["path"]) or ""
        for kid in KBID_RE.findall(text):
            add(kid, "", "convention")
            if len(res) >= EVIDENCE_MAX:
                return res
    return res


def meta_kb_ids(resolved: dict) -> list[str]:
    """会被自动复盘按条修订的元认知文档编号（只算主库、revise=auto 的）。"""
    return [x["kb_id"] for x in resolved.get("meta_docs") or [] if x.get("revise") == "auto" and x.get("kb_id")]


def guide_kb_id(resolved: dict) -> str:
    g = resolved.get("guide") or {}
    return str(g.get("kb_id") or "")


def describe_missing(resolved: dict) -> str:
    return "；".join(f"{x['why']}（{x['fix']}）" for x in resolved.get("missing") or [])
