"""禁令分档（WP-803）：全局红线常驻、动作边界类按本轮动作整批带出。

只在 ``preference_governance.json`` 的 ``switches.prohibition_tiers`` 打开时由 ``recall_first.select`` 调用；
关着时本模块不参与任何读取，结果与之前逐字节一致。

与旧开关 ``hard_predicates_always`` 的关系：旧开关把全部禁令每轮都给（试开时一次带出十来条、多数是排版规矩，已回滚）。
本开关打开时取代旧开关的行为——两者同开以本开关为准；本开关关、旧开关开时仍是旧行为，语义不变。

判档（不调模型，只看条目已存字段，字段不够再查 ``prohibition_tiers.json`` 的词表）：
1. “忘掉某事”类：全局红线，不占上限名额。
2. 条目作用域（governance.scope / scope 的 domains、media）映射到动作标签 → 动作边界类（结构化判定）。
3. 正文与适用条件命中某动作标签的关键词 → 动作边界类（关键词兜底，标 ``keyword_fallback``）。
4. 没有动作标签时：作用域绑项目/任务的 → 拿不准，归动作边界类（无标签，不会被分档通道带出）；
   维度属于 ``global_dimensions`` → 全局红线（结构化判定）；
   命中 ``global_markers`` → 全局红线（关键词兜底）；
   都不命中 → 拿不准，归动作边界类。
全局红线超过 ``global_cap`` 时按最近确认时间从新到旧取。

本轮动作识别：当前用户消息、任务目标、钩子任务状态里的当前目标做关键词匹配，再加请求里已有的 domains/media 字段；
识别不出任何动作时只带全局红线。未被带出的禁令仍在原相关度通道里，按相关度可能出现在候选偏好中。
"""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import re

CONFIG_PATH = Path(__file__).resolve().with_name("prohibition_tiers.json")
SCHEMA = "ep.prohibition-tiers.v1"
GLOBAL, ACTION_BOUND = "global", "action_bound"
# 钩子入口在没有用户消息时填的占位目标，不能拿来识别动作
_PLACEHOLDER_OBJECTIVES = {"本轮用户消息入口检查"}


@lru_cache(maxsize=4)
def _load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_config(path: str | Path | None = None) -> dict:
    return _load(str(path or CONFIG_PATH))


@lru_cache(maxsize=2048)
def _pattern(word: str):
    """中文（含非 ASCII）按子串；英文整词、不区分大小写，词尾 * 表示前缀匹配。"""
    prefix = word.endswith("*")
    core = word[:-1] if prefix else word
    if not core.isascii():
        return None
    tail = "" if prefix else r"(?![a-z0-9])"
    return re.compile(r"(?<![a-z0-9])" + re.escape(core.casefold()) + tail)


def match_terms(text: str, words) -> list[str]:
    value = str(text or "").casefold()
    found = []
    for word in words or []:
        word = str(word)
        if not word:
            continue
        pattern = _pattern(word)
        if (pattern.search(value) if pattern else word.casefold() in value):
            found.append(word)
    return found


def _as_list(value) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else [value]
        except ValueError:
            return [value]
    return []


def _scope_values(unit: dict, view: dict, key: str) -> list[str]:
    values = []
    for scope in ((view or {}).get("scope"), unit.get("scope")):
        if isinstance(scope, dict):
            values.extend(str(v) for v in _as_list(scope.get(key)) if str(v).strip())
    return sorted(set(values))


def _tags_from_scope(domains, media, config) -> dict[str, list[str]]:
    found = {}
    for tag, spec in config["action_tags"].items():
        hits = [f"domain={d}" for d in domains if d in set(spec.get("domains") or [])]
        hits += [f"media={m}" for m in media if m in set(spec.get("media") or [])]
        if hits:
            found[tag] = hits
    return found


def _tags_from_text(text: str, config) -> dict[str, list[str]]:
    found = {}
    for tag, spec in config["action_tags"].items():
        hits = match_terms(text, spec.get("keywords"))
        if hits:
            found[tag] = hits
    return found


def classify(unit: dict, view: dict, config: dict | None = None) -> dict:
    """一条禁令的档位与判定依据。``view`` 是 ``preference_governance.governance_view`` 的结果。"""
    config = config or load_config()
    view = view or {}
    predicate = view.get("hard_predicate") or {}
    if predicate.get("type") == "forget":
        return {"tier": GLOBAL, "action_tags": [], "basis": ["structured:hard_predicate=forget"],
                "keyword_fallback": False, "uncertain": False, "cap_exempt": True}
    domains, media = _scope_values(unit, view, "domains"), _scope_values(unit, view, "media")
    structured = _tags_from_scope(domains, media, config)
    corpus = " ".join([str(unit.get("text") or ""), *[str(v) for v in _as_list(unit.get("applies_when"))]])
    keyword = _tags_from_text(corpus, config)
    tags = sorted(set(structured) | set(keyword))
    basis = [f"structured:{tag}:{','.join(hits)}" for tag, hits in sorted(structured.items())]
    basis += [f"keyword:{tag}:{','.join(hits[:4])}" for tag, hits in sorted(keyword.items()) if tag not in structured]
    fallback = any(tag not in structured for tag in keyword)
    if tags:
        return {"tier": ACTION_BOUND, "action_tags": tags, "basis": basis, "keyword_fallback": fallback,
                "uncertain": False, "cap_exempt": False}
    level = str(unit.get("scope_level") or "")
    projects = _scope_values(unit, view, "project_ids")
    if level in set(config.get("non_global_scope_levels") or []) or projects:
        why = f"structured:scope_level={level}" if level in set(config.get("non_global_scope_levels") or []) else "structured:project_bound"
        return {"tier": ACTION_BOUND, "action_tags": [], "basis": [why, "uncertain:no_action_tag"],
                "keyword_fallback": False, "uncertain": True, "cap_exempt": False}
    dimension = str(view.get("dimension") or "")
    if dimension in set(config.get("global_dimensions") or []):
        return {"tier": GLOBAL, "action_tags": [], "basis": [f"structured:dimension={dimension}"],
                "keyword_fallback": False, "uncertain": False, "cap_exempt": False}
    markers = match_terms(corpus, config.get("global_markers"))
    if markers:
        return {"tier": GLOBAL, "action_tags": [], "basis": ["keyword:global_marker:" + ",".join(markers[:4])],
                "keyword_fallback": True, "uncertain": False, "cap_exempt": False}
    return {"tier": ACTION_BOUND, "action_tags": [], "basis": ["uncertain:no_signal"],
            "keyword_fallback": False, "uncertain": True, "cap_exempt": False}


def detect_turn_actions(task: dict | None, config: dict | None = None) -> dict:
    """本轮涉及哪些动作标签。只看当前消息、任务目标、任务状态里的当前目标，以及请求已带的 domains/media。"""
    config = config or load_config()
    task = task or {}
    state = task.get("task_state") if isinstance(task.get("task_state"), dict) else {}
    texts = []
    for value in (task.get("current_user_message"), task.get("objective"), state.get("current_objective")):
        value = str(value or "").strip()
        if value and value not in _PLACEHOLDER_OBJECTIVES and value not in texts:
            texts.append(value)
    domains = [str(v) for v in _as_list(task.get("domains")) if str(v).strip()]
    media = [str(v) for v in _as_list(task.get("media")) if str(v).strip()]
    # user_preference 调用方常在 domains/media 里写自由文字（如“文档排版”），也一并过一遍词表
    found = {tag: [f"keyword:{h}" for h in hits]
             for tag, hits in _tags_from_text("\n".join(texts + domains + media), config).items()}
    for tag, hits in _tags_from_scope(domains, media, config).items():
        found.setdefault(tag, []).extend("structured:" + h for h in hits)
    # 多义词（“目录”“格式”）：本轮已识别出别的动作时，单凭它们不算命中；没有别的动作时照旧带出，宁多勿漏
    weak = {tag for tag, hits in found.items()
            if {h.removeprefix("keyword:") for h in hits} <= set(config["action_tags"][tag].get("weak_keywords") or [])}
    if weak and set(found) - weak:
        found = {tag: hits for tag, hits in found.items() if tag not in weak}
    return {"tags": sorted(found), "basis": {tag: hits[:6] for tag, hits in sorted(found.items())}}


def _confirmed_key(view: dict) -> str:
    return str(view.get("last_confirmed_at") or view.get("first_seen_at") or "")


def select_prohibitions(prohibitions: list[dict], view_of, task: dict | None, config: dict | None = None) -> tuple[list[tuple[dict, dict]], dict]:
    """从已判为禁令（hard_predicate）的条目里挑本轮要常驻带出的。

    返回 ``([(unit, 判档结果+matched_actions)], meta)``；顺序：“忘掉”类、全局红线（新到旧）、命中动作的动作边界类（原顺序）。"""
    config = config or load_config()
    cap = max(0, int(config.get("global_cap", 8)))
    turn = detect_turn_actions(task, config)
    turn_tags = set(turn["tags"])
    classified = [(unit, classify(unit, view_of(unit), config)) for unit in prohibitions]
    exempt = [(u, c) for u, c in classified if c["tier"] == GLOBAL and c["cap_exempt"]]
    capped = sorted(((u, c) for u, c in classified if c["tier"] == GLOBAL and not c["cap_exempt"]),
                    key=lambda pair: (_confirmed_key(view_of(pair[0])), str(pair[0].get("id"))), reverse=True)
    action = [(u, dict(c, matched_actions=sorted(set(c["action_tags"]) & turn_tags)))
              for u, c in classified if c["tier"] == ACTION_BOUND]
    carried_action = [(u, c) for u, c in action if c["matched_actions"]]
    chosen = [(u, dict(c, matched_actions=[])) for u, c in exempt + capped[:cap]] + carried_action
    meta = {
        "schema": SCHEMA,
        "turn_actions": turn["tags"],
        "turn_action_labels": [str(config["action_tags"][t].get("label") or t) for t in turn["tags"]],
        "turn_action_basis": turn["basis"],
        "global_cap": cap,
        "global": [str(u.get("id")) for u, _ in exempt + capped[:cap]],
        "global_truncated": [str(u.get("id")) for u, _ in capped[cap:]],
        "action_bound_carried": [str(u.get("id")) for u, _ in carried_action],
        "action_bound_withheld": [str(u.get("id")) for u, c in action if not c["matched_actions"]],
        "uncertain": [str(u.get("id")) for u, c in classified if c["uncertain"]],
        "keyword_fallback": [str(u.get("id")) for u, c in classified if c["keyword_fallback"]],
    }
    return chosen, meta
