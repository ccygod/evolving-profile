"""偏好治理（EP 7.0.0 M3，PRD 工作流 F）：配置、开关与确定性归类。

本模块只做不需要模型的部分：
- 读取 ``preference_governance.json``（领域/媒介词表、七维定义、信号权重、评审通过线、开关）；
- 从偏好正文与“适用条件”推结构化作用域（domains/media）、层级（稳定/情境）、七维归类；
- 判别“助手专属补偿规则”（assistant_compensation）与硬谓词（用户明确禁令、“忘掉某事”）；
- 生成供注入和 ``user_preference`` 读取的 ``governance`` 视图字段（字段约定见 ``VIEW_FIELDS``）。

判不准的地方不猜：返回 ``needs_model`` 原因，交给批处理里的模型步骤。
所有新行为挂开关，默认值见配置文件 ``switches``；环境变量 ``EP_PREF_<开关名大写>`` 可覆盖。
"""
from __future__ import annotations

import ast
import datetime as dt
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
import re

CONFIG_PATH = Path(__file__).resolve().with_name("preference_governance.json")
GOVERNANCE_SCHEMA = "ep.preference-governance-view.v1"
KINDS = ("user_preference", "hard_predicate", "assistant_compensation")
TIERS = ("stable", "situational")  # 瞬态（单会话）不入库
# 读取接口带出去的字段（host-adapter 按这些名字读）
VIEW_FIELDS = (
    "schema", "kind", "statement", "applies_when", "exceptions", "scope", "tier", "dimension",
    "last_confirmed_at", "first_seen_at", "evidence_strength", "evidence_summary", "hard_predicate",
    "assistant_compensation", "derived_by",
)

# 宿主名 → 该宿主背后的助手家族（用于补偿规则的定向注入）
HOST_FAMILIES = {
    "claude-code": "claude", "claude-desktop": "claude", "claude": "claude",
    "codex": "codex", "chatgpt": "codex",
    "antigravity": "gemini", "gemini": "gemini",
    "doubao": "doubao", "workbuddy": "workbuddy", "qwen": "qwen",
}
CODING_HOSTS = {"claude-code", "codex", "antigravity", "cursor", "workbuddy"}


@lru_cache(maxsize=4)
def _load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_config(path: str | Path | None = None) -> dict:
    return _load(str(path or os.environ.get("EP_PREF_GOVERNANCE_CONFIG") or CONFIG_PATH))


def switch(name: str, config: dict | None = None) -> bool:
    """开关值：环境变量 EP_PREF_<NAME> 优先，其次配置文件；未知开关一律为关。"""
    raw = os.environ.get("EP_PREF_" + name.upper())
    if raw is not None and raw.strip():
        return raw.strip().casefold() in {"1", "true", "on", "yes"}
    return bool((config or load_config()).get("switches", {}).get(name, False))


def _hits(text: str, words) -> list[str]:
    value = str(text or "").casefold()
    found = []
    for word in words:
        word = str(word)
        if any(ch in word for ch in "[]+*?"):
            if re.search(word, value, re.I):
                found.append(word)
        elif word.casefold() in value:
            found.append(word)
    return found


def coerce_list(value) -> list:
    """存量里有把 Python 列表 repr 存成字符串的旧条目；安全地还原，不执行代码。"""
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            parsed = ast.literal_eval(value)
            return parsed if isinstance(parsed, list) else []
        except (ValueError, SyntaxError):
            try:
                parsed = json.loads(value)
                return parsed if isinstance(parsed, list) else []
            except ValueError:
                return []
    return []


def unit_corpus(unit: dict) -> str:
    return " ".join([str(unit.get("text") or ""), *[str(v) for v in coerce_list(unit.get("applies_when"))]])


def classify_domains(unit: dict, config: dict | None = None) -> dict:
    config = config or load_config()
    corpus = unit_corpus(unit)
    found = {}
    for domain in config["domains"]["order"]:
        hits = _hits(corpus, config["domains"]["keywords"].get(domain, []))
        if hits:
            found[domain] = hits
    return found


def classify_media(unit: dict, config: dict | None = None) -> dict:
    config = config or load_config()
    corpus = unit_corpus(unit)
    found = {}
    for medium in config["media"]["order"]:
        hits = _hits(corpus, config["media"]["keywords"].get(medium, []))
        if hits:
            found[medium] = hits
    return found


def classify_dimension(unit: dict, config: dict | None = None) -> dict:
    """七维（另单列“状态切换与硬红线”）归类。新维度需命中 ≥2 个词且至少 1 个强词才改判，否则沿用旧五维。
    弱词（``weak_keywords``：“禁止/不得/证据/来源”这类各类偏好都会出现的通用词）只在已有强词命中时才一起计数。"""
    config = config or load_config()
    corpus = unit_corpus(unit)
    weak = config["dimensions"].get("weak_keywords") or {}
    scores, weak_only = {}, False
    for dim, words in config["dimensions"]["keywords"].items():
        strong = _hits(corpus, words)
        if strong:
            scores[dim] = strong + _hits(corpus, weak.get(dim, []))
        elif len(_hits(corpus, weak.get(dim, []))) >= 2:
            weak_only = True  # 只有通用弱词：不改判，但提示需要模型看一眼
    legacy = unit.get("primary_category") or "collaboration"
    ranked = sorted(scores.items(), key=lambda item: -len(item[1]))
    if ranked and len(ranked[0][1]) >= 2 and (len(ranked) == 1 or len(ranked[0][1]) > len(ranked[1][1])):
        return {"dimension": ranked[0][0], "basis": "keywords:" + ",".join(ranked[0][1][:4]), "ambiguous": False}
    ambiguous = weak_only or (bool(ranked) and (len(ranked[0][1]) >= 2 or len(ranked) > 1))
    return {"dimension": legacy, "basis": "legacy_category", "ambiguous": ambiguous}


def detect_assistant_compensation(unit: dict, hosts: set[str] | None = None, config: dict | None = None) -> dict:
    """助手专属补偿规则判别（确定性部分）。

    判别标准：指向特定模型/助手的毛病（正文点名某个助手），且以纠偏某个历史错误为目的
    或对其他助手不成立。确定性规则只在“点名某个助手＋纠偏措辞”时判是；
    点名但无纠偏措辞（常是“用某工具做某事”的工具偏好）、或通用“智能体”＋纠偏措辞＋证据全来自单一宿主，
    判不准，交给模型；只点名通用“智能体/助手”且无单一宿主证据的不算（对所有助手都成立，是用户的协作偏好）。
    """
    config = config or load_config()
    rules = config["assistant_compensation"]
    corpus = unit_corpus(unit)
    named = sorted(name for name, words in rules["assistants"].items() if _hits(corpus, words))
    markers = _hits(corpus, rules["correction_markers"])
    if named and markers:
        return {"is_compensation": True, "target_assistants": named, "markers": markers[:4],
                "basis": "names_specific_assistant_with_correction", "uncertain": False}
    if named:
        # 点名了某个助手但没有纠偏措辞：多半是关于工具/架构的偏好（“用 X 做 Y”），也可能是补偿规则。交给模型。
        return {"is_compensation": None, "target_assistants": named, "markers": [],
                "basis": "names_assistant_without_correction_marker", "uncertain": True}
    families = {HOST_FAMILIES.get(h, h) for h in (hosts or set()) if h}
    if markers and len(families) == 1 and _hits(corpus, rules["generic_agent_terms"]):
        return {"is_compensation": None, "target_assistants": sorted(families), "markers": markers[:4],
                "basis": "generic_agent_single_host_correction", "uncertain": True}
    return {"is_compensation": False, "target_assistants": [], "markers": markers[:4], "basis": "no_specific_assistant",
            "uncertain": False}


def detect_hard_predicate(unit: dict, config: dict | None = None) -> dict | None:
    """用户明确的禁令与“忘掉某事”。只认用户本人明说（nature 为明确要求/声明偏好）且正文短而直接的禁令；
    风格类“绝不/严禁”混在长条目里的不算（那类走相关度筛选）。"""
    config = config or load_config()
    patterns = config["hard_predicate_patterns"]
    text = str(unit.get("text") or "")
    if any(not re.search(r"(?:防止|避免|以免|免得|容易|不要|别|怕|会)$", text[:match.start()][-3:])
           for word in patterns["forget"] for match in re.finditer(re.escape(word), text, re.I)):  # “防止忘记”不是要求忘掉
        return {"type": "forget", "basis": "forget_phrase"}
    explicit = unit.get("nature") in {"explicit_requirement", "declared_preference"}
    strong = unit.get("polarity") == "forbid" or unit.get("enforcement") == "hard_guardrail"
    first_clause = re.split(r"[；;。\n]", text, maxsplit=1)[0]
    if explicit and strong and _hits(first_clause, patterns["prohibition"]) and len(text) <= 120:
        return {"type": "prohibition", "basis": "explicit_short_prohibition"}
    return None


def _evidence_refs(unit: dict) -> list[dict]:
    return [ref for ref in coerce_list(unit.get("evidence_refs")) if isinstance(ref, dict)]


def _iso(value) -> str | None:
    if value in (None, "", "unknown"):
        return None
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(float(value), dt.timezone.utc).isoformat()
    return str(value)


def evidence_times(unit: dict) -> tuple[str | None, str | None]:
    times = sorted(t for t in (_iso(ref.get("event_at") or ref.get("stored_at")) for ref in _evidence_refs(unit)) if t)
    if not times:
        fallback = _iso(unit.get("activated_at"))
        return fallback, fallback
    return times[0], times[-1]


def evidence_strength(unit: dict) -> dict:
    refs = _evidence_refs(unit)
    families = set(coerce_list(unit.get("source_family_ids"))) or {
        ref.get("evidence_group_id") or ref.get("document_id") for ref in refs}
    families.discard(None)
    user_refs = [ref for ref in refs if ref.get("stored_role") in (None, "user")]
    explicit = unit.get("nature") in {"explicit_requirement", "declared_preference"}
    if len(families) >= 2 and user_refs:
        level = "strong"
    elif explicit and user_refs:
        level = "medium"
    else:
        level = "weak"
    return {"level": level, "independent_sources": len(families), "evidence_count": len(refs),
            "basis": "explicit_user_statement" if explicit else "inferred_pattern"}


def project_key(path: str) -> str:
    """与记忆标签 ``project:<sha256(路径)[:12]>`` 同一口径。"""
    return sha256(str(path).encode("utf-8")).hexdigest()[:12]


def infer_tier(unit: dict, source_projects: list[str] | None = None) -> dict:
    """稳定（跨项目）/情境（按项目、任务）。瞬态不入库，不在这里出现。"""
    projects = sorted({p for p in (source_projects or []) if p})
    level = unit.get("scope_level")
    if level in {"task_local", "task"} or unit.get("nature") == "task_local":
        return {"tier": "situational", "basis": "task_local", "project_ids": [project_key(p) for p in projects],
                "project_labels": [Path(p).name for p in projects]}
    explicit_global = level == "global" and unit.get("nature") in {"explicit_requirement", "declared_preference"}
    if len(projects) == 1 and not explicit_global:
        # 推断型且证据只来自一个项目：拿不准，先落情境层（F9）。用户明说的全局要求不因来源单一而降级。
        return {"tier": "situational", "basis": "single_source_project", "project_ids": [project_key(projects[0])],
                "project_labels": [Path(projects[0]).name]}
    if level == "project_scoped":
        return {"tier": "situational", "basis": "legacy_project_scoped", "project_ids": [project_key(p) for p in projects],
                "project_labels": [Path(p).name for p in projects]}
    basis = "multi_project_evidence" if len(projects) >= 2 else "global_without_project_evidence"
    return {"tier": "stable", "basis": basis, "project_ids": [], "project_labels": [Path(p).name for p in projects]}


def derive_governance(unit: dict, *, source_projects: list[str] | None = None, source_hosts: set[str] | None = None,
                      config: dict | None = None) -> dict:
    """确定性地推出一条偏好的治理字段；判不准的写进 ``needs_model``。"""
    config = config or load_config()
    domains = classify_domains(unit, config)
    media = classify_media(unit, config)
    dimension = classify_dimension(unit, config)
    compensation = detect_assistant_compensation(unit, source_hosts, config)
    hard = detect_hard_predicate(unit, config)
    tier = infer_tier(unit, source_projects)
    first, last = evidence_times(unit)
    needs_model = []
    if compensation["uncertain"]:
        needs_model.append("assistant_compensation_uncertain")
    if dimension["ambiguous"]:
        needs_model.append("dimension_ambiguous")
    if len(domains) >= 4:
        needs_model.append("domains_too_broad")
    kind = ("assistant_compensation" if compensation["is_compensation"] else
            "hard_predicate" if hard else "user_preference")
    registry = config["assistant_compensation"]["registry"]["default_entry"]
    return {
        "schema": GOVERNANCE_SCHEMA,
        "kind": kind,
        "scope": {"domains": list(domains), "media": list(media), "project_ids": tier["project_ids"],
                  "project_labels": tier["project_labels"]},
        "tier": tier["tier"],
        "tier_basis": tier["basis"],
        "dimension": dimension["dimension"],
        "dimension_basis": dimension["basis"],
        "first_seen_at": first,
        "last_confirmed_at": last,
        "evidence_strength": evidence_strength(unit),
        "hard_predicate": hard,
        "assistant_compensation": ({"target_assistants": compensation["target_assistants"],
                                    "compensates": registry["compensates"], "retire_when": registry["retire_when"],
                                    "basis": compensation["basis"]}
                                   if compensation["is_compensation"] else None),
        "derived_by": "deterministic_rules:" + config.get("schema", ""),
        "needs_model": needs_model,
        "match_terms": {"domains": {k: v[:3] for k, v in domains.items()}, "media": {k: v[:3] for k, v in media.items()}},
    }


def short_statement(unit: dict, limit: int = 90) -> str:
    text = re.sub(r"\s+", " ", str(unit.get("text") or "")).strip()
    if len(text) <= limit:
        return text
    cut = re.split(r"(?<=[。；;!！?？])", text)
    out = ""
    for part in cut:
        if len(out) + len(part) > limit:
            break
        out += part
    return out or text[:limit].rstrip() + "…"


def governance_view(unit: dict, config: dict | None = None) -> dict:
    """读取接口带出去的治理视图。优先用已存的 ``governance``（批处理写入），没有则按确定性规则现推。"""
    config = config or load_config()
    stored = unit.get("governance") if isinstance(unit.get("governance"), dict) else None
    base = stored or derive_governance(unit, config=config)
    strength = base.get("evidence_strength") or evidence_strength(unit)
    return {
        "schema": GOVERNANCE_SCHEMA,
        "kind": base.get("kind", "user_preference"),
        "statement": short_statement(unit),
        "applies_when": [str(v) for v in coerce_list(unit.get("applies_when"))],
        "exceptions": [str(v) for v in coerce_list(unit.get("exceptions"))],
        "scope": base.get("scope") or {"domains": [], "media": [], "project_ids": []},
        "tier": base.get("tier", "stable"),
        "dimension": base.get("dimension") or unit.get("primary_category"),
        "last_confirmed_at": base.get("last_confirmed_at"),
        "first_seen_at": base.get("first_seen_at"),
        "evidence_strength": strength.get("level") if isinstance(strength, dict) else strength,
        "evidence_summary": strength if isinstance(strength, dict) else {},
        "hard_predicate": base.get("hard_predicate"),
        "assistant_compensation": base.get("assistant_compensation"),
        "derived_by": "stored" if stored else "derived_at_read",
    }


def visible_to_host(view: dict, host: str | None, config: dict | None = None) -> bool:
    """补偿规则只给目标助手家族；生活类偏好不进编码类宿主。只在相应开关打开时由调用方使用。"""
    config = config or load_config()
    family = HOST_FAMILIES.get(str(host or ""), str(host or ""))
    comp = view.get("assistant_compensation")
    if view.get("kind") == "assistant_compensation" and comp:
        return bool(host) and family in set(comp.get("target_assistants") or [])
    if host in CODING_HOSTS:
        domains = set((view.get("scope") or {}).get("domains") or [])
        excluded = set(config.get("coding_host_excluded_domains") or [])
        if domains and domains <= excluded:
            return False
    return True
