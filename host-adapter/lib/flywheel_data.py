"""飞轮层的只读数据装载：规则台账、现行条目、回放案例、kb_note、回放结果、黄金题。

只用文件读取与 git 只读命令；不打开知识平面的索引库（那个会建表写 WAL），不写任何东西。
KB 根目录与状态目录由调用方传入，测试里用临时目录。元认知文档按角色解析（lib/kb_roles.py），不写死编号。
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

try:
    from .flywheel_common import find_doc, live_rules, read_jsonl
except ImportError:
    from flywheel_common import find_doc, live_rules, read_jsonl  # type: ignore

LEDGER_REL = "meta/规则台账.json"
CASES_REL = "meta/回放案例.jsonl"
NOTES_REL = "meta/元认知待改进.jsonl"


def _roles_mod():
    try:
        from . import kb_roles  # type: ignore
    except ImportError:
        import kb_roles  # type: ignore
    return kb_roles


def _read_cfg(state_root: Path) -> dict:
    try:
        return json.loads((Path(state_root) / "knowledge-plane" / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def meta_kb_ids(root: Path, cfg: dict | None = None) -> list[str]:
    """现行元认知文档（主库里会被按条修订的说明书、防退化通则）的编号，按角色解析（见 kb_roles）。

    cfg 的主库就是 root 时用完整配置（含 roles 覆写）；否则只按 root 里的 frontmatter / 约定解析。"""
    root = Path(root).expanduser().resolve()
    kr = _roles_mod()
    use = None
    if cfg:
        prim = kr.primary_mount(cfg)
        if prim and Path(str(prim["path"])).expanduser().resolve() == root:
            use = cfg
    use = use or {"mounts": [{"id": "kb", "name": root.name, "path": str(root), "role": "primary", "enabled": True}]}
    return kr.meta_kb_ids(kr.resolve(use))


def kb_root_from_config(state_root: Path) -> Path:
    cfg = _read_cfg(state_root)
    prim = _roles_mod().primary_mount(cfg) if cfg else None
    if not prim:
        raise FileNotFoundError("还没有挂载主库：运行 `ep kb-init <目录>` 生成起步主库，或用 --kb-root 指定")
    return Path(prim["path"]).expanduser()


def load_ledger(root: Path) -> dict:
    try:
        return json.loads((Path(root) / LEDGER_REL).read_text(encoding="utf-8")).get("rules") or {}
    except (OSError, ValueError):
        return {}


def load_rule_docs(root: Path, kb_ids=None, cfg: dict | None = None) -> dict:
    """{kb_id: {"rel": 相对路径, "rules": {编号: 正文}, "text": 全文}}。kb_ids 省略时按角色解析主库的元认知文档。"""
    if kb_ids is None:
        kb_ids = meta_kb_ids(root, cfg)
    out = {}
    for kid in kb_ids:
        f = find_doc(root, kid)
        if not f:
            continue
        text = f.read_text(encoding="utf-8", errors="ignore")
        body = text.split("\n---", 1)[1].split("\n", 1)[1] if text.startswith("---") and "\n---" in text[3:] else text
        out[kid] = {"rel": str(f.relative_to(root)), "rules": live_rules(body), "text": text}
    return out


def handled_note_ids(root: Path) -> set[str]:
    """已被某次修订引用的 kb_note（提案、档案、生效文档来源、近期提交信息里出现过 note:n-xxxx）。"""
    root = Path(root)
    pat = re.compile(r"note:(n-[0-9a-f]{8})")
    cited: set[str] = set()
    for folder, globs in ((root / "inbox", ("*.md", "*.json")), (root / "meta" / "提案档案", ("*.json",))):
        if folder.is_dir():
            for g in globs:
                for f in folder.glob(g):
                    cited.update(pat.findall(f.read_text(encoding="utf-8", errors="ignore")))
    for sub in ("meta", "wiki"):
        if (root / sub).is_dir():
            for f in (root / sub).glob("*.md"):
                cited.update(pat.findall(f.read_text(encoding="utf-8", errors="ignore")[:8000]))
    log = subprocess.run(["git", "-C", str(root), "log", "-200", "--format=%B"], capture_output=True, text=True).stdout
    cited.update(pat.findall(log))
    return cited


def load_world(state_root: Path, root: Path | None = None) -> dict:
    state_root = Path(state_root)
    root = Path(root) if root else kb_root_from_config(state_root)
    docs = load_rule_docs(root, cfg=_read_cfg(state_root))
    rules = {}
    for kid, d in docs.items():
        for rid, text in d["rules"].items():
            rules.setdefault(rid, {"doc": d["rel"], "kb_id": kid, "text": text})
    kp_dir = state_root / "knowledge-plane"
    golden = []
    try:
        golden = json.loads((kp_dir / "golden.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    cfg = {}
    try:
        cfg = json.loads((kp_dir / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return {"root": root, "state_root": state_root, "cfg": cfg, "docs": docs, "rules": rules, "ledger": load_ledger(root),
            "cases": read_jsonl(root / CASES_REL), "notes": read_jsonl(root / NOTES_REL),
            "handled": handled_note_ids(root), "replay_rows": read_jsonl(kp_dir / "replay-results.jsonl", 2000),
            "golden": golden if isinstance(golden, list) else golden.get("items", [])}


def replay_verdicts(rows: list[dict]) -> dict:
    """与 knowledge_plane._replay_verdicts 同一判定（A 失败 <2 次 = unreproduced；B 无失败 = verified；否则 not_fixed）。"""
    out = {}
    for row in rows:
        cond = row.get("conditions") or {}
        a, b = cond.get("A") or {}, cond.get("B") or {}
        if row.get("kind") == "paired" or not row.get("case") or "fail" not in a or "fail" not in b:
            continue
        v = "unreproduced" if a["fail"] < 2 else "verified" if b["fail"] == 0 else "not_fixed"
        out[row["case"]] = {"verdict": v, "at": row.get("at"), "model": row.get("model"), "a_fail": a["fail"], "b_fail": b["fail"]}
    return out


def ledger_items(world: dict, note_weight) -> list[dict]:
    """与 knowledge_plane.rule_ledger 同口径的逐条汇总（有害分、回放计数），不碰索引库。note_weight 由调用方传入。"""
    verdicts = replay_verdicts(world["replay_rows"])
    items = {}
    for rid, r in world["rules"].items():
        lab = world["ledger"].get(rid) or {}
        mine = [c["id"] for c in world["cases"] if rid in (c.get("rules") or [])]
        got = [verdicts[c] for c in mine if c in verdicts]
        items[rid] = {"rule": rid, "doc": r["kb_id"], "kind": lab.get("kind") or "unlabeled", "origin_case": lab.get("origin_case") or "",
                      "origin_model": lab.get("origin_model") or "", "harmful": 0.0, "helpful": 0, "replay_cases": len(mine),
                      "replay_verified": sum(1 for v in got if v["verdict"] == "verified"),
                      "replay_unreproduced": sum(1 for v in got if v["verdict"] == "unreproduced"),
                      "replay_not_fixed": sum(1 for v in got if v["verdict"] == "not_fixed")}
    for n in world["notes"]:
        for rid in n.get("rules") or []:
            it = items.get(rid)
            if not it:
                continue
            if n.get("kind") == "praise":
                it["helpful"] += 1
            else:
                it["harmful"] += note_weight(n)
    return sorted(items.values(), key=lambda r: (-r["harmful"], r["rule"]))
