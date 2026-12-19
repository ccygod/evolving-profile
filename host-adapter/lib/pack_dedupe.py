"""打包层的两个减负动作（WP-805）：近似重复折叠、单条限长。

背景：候选已排好序，正确的那条有时排进前列却因字数预算被挤掉。主要原因是内容拥挤——
前 20 条里常有近四分之一是近似重复，一条很长的情景纪要又能吃掉大半预算。

原则（用户已定）：宁多勿漏。这里不设条数上限、不按相关度丢内容，只做两件事：
1. 近似重复折叠（开关 pack_near_dup_fold，默认关）：后面的候选与前面已保留的某条高度重复就折叠，
   在保留条后面记"另有 N 条相近"，被折叠条目的编号保留，可按编号回读。
2. 单条限长（开关 pack_item_quota，默认关）：单条超过总预算的一个比例就截到该比例，
   截断尽量落在句子或段落边界，并标明可回读全文。省下的预算自然顺延给后面的候选。

分工：完全相同的文字由 recall_delivery.fold_same_text（同文折叠，默认开）管；
recall.dedupe_recall_results 在检索合并阶段做一次宽松的近似去重（直接丢弃）；
本模块管的是打包时仍然留下来的"文字近似重复"，只折叠不丢弃，且数字、日期、版本号不同、否定词不同的不算重复。
"新值取代旧值"不在这里处理。不调模型、不算向量。
"""
from __future__ import annotations

import os
import re
import unicodedata

ENV_NEAR_DUP_FOLD = "EVOLVING_PROFILE_PACK_NEAR_DUP_FOLD_ENABLED"
ENV_ITEM_QUOTA = "EVOLVING_PROFILE_PACK_ITEM_QUOTA_ENABLED"

DEFAULT_THRESHOLD = 0.9
DEFAULT_QUOTA_RATIO = 0.25
MIN_QUOTA_CHARS = 120      # 总预算很小时单条也不低于这个字数
MIN_FOLD_CHARS = 20        # 太短的文本不折叠（短句偶然重合度高）
NGRAM = 3
LIST_MAX = 5               # 折叠标注里最多列几个编号

QUOTA_MARKER = "（已截短，可按编号回读全文）"

_TRUE = {"1", "on", "true", "yes"}
_FALSE = {"0", "off", "false", "no"}
_NUMBER = re.compile(r"\d+(?:[.:/\-]\d+)*")
_NEGATION = re.compile(r"不|未|没有|没|无|非|否|别|勿|\bnot\b|\bno\b|\bnever\b|n't", re.IGNORECASE)
_TRAILING_NOTE = re.compile(r"\s*（另有 \d+ 条(?:同文|相近)[^）]*）\s*$")
_BOUNDARIES = ("\n\n", "。", "！", "？", "；", "!", "?", ";", "\n", ". ")


def switch_enabled(config_value, env_name: str, env=None) -> bool:
    """环境变量优先（评测 A/B 用），其次配置值，缺省关。"""
    env = os.environ if env is None else env
    raw = str(env.get(env_name) or "").strip().casefold()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    if isinstance(config_value, str):
        return config_value.strip().casefold() in _TRUE
    return bool(config_value)


def _float(value, default: float, lo: float, hi: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, number))


def clean_threshold(value) -> float:
    return _float(value, DEFAULT_THRESHOLD, 0.5, 1.0)


def clean_ratio(value) -> float:
    return _float(value, DEFAULT_QUOTA_RATIO, 0.05, 1.0)


# ------------------------------------------------------------------ 近似重复

def _profile(text: str) -> dict:
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = _TRAILING_NOTE.sub("", value)
    numbers = _NUMBER.findall(value)
    negations = len(_NEGATION.findall(value))
    squeezed = re.sub(r"[\W_]+", "", value, flags=re.UNICODE).casefold()
    grams = {squeezed[i:i + NGRAM] for i in range(max(1, len(squeezed) - NGRAM + 1))} if squeezed else set()
    return {"len": len(squeezed), "grams": grams, "numbers": numbers, "negations": negations}


def near_duplicate(later: dict, kept: dict, threshold: float) -> bool:
    """later 是否应折叠进 kept。两个条件满足其一：
    - Jaccard ≥ 阈值，且数字序列完全一致；
    - later 比 kept 短、几乎被 kept 包含（包含度 ≥ 阈值），且 later 里的数字都出现在 kept 里。
    否定词个数不同一律不算。"""
    if later["len"] < MIN_FOLD_CHARS or kept["len"] < MIN_FOLD_CHARS:
        return False
    if later["negations"] != kept["negations"]:
        return False
    a, b = later["grams"], kept["grams"]
    inter = len(a & b)
    if not inter:
        return False
    if sorted(later["numbers"]) == sorted(kept["numbers"]) and inter / len(a | b) >= threshold:
        return True
    return (later["len"] <= kept["len"] and inter / len(a) >= threshold
            and set(later["numbers"]) <= set(kept["numbers"]))


def fold_near_dups(texts: list[str], *, threshold: float = DEFAULT_THRESHOLD, protected=None) -> dict[int, list[int]]:
    """texts 已按交付顺序排好。返回 {被保留条下标: [折叠进它的后面条下标]}。
    protected：不参与折叠的下标集合（既不折叠别人，也不被折叠，例如冲突/待核验条）。每条只折叠进最早的相似保留条。"""
    threshold = clean_threshold(threshold)
    protected = set(protected or ())
    profiles = [_profile(t) for t in texts]
    kept: list[int] = []
    folds: dict[int, list[int]] = {}
    for index, profile in enumerate(profiles):
        target = None
        if index not in protected:
            for k in kept:
                if k not in protected and near_duplicate(profile, profiles[k], threshold):
                    target = k
                    break
        if target is None:
            kept.append(index)
        else:
            folds.setdefault(target, []).append(index)
    return folds


def near_dup_note(count: int, ids) -> str:
    """"另有 N 条相近"短句，列出至多 LIST_MAX 个可回读的编号。"""
    if count <= 0:
        return ""
    shown = [str(i) for i in ids if str(i)][:LIST_MAX]
    tail = ("：" + "、".join(shown) + ("等" if count > len(shown) else "")) if shown else ""
    return f"（另有 {count} 条相近{tail}）"


# ------------------------------------------------------------------ 单条限长

def quota_chars(total_budget: int, ratio) -> int:
    return max(MIN_QUOTA_CHARS, int(int(total_budget) * clean_ratio(ratio)))


def truncate_at_boundary(text: str, limit: int) -> tuple[str, bool]:
    """截到 limit 字以内，尽量落在段落或句子结尾（边界要落在后半段才用，否则硬截）。返回 (文本, 是否截了)。"""
    text = str(text or "")
    limit = max(0, int(limit))
    if len(text) <= limit:
        return text, False
    window = text[:limit]
    best = -1
    for mark in _BOUNDARIES:
        pos = window.rfind(mark)
        if pos >= 0:
            best = max(best, pos + len(mark.rstrip(" ")) if mark == ". " else pos + len(mark))
    if best >= limit // 2:
        window = window[:best]
    return window.rstrip(), True
