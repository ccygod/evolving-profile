"""召回结果怎么交给模型：legacy（闸门拒绝）与 annotate（标注不拒绝）两档（EP 7.0 M2，PRD C1/C3/D1）。

设计取向（PRD 第 3 节第 3、4、10 条）：
- 宁多勿漏、但要干净。annotate 档不再因为"字面相关度低"把候选扔掉，而是保留、排在高置信
  候选之后，并逐条标明置信度、来源等级、时间、被降级的原因和取代/冲突状态，取舍交给模型。
- 只有三类可以硬过滤：已被取代的旧值（API 默认隐藏，可用 include_superseded 打开）、逐字重复、
  明确的安全/隐私禁区（权限拒绝、作用域硬拒绝、已撤回）。
- 闸门这类"替模型做判断"的机制登记在 config/recall-policy.json 的 delivery.mechanisms 里，写明它补的
  是哪种模型短板、怎么关；按模型能力档覆盖的入口是 mode_for_model()。

配置读取顺序：环境变量 EVOLVING_PROFILE_RECALL_DELIVERY_MODE（评测 A/B 用）> 模型档覆盖 > 策略文件
delivery.mode > 缺省 legacy。策略文件没有 delivery 段时一律 legacy，所以只更新代码不会改变运行侧行为。
"""
from __future__ import annotations

import copy
import os
import re
from typing import Any, Iterable
from .quiet_failures import note as _note_quiet

try:
    from . import pack_dedupe
except ImportError:  # pragma: no cover
    import pack_dedupe  # type: ignore

MODES = ("legacy", "annotate")
ENV_MODE = "EVOLVING_PROFILE_RECALL_DELIVERY_MODE"

DEFAULT_ANNOTATE = {
    "max_results": 60,
    "api_max_tokens": 6000,
    "char_budget": 24000,
    "preview_chars": 1200,
    "min_item_chars": 240,
    # 低置信候选（annotate 档新放出来的）用短预览：围绕命中词取关键句，需要时 read_source 回读。
    # None 表示与 preview_chars 相同（不分层）。取值依据见 config/recall-policy.json 的 annotate_basis。
    "low_confidence_preview_chars": None,
    # 低置信但检索名次在前 N 的，按正常长度预览。0 = 不区分名次。
    "low_confidence_top_rank": 0,
    # 宿主投影里把逐条重复的字段（置信度、来源等级、类型、降级原因、项目）提到包头说一次、
    # 文档 id 换短别名、时间只留日期。False 时投影与上一版相同。
    "compact_rows": False,
}

# API 的 ep_source_authority → 给模型看的短标签
SOURCE_AUTHORITY_LABELS = {
    "user_stated": "用户本人陈述",
    "user_confirmed": "用户确认过",
    "unknown_legacy": "旧数据·来源未标注",
    "assistant_unconfirmed": "助手陈述·用户未确认",
    "external_text": "外部文本转述",
    "system_inferred": "系统归纳",
}

CONFIDENCE_BY_LEVEL = {"strong": "high", "medium": "medium", "weak": "low", "none": "low", "unknown": "low"}
CONFIDENCE_RANK = {"high": 0, "medium": 1, "low": 2}

# 相关度判定的原因码 → 给模型看的降级说明
DOWNGRADE_NOTES = {
    "below_minimum_relevance": "相关度低于默认门槛",
    "no_meaningful_content_relation": "无明显字面关联，可能是同义或语义相关",
    "only_ambiguous_cjk_atom_overlap": "只有零散字词与问题重合",
    "facet_relation_missing_main_subject": "未出现问题的主体词",
    "specific_subject_not_established_by_parent_or_partial_overlap": "与问题主体不完全匹配",
    "requested_short_subject_absent_from_content": "未出现问题点名的对象",
    "requested_literal_absent_from_content": "未包含问题要求的原词",
    "requested_subject_or_local_workflow_not_established": "可能属于别的项目或流程，与问题主体不完全匹配",
    "only_generic_source_handling_or_unestablished_content_relation": "只在处理方式上相似，内容关联未确认",
    "no_readable_candidate_content": "正文为空，无法判断相关度",
    "query_has_no_meaningful_content_anchors": "问题里没有可比对的实词，无法判断相关度",
    "classification_relation_unavailable": "无法判断相关度",
    "background_disabled": "仅作背景参考",
    "transferable_methods_disabled": "是别处可借鉴的方法，不是本对象的记录",
    "scope_verification_required": "所属范围未核实",
    "relevance_below_policy": "相关度判定偏低",
}

HARD_FILTER_REASONS = frozenset({"hard_scope_or_permission_denied"})


# ---------------------------------------------------------------- 配置

def delivery_config(manifest: dict | None = None) -> dict:
    """策略文件里的 delivery 段（没有就是 legacy 默认值）。"""
    if manifest is None:
        try:
            from .recall_relevance import policy_manifest
            manifest = policy_manifest()
        except Exception as quiet_exc:  # noqa: BLE001 — 配置坏了不能拖垮读路径
            _note_quiet("recall_delivery.delivery_config", quiet_exc)
            manifest = {}
    raw = (manifest or {}).get("delivery") or {}
    mode = raw.get("mode") if raw.get("mode") in MODES else "legacy"
    annotate = {**DEFAULT_ANNOTATE, **{k: v for k, v in (raw.get("annotate") or {}).items() if k in DEFAULT_ANNOTATE}}
    tiers = [row for row in raw.get("model_tiers") or [] if isinstance(row, dict) and row.get("mode") in MODES and row.get("match")]
    return {"mode": mode, "annotate": annotate, "model_tiers": tiers, "configured": bool(raw)}


# ---------------------------------------------------------------- J15 按模型能力分档

ENV_TIER_DELIVERY = "EVOLVING_PROFILE_MODEL_TIER_DELIVERY"   # on|off，默认 off（不改线上行为）
ENV_TIER_FORCE = "EVOLVING_PROFILE_MODEL_TIER_FORCE"         # 评测用：strong|medium|weak 强制某档
TIER_ANNOTATE_KEYS = frozenset(DEFAULT_ANNOTATE)


def tier_delivery_enabled(env=None) -> bool:
    env = os.environ if env is None else env
    if str(env.get(ENV_TIER_FORCE) or "").strip().casefold() in ("strong", "medium", "weak"):
        return True
    return str(env.get(ENV_TIER_DELIVERY) or "off").strip().casefold() in ("1", "on", "true", "yes")


def current_model_id(hook_input: dict | None = None, entry: str = "mcp") -> str | None:
    try:
        from .host_identity import resolve_model_id
        return resolve_model_id(entry, hook_input)
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("recall_delivery.current_model_id", quiet_exc)
        return None


def tier_delivery(model_id: str | None = None, *, env=None, hook_input: dict | None = None, entry: str = "mcp") -> dict | None:
    """本轮模型的分档投递（lib/model_tiers.delivery_for_model，先 normalize_model_id）。开关关时返回 None。
    返回 {tier, layer, basis, decided_at, model_id, normalized, mode, annotate, injection}；未识别模型落中档。"""
    env = os.environ if env is None else env
    if not tier_delivery_enabled(env):
        return None
    try:
        from . import model_tiers as mt
        cfg = mt.load_config()
        forced = str(env.get(ENV_TIER_FORCE) or "").strip().casefold()
        if model_id is None:
            model_id = current_model_id(hook_input, entry)
        normalized = mt.normalize_model_id(model_id, cfg)
        if forced in mt.TIERS:
            verdict = {"tier": forced, "layer": "forced", "decided_at": None, "basis": f"环境变量 {ENV_TIER_FORCE}"}
        else:
            verdict = mt.tier_for(normalized, config=cfg)
        body = mt.delivery_for_tier(verdict["tier"], cfg)
        return {"tier": verdict["tier"], "layer": verdict.get("layer"), "basis": verdict.get("basis"),
                "decided_at": verdict.get("decided_at"), "model_id": str(model_id or ""), "normalized": normalized, **body}
    except Exception as quiet_exc:  # noqa: BLE001 — 分档失败退回全局配置（等于中档）
        _note_quiet("recall_delivery.tier_delivery", quiet_exc)
        return None


def mode_for_model(model_id: str | None, config: dict | None = None, *, env=None) -> str:
    """按宿主/模型能力档覆盖投递档位。策略文件 delivery.model_tiers 的显式行先匹配；
    分档开关开着时再经 lib/model_tiers 取档（先 normalize_model_id）；都没有就用配置的 mode。"""
    config = config or delivery_config()
    value = str(model_id or "")
    for row in config.get("model_tiers") or []:
        try:
            if re.search(str(row["match"]), value, re.I):
                return row["mode"]
        except re.error:
            continue
    tier = tier_delivery(value or None, env=env)
    if tier and tier.get("mode") in MODES and config.get("configured"):
        return tier["mode"]
    return config.get("mode", "legacy")


def resolve_delivery_mode(model_id: str | None = None, *, env=None, config: dict | None = None) -> str:
    env = os.environ if env is None else env
    forced = str(env.get(ENV_MODE) or "").strip().casefold()
    if forced in MODES:
        return forced
    if model_id is None:
        model_id = current_model_id()
    return mode_for_model(model_id, config, env=env)


def annotate_settings(config: dict | None = None, *, model_id: str | None = None, env=None) -> dict:
    """annotate 档参数。分档开关开着时叠加本轮模型所在档的 annotate 段（中档与线上全局值逐项相等），
    并按该档 injection.expand_low_confidence=false 把低置信预览压到 LOW_CONF_COLLAPSED 字（只留关键词与降级原因）。"""
    settings = copy.deepcopy((config or delivery_config())["annotate"])
    tier = tier_delivery(model_id, env=env)
    if tier:
        settings.update({k: v for k, v in (tier.get("annotate") or {}).items() if k in TIER_ANNOTATE_KEYS})
        if (tier.get("injection") or {}).get("expand_low_confidence") is False:
            current = settings.get("low_confidence_preview_chars") or settings.get("preview_chars")
            settings["low_confidence_preview_chars"] = min(int(current), LOW_CONF_COLLAPSED)
    return settings


LOW_CONF_COLLAPSED = 40


# ---------------------------------------------------------------- 逐条标注

def source_authority_label(metadata: dict | None) -> str | None:
    level = (metadata or {}).get("ep_source_authority")
    return SOURCE_AUTHORITY_LABELS.get(str(level)) if level else None


def confidence_for(level: str | None, *, admitted: bool) -> str:
    value = CONFIDENCE_BY_LEVEL.get(str(level or "unknown"), "low")
    return value if admitted else "low"


def downgrade_note(reasons: Iterable[str] | str | None) -> str:
    if isinstance(reasons, str):
        reasons = [reasons]
    for reason in reasons or []:
        key = str(reason or "").split(":", 1)[0]
        if key in DOWNGRADE_NOTES:
            return DOWNGRADE_NOTES[key]
    return DOWNGRADE_NOTES["relevance_below_policy"]


def _date(value: Any) -> str | None:
    text = str(value or "").strip()
    return text[:10] if re.match(r"\d{4}-\d{2}-\d{2}", text) else None


def _ids(value: Any) -> list[str]:
    return [part.strip() for part in str(value or "").split(",") if part.strip()]


def lifecycle_notes(metadata: dict | None, *, superseded_by: Any = None) -> list[str]:
    """API 的取代/冲突/待复核标注翻成模型看得懂的短句。"""
    meta = metadata or {}
    notes = []
    replaced = _ids(meta.get("ep_supersedes"))
    if replaced:
        when = _date(meta.get("ep_supersedes_at"))
        notes.append(f"此值取代了 {len(replaced)} 条旧记录" + (f"（{when} 起）" if when else "") + "：" + "、".join(replaced[:3]))
    newer = str(superseded_by or meta.get("ep_superseded_by") or "").strip()
    if newer:
        when = _date(meta.get("ep_superseded_at") or meta.get("ep_valid_to"))
        notes.append("这是已被取代的旧值" + (f"（{when} 起失效）" if when else "") + f"，新值见 {newer}")
    conflicts = _ids(meta.get("ep_conflict_with"))
    if conflicts:
        notes.append("与另一条记录冲突，两条都保留：" + "、".join(conflicts[:3]))
    if str(meta.get("ep_needs_review") or "").strip().casefold() == "true":
        notes.append("它所依据的原始记录已被取代，这条归纳待复核")
    if str(meta.get("ep_host_generated_source") or "").strip().casefold() in ("true", "1"):
        notes.append("来源是宿主压缩摘要（模型写的回顾），不是用户原话")
    return notes


def annotate_row(row: dict, *, level: str | None, admitted: bool, reasons=None, lifecycle_meta: dict | None = None) -> dict:
    """给一条候选加统一的标注字段（不改正文）。"""
    meta = dict(row.get("metadata")) if isinstance(row.get("metadata"), dict) else {}
    meta.update(lifecycle_meta or {})
    row["confidence"] = confidence_for(level, admitted=admitted)
    label = source_authority_label(meta)
    if label:
        row["source_authority"] = label
    if not row.get("mentioned_at") and row.get("occurred_start"):
        row["time"] = str(row["occurred_start"])[:19]
    if not admitted:
        row["downgrade_reason"] = downgrade_note(reasons)
    notes = lifecycle_notes(meta, superseded_by=row.get("superseded_by"))
    if notes:
        row["lifecycle"] = notes
    return row


# ---------------------------------------------------------------- 去重与预算

def _norm_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).casefold()


ENV_FOLD_SAME_TEXT = "EVOLVING_PROFILE_FOLD_SAME_TEXT"
SAME_TEXT_LIST_MAX = 5


def fold_same_text_enabled(env=None) -> bool:
    return str((os.environ if env is None else env).get(ENV_FOLD_SAME_TEXT, "1")).strip().casefold() not in {"0", "off", "false", "no"}


def _row_confidence(row: dict) -> str:
    meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    return str(row.get("confidence") or (meta.get("_ccy_relevance") or {}).get("confidence") or "low")


def _row_id(row: dict) -> str:
    return str(row.get("id") or row.get("chunk_id") or "")


def fold_same_text(rows: list[dict]) -> tuple[list[dict], list[str]]:
    """同文折叠：一次返回里正文相同（规范化空白后）的候选只留一条（置信最高、名次最靠前者，保留它的全部字段与标注），
    其余折叠成这条上的 same_text_count 与 same_text_ids（最多列 SAME_TEXT_LIST_MAX 个），被折叠的副本仍可按编号回读。
    只在投递前做，不改库、不改检索。保持被保留条目的原有相对顺序。返回 (保留的行, 被折叠的编号)。"""
    groups: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        key = _norm_text(row.get("_full_text") or row.get("text") or row.get("content"))
        if key:
            groups.setdefault(key, []).append(index)
    drop: set[int] = set()
    folded_ids: list[str] = []
    out = [dict(r) if isinstance(r, dict) else r for r in rows]
    for indexes in groups.values():
        if len(indexes) < 2:
            continue
        def rank(i):
            row = rows[i]
            return (CONFIDENCE_RANK.get(_row_confidence(row), 2), row.get("_rank") if row.get("_rank") is not None else i, i)
        best = min(indexes, key=rank)
        others = [i for i in indexes if i != best]
        ids = [_row_id(rows[i]) for i in others if _row_id(rows[i])]
        out[best]["same_text_count"] = len(others)
        out[best]["same_text_ids"] = ids[:SAME_TEXT_LIST_MAX]
        drop.update(others)
        folded_ids.extend(ids)
    return [row for i, row in enumerate(out) if i not in drop], folded_ids


def same_text_note(row: dict) -> str:
    """折叠后保留条上的"另有 N 条同文"短句（钩子注入只渲染正文，字段到不了模型面前，所以写进正文）。"""
    count = int(row.get("same_text_count") or 0) if isinstance(row, dict) else 0
    if count <= 0:
        return ""
    ids = [str(i) for i in (row.get("same_text_ids") or []) if str(i)]
    return f"（另有 {count} 条同文" + (f"：{'、'.join(ids)}" + ("等" if count > len(ids) else "") if ids else "") + "）"


def fold_same_text_for_hook(rows: list[dict]) -> tuple[list[dict], list[str]]:
    """钩子侧的同文折叠：与 fold_same_text 相同，另把"另有 N 条同文"接在保留条的正文后面。"""
    kept, folded = fold_same_text(rows)
    for row in kept:
        note = same_text_note(row)
        if note:
            for key in ("text", "content"):
                if isinstance(row.get(key), str) and row[key] and not row[key].endswith(note):
                    row[key] = row[key] + note
                    break
    return kept, folded


def fold_near_dup_rows(rows: list[dict], *, threshold=None) -> tuple[list[dict], list[str]]:
    """近似重复折叠（WP-805，开关 pack_near_dup_fold）：rows 已按交付顺序排好；后面的行与前面保留的某行
    文字高度重复（数字/版本号/否定词不同的不算）就折叠到保留行上，记 near_dup_count 与 near_dup_ids（可按编号回读）。
    完全相同的文字由 fold_same_text 管，这里只补"几乎相同"。返回 (保留的行, 被折叠的编号)。"""
    texts = [str(r.get("_full_text") if r.get("_full_text") is not None else (r.get("text") or r.get("content") or "")) for r in rows]
    folds = pack_dedupe.fold_near_dups(texts, threshold=pack_dedupe.clean_threshold(threshold),
                                       protected={i for i, r in enumerate(rows) if (r.get("lifecycle") or r.get("state") in {"conflicting", "superseded"})})
    if not folds:
        return rows, []
    drop, folded_ids = set(), []
    out = [dict(r) if isinstance(r, dict) else r for r in rows]
    for kept, folded in folds.items():
        ids = [_row_id(rows[i]) for i in folded if _row_id(rows[i])]
        out[kept]["near_dup_count"] = len(folded)
        out[kept]["near_dup_ids"] = ids[:pack_dedupe.LIST_MAX]
        drop.update(folded)
        folded_ids.extend(ids)
    return [row for i, row in enumerate(out) if i not in drop], folded_ids


def dedupe_verbatim(rows: list[dict]) -> tuple[list[dict], list[str]]:
    """逐字重复只留一条（硬过滤三类之一）。默认走同文折叠（留置信最高的并记副本编号）；开关关掉回到只留第一条。"""
    if fold_same_text_enabled():
        return fold_same_text(rows)
    seen, kept, dropped = set(), [], []
    for row in rows:
        key = _norm_text(row.get("_full_text") or row.get("text"))
        if key and key in seen:
            dropped.append(str(row.get("id")))
            continue
        seen.add(key)
        kept.append(row)
    return kept, dropped


_SENTENCE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")


def _query_terms(query: str) -> list[str]:
    terms = re.findall(r"[A-Za-z0-9][A-Za-z0-9_.\-]{1,}", str(query or ""))
    for run in re.findall(r"[㐀-鿿]{2,}", str(query or "")):
        terms.extend(run[i:i + 2] for i in range(len(run) - 1))
    return list(dict.fromkeys(t.casefold() for t in terms))


def _hit_window(text: str, terms: list[str], limit: int) -> str:
    """没有能整句放下的命中句时：取第一个命中词附近的一段（前 1/3、后 2/3）。"""
    lowered = text.casefold()
    positions = [lowered.find(t) for t in terms if t in lowered]
    if not positions:
        return text[:limit]
    start = max(0, min(positions) - limit // 3)
    return ("…" if start else "") + text[start:start + limit]


def _fire(mechanism_id, changed=None, **kw):
    """触发计数（见 mechanism_fires）；拿不到模块就什么都不做。"""
    try:
        from lib.mechanism_fires import fire
        fire(mechanism_id, changed, **kw)
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("recall_delivery._fire", quiet_exc)


def key_sentence_excerpt(text: str, query: str, limit: int, *, lead: bool = True) -> tuple[str, bool]:
    """超长正文压到 limit 字以内，保持原顺序。

    lead=True：保留开头一句，再按与问题的词重合度挑句子（高置信候选）。
    lead=False：只挑与问题重合的句子，没有就取命中词附近一段（低置信候选的短预览）。"""
    text = str(text or "")
    if len(text) <= limit:
        return text, False
    sentences = [m.group(0) for m in _SENTENCE.finditer(text) if m.group(0).strip()]
    if not sentences:
        return text[:limit], True
    terms = _query_terms(query)
    hits = [sum(1 for t in terms if t in sentence.casefold()) for sentence in sentences]
    scored = sorted(range(len(sentences)), key=lambda i: (-hits[i], i))
    if not lead:
        chosen, used = set(), 0
        for i in scored:
            if hits[i] == 0 and chosen:
                break
            if used + len(sentences[i]) + 1 > limit:
                continue
            chosen.add(i)
            used += len(sentences[i]) + 1
        if not chosen or (any(hits) and not any(hits[i] for i in chosen)):
            return _hit_window(text, terms, limit) + "…", True
        return _join(sentences, chosen, limit), True
    chosen, used = {0}, len(sentences[0])
    for i in scored:
        if i in chosen:
            continue
        if used + len(sentences[i]) + 1 > limit:
            continue
        chosen.add(i)
        used += len(sentences[i]) + 1
    return _join(sentences, chosen, limit), True


def _join(sentences: list[str], chosen: set[int], limit: int) -> str:
    parts, last = [], -1
    for i in sorted(chosen):
        if (last >= 0 and i != last + 1) or (last < 0 and i > 0):
            parts.append("…")
        parts.append(sentences[i])
        last = i
    excerpt = "".join(parts)
    return (excerpt[:limit] if len(excerpt) > limit else excerpt) + "…"


ENV_LOW_TOP_RANK = "EVOLVING_PROFILE_LOW_CONF_TOP_RANK"


def low_conf_top_rank(settings: dict | None = None, env=None) -> int:
    """低置信候选里检索名次靠前的前 N 名按正常预览给（默认 0 = 关）。依据：验收补测里 94% 的候选落在低置信档、
    65% 的题目标只在低置信档，置信档区分度弱，名次才有区分度（前 20 名含目标 182/242）。"""
    env = os.environ if env is None else env
    raw = env.get(ENV_LOW_TOP_RANK)
    if raw is None or str(raw).strip() == "":
        raw = (settings or {}).get("low_confidence_top_rank")
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def fit_budget(rows: list[dict], query: str, *, char_budget: int, preview_chars: int, min_item_chars: int,
               low_preview_chars: int | None = None, low_top_rank: int = 0) -> list[dict]:
    """分层预览：高/中置信每条按 preview_chars 取关键句；低置信按 low_preview_chars 取命中词附近的关键句。
    总量超预算时等比压缩每条（不低于 min_item_chars），不砍掉后面的条目。"""
    def full(row):
        return str(row.get("_full_text") if row.get("_full_text") is not None else row.get("text") or "")

    def is_low(row):
        if not low_preview_chars or row.get("confidence") != "low":
            return False
        return not (low_top_rank and row.get("_rank") is not None and int(row["_rank"]) < int(low_top_rank))

    def limit(row, per_item):
        if is_low(row):
            return min(per_item, int(low_preview_chars))
        return per_item
    per_item = preview_chars
    total = sum(min(len(full(r)), limit(r, per_item)) for r in rows)
    if rows and total > char_budget:
        per_item = max(min_item_chars, char_budget // len(rows))
    for row in rows:
        low = is_low(row)
        text, cut = key_sentence_excerpt(full(row), query, limit(row, per_item), lead=not low)
        row["text"] = text
        row["text_truncated"] = cut
    if rows:
        _fire("per_item_preview_cut", any(r["text_truncated"] for r in rows))
    return rows


def confidence_header(rows: list[dict], discovered: int, *, judged: bool = False) -> dict:
    """包头：诚实说明这一页是什么。"""
    counts = {level: sum(1 for r in rows if r.get("confidence") == level) for level in ("high", "medium", "low")}
    if not rows:
        note = "检索没有发现候选。" if not discovered else "发现的候选全部因权限、撤回或重复被排除。"
    elif not counts["high"] and not counts["medium"]:
        note = "以下均为低置信候选：与问题的用词重合不高，可能是换了说法，也可能确实没有记录。已按检索名次排列，先核对前几条。"
    elif counts["low"]:
        note = (f"按检索名次排列，先核对前几条；其中 {counts['high'] + counts['medium']} 条为高/中置信，{counts['low']} 条为低置信。"
                "置信度只反映用词重合，低置信也可能是换了说法的正确答案。") if not confidence_order() else (
            f"前 {counts['high'] + counts['medium']} 条为高/中置信；其后 {counts['low']} 条为低置信候选，已标明降级原因，按需取用。")
    else:
        note = "以下均为高/中置信候选。"
    if judged and rows:
        related = counts["high"] + counts["medium"]
        note = (f"置信度由重排模型读过问题和正文后给出：{related} 条相关，{counts['low']} 条看着关系不大（只留短预览，偶有漏判，前面不够用时可按编号回读）。" if related else
                "重排模型认为以下候选都与问题关系不大，很可能没有这件事的记录；可换个说法再查一次。")
    return {"counts": counts, "all_low_confidence": bool(rows) and not counts["high"] and not counts["medium"], "note": note,
            "semantics": "confidence 是检索侧对内容关联的判断，不是事实核实；关键结论仍需 read_source 回读原文。"}


def lean_row(row: dict) -> dict:
    """annotate 档逐条去掉重复的固定字段（公共说明放包头），把篇幅留给正文。"""
    if row.get("authority") == "unverified_source_claim; fact type is not speaker authority":
        row.pop("authority")
    if row.get("state") == "valid":
        row.pop("state")
    day = str(row.get("mentioned_at") or "")[:10]
    for key in ("occurred_start", "occurred_end"):
        if day and str(row.get(key) or "")[:10] == day:
            row.pop(key)
    return row


def confidence_order(env=None) -> bool:
    """EP_RECALL_ORDER=confidence 恢复旧顺序（高/中置信在前）。默认按检索名次。

    置信档只看用词重合，会把换了说法的正确答案排到几十名之后。2026-12-22 同一批候选只换顺序（73 题）：
    目标进前 6 名从 53 题升到 61 题，平均倒数名次 0.537 → 0.618。置信档照常标在每条上。"""
    return str((os.environ if env is None else env).get("EP_RECALL_ORDER", "")).strip().casefold() == "confidence"


def order_by_confidence(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda r: CONFIDENCE_RANK.get(r.get("confidence"), 2))


# ---------------------------------------------------------------- K4 历史效用标注（只标注）

ENV_UTILITY_ANNOTATE = "EP_UTILITY_ANNOTATE"
_UTILITY_LOOKUP: dict = {}


def utility_annotate_enabled(env=None) -> bool:
    value = str((os.environ if env is None else env).get(ENV_UTILITY_ANNOTATE, "1")).strip().casefold()
    return value not in {"0", "false", "off", "no"}


def utility_lookup(env=None):
    """信用库存在才建只读连接（按路径缓存）；不存在返回 None——读路径零开销。"""
    if not utility_annotate_enabled(env):
        return None
    try:
        from lib.utility_config import load_config, resolve_path
        cfg = load_config()
        path = resolve_path(cfg, "credits_db")
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("recall_delivery.utility_lookup", quiet_exc)
        return None
    if not path.exists():
        return None
    key = str(path)
    if key not in _UTILITY_LOOKUP:
        try:
            from lib.utility_credits import UtilityLookup
            _UTILITY_LOOKUP[key] = UtilityLookup(path, cfg)
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("recall_delivery.utility_lookup", quiet_exc)
            return None
    return _UTILITY_LOOKUP[key]


def annotate_utility(rows: list, *, host: str | None = None, env=None, lookup=None) -> list:
    """给候选加紧凑的 utility_hint（有历史效用数据才加）；条数、顺序、其余字段都不变。"""
    lookup = lookup if lookup is not None else utility_lookup(env)
    if lookup is None or not rows:
        return rows
    family = None
    try:
        from lib.utility_config import family_of_host
        family = family_of_host(lookup.cfg, host) if host else None
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("recall_delivery.annotate_utility", quiet_exc)
        family = None
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        try:
            hint = lookup.annotation(str(row["id"]), family) or (lookup.annotation(str(row["id"])) if family else None)
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("recall_delivery.annotate_utility", quiet_exc)
            hint = None
        if hint:
            row["utility_hint"] = f"{hint['label_zh']}（n={hint['n']}，仅供参考）"
    _fire("utility_annotate_read", any(isinstance(r, dict) and r.get("utility_hint") for r in rows))
    return rows


def rank_by_corrections(rows: list, *, env=None, lookup=None) -> list:
    """被用户点名纠正过的记忆小幅后移（乘数见 UtilityLookup.correction_multiplier），条数不变。

    一条都没有时原样返回同一个列表。关闭：config/utility.json correction_ranking.enabled=false，或 EP_UTILITY_ANNOTATE=0。"""
    lookup = lookup if lookup is not None else utility_lookup(env)
    if lookup is None or len(rows) < 2:
        return rows
    try:
        factors = [lookup.correction_multiplier(str(r.get("id") or "")) for r in rows]
        if all(f == 1.0 for f in factors):
            return rows
        from lib.source_role_rank import rank_scores
        base = rank_scores(rows)
        order = sorted(range(len(rows)), key=lambda i: (-base[i] * factors[i], i))
        _fire("utility_annotate_read", True)
        return [rows[i] for i in order]
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("recall_delivery.rank_by_corrections", quiet_exc)
        return rows


# ---------------------------------------------------------------- 钩子侧：零重合候选的降级预览

DEMOTED_PREVIEW_CHARS = 48


def demoted_preview(text: str, number: int, limit: int = DEMOTED_PREVIEW_CHARS) -> str:
    """零重合候选的最短预览：编号加开头一小段；来源编号保留在证据字段里，需要时用 read_source 回读。"""
    flat = " ".join(str(text or "").split())
    head = flat[:limit] + ("…" if len(flat) > limit else "")
    return f"（弱关联{number}，与本轮提问词面无重合，仅留开头）{head}"
