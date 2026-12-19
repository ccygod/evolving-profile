"""机制与常驻规则的三分类（R7 第 7 条；J14、J13、J12 的退场依据）。

三类，退场方式各不相同：
  wall   承重墙：权限、删除、不可逆操作、数据不丢这类硬边界。不自动退场；登记时必须写一句为什么是硬边界（class_why）。
  fuse   保险丝：很少触发、一出事后果严重。退场前必须过主动故障探针（不等自然样本）。
  crutch 拐杖：给模型补短板。每次换模型默认它已多余，要它用对照证明自己还有用。

初判只用确定性规则（已有的 kind 标签、文字里的硬边界与故障用语、少量写明理由的逐项指定）；
拿不准的一律标 crutch，并写 class_basis="default"，便于复核。承重墙从严：只有确实是硬边界才给，
避免把一堆约束永久锁死（与“约束要能随模型变强退场”的原则一致）。

本模块是纯函数，不读写任何文件；规则（知识库元认知文档里的条目）只做读取与分类输出，不改知识库。
"""
from __future__ import annotations

import re
from typing import Any

CLASSES = ("wall", "fuse", "crutch")
DEFAULT_BASIS = "default"

# 承重墙用语：权限、只读、用户禁令与遗忘、删除、撤回、不可逆、隐私
_WALL_TERMS = re.compile(r"权限|只读|禁令|禁止|遗忘|删除|不可逆|撤回|隐私")
# 保险丝用语：失败时把数据误丢、越权、预算失控、只认用户原话、权威等级、非可信来源、旧值覆盖等低频高危情形
_FUSE_TERMS = re.compile(r"误丢|丢失|越权|密钥|预算保护|预算闸|回退|权威|只认用户|非可信|过期事实")
# 上下文预算类：和模型上下文窗口直接相关，换代时最可能多余
_CONTEXT_TERMS = re.compile(r"上下文预算|上下文短|撑爆上下文|注入上限|长度上限|单条限长|截断")

# 逐项指定（确定性、写明理由）：用语规则会判错的少数机制
OVERRIDES: dict[str, tuple[str, str]] = {
    "pref_prohibition_tiers": ("fuse", "它决定哪些禁令常驻、哪些按动作带出，本身不是边界，是边界的投递方式；漏带红线后果重，退场前要用故障探针确认红线仍被带出"),
}

WALL_WHY: dict[str, str] = {
    "memory_policy_classifier": "用户说了“不要用记忆/历史”，就必须确定性地不查不注入；靠模型自己读懂，一次漏掉就违背用户意愿，且已注入的内容无法收回",
    "verbatim_dedupe_and_hard_filters": "权限拒绝与已撤回的内容不能被任何模型看到；这是访问边界，不是能力短板，模型再强也不该替它做决定",
    "host_access_read_only": "宿主模型经 MCP 只能读不能写记忆库；放开即越权写入，错误写入会污染之后所有检索且难以完整回退",
    "pref_hard_predicates_always": "用户的禁令和“忘掉某事”必须每次生效；被相关度筛掉一次就等于违背用户的明确指令，后果不可撤回",
}


def _text(m: dict) -> str:
    # 只看名字与“补什么短板”：做法描述里常有“不删除”“失败不影响”这类否定句，会误触发硬边界用语
    return " ".join(str(m.get(k) or "") for k in ("name", "compensates"))


def classify_mechanism(m: dict) -> dict:
    """登记表一项 -> {class, class_basis, class_why?}。已有 class 字段的原样返回（人或上次初判已定）。"""
    if m.get("class") in CLASSES:
        out = {"class": m["class"], "class_basis": m.get("class_basis") or "registry"}
        if m.get("class_why"):
            out["class_why"] = m["class_why"]
        return out
    mid, kind, text = m.get("id"), m.get("kind"), _text(m)
    if mid in OVERRIDES:
        cls, why = OVERRIDES[mid]
        out = {"class": cls, "class_basis": "rule:override"}
        if cls == "wall":
            out["class_why"] = why
        return out
    if kind == "safety_invariant":
        if _WALL_TERMS.search(text):
            return {"class": "wall", "class_basis": "rule:safety_invariant+hard_boundary",
                    "class_why": WALL_WHY.get(mid) or "安全类硬边界：涉及权限、用户禁令、删除或撤回，越过即不可逆"}
        return {"class": "fuse", "class_basis": "rule:safety_invariant"}
    if kind in ("data_contract", "resource_limit") and _FUSE_TERMS.search(text):
        return {"class": "fuse", "class_basis": f"rule:{kind}+fuse_terms"}
    if kind == "model_workaround":
        return {"class": "crutch", "class_basis": "rule:model_workaround"}
    if kind == "resource_limit" and _CONTEXT_TERMS.search(text):
        return {"class": "crutch", "class_basis": "rule:context_budget"}
    return {"class": "crutch", "class_basis": DEFAULT_BASIS}


# ---------------------------------------------------------------- 常驻规则（知识库元认知条目）

# 规则只有出现“禁止类用语 + 硬边界对象”才算承重墙（从严）
_RULE_WALL = re.compile(r"(严禁|永远不|不得|禁止|不碰|不直接改).{0,30}?(密钥|隐私|raw/|wiki/|删除|推送|覆盖)")
_RULE_FUSE = re.compile(r"不能变差|不放宽|门禁|拦截|兜底|事后回退|护栏|证据闸门")


def classify_rule(rule_id: str, text: str, ledger_entry: dict | None = None) -> dict:
    """一条常驻规则 -> {class, class_basis, class_why?}。台账里已有 class 的原样用（basis=ledger）。"""
    e = ledger_entry or {}
    if e.get("class") in CLASSES:
        out = {"class": e["class"], "class_basis": "ledger"}
        if e.get("class_why"):
            out["class_why"] = e["class_why"]
        return out
    body = str(text or "")
    m = _RULE_WALL.search(body)
    if m:
        return {"class": "wall", "class_basis": "rule:prohibition+hard_boundary",
                "class_why": f"条目明令禁止触碰硬边界（{m.group(0)[:40]}），越过即不可逆或泄露"}
    if e.get("kind") == "model_workaround":  # 台账已标“给模型打的补丁”：拐杖优先于保险丝用语
        return {"class": "crutch", "class_basis": "rule:model_workaround"}
    if _RULE_FUSE.search(body):
        return {"class": "fuse", "class_basis": "rule:fuse_terms"}
    return {"class": "crutch", "class_basis": DEFAULT_BASIS}


def rule_class(entry: dict | None, text: str = "", rule_id: str = "") -> str:
    """J12 用：一条规则的类别（台账 class 优先，否则按文字初判）。"""
    return classify_rule(rule_id, text, entry)["class"]


# ---------------------------------------------------------------- 汇总

def summarize(items: list[dict]) -> dict:
    """items: [{id, class, class_basis, ...}] -> 数量、每类清单、默认归类清单。"""
    by = {c: [] for c in CLASSES}
    defaults = []
    for it in items:
        by.setdefault(it["class"], []).append(it["id"])
        if it.get("class_basis") == DEFAULT_BASIS:
            defaults.append(it["id"])
    return {"total": len(items), "counts": {c: len(v) for c, v in by.items()}, "by_class": by,
            "default_basis": defaults, "default_count": len(defaults)}


def mechanism_classes(registry: dict) -> dict:
    rows = []
    for m in registry.get("mechanisms") or []:
        c = classify_mechanism(m)
        rows.append({"id": m["id"], "name": m.get("name"), "kind": m.get("kind"), **c})
    return {**summarize(rows), "items": rows}


def rule_classes(rules: dict[str, str], ledger: dict[str, Any]) -> dict:
    """rules: {编号: 正文}；ledger: 规则台账 {编号: 条目}。只读。"""
    rows = []
    for rid, text in rules.items():
        c = classify_rule(rid, text, ledger.get(rid) if isinstance(ledger, dict) else None)
        rows.append({"id": rid, "kind": (ledger.get(rid) or {}).get("kind") if isinstance(ledger, dict) else None, **c})
    return {**summarize(rows), "items": rows}
