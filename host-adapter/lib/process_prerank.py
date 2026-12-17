"""过程记忆候选的预排序（进入通用相关度判定之前）。

通用相关度模块给出的分数是离散的序数（强/中/弱 + 覆盖率），同分时保持输入顺序。
过程记忆里大量候选同分，真正含问题关键片段的记录常排在第 9 位以后。本模块只做一件事：
在候选交给 `apply_relevance_policy` 之前，按"查询词在正文里的稀有度加权命中"重排输入顺序，
让同分时含关键片段的记录靠前。它不过滤任何候选、不改任何分数，只改同分的先后。

开关 EVOLVING_PROFILE_PROCESS_PRERANK（默认关；见报告里的 dev 验证）。
"""
from __future__ import annotations

import math
import os
import re
from typing import Any

_LATIN = re.compile(r"[a-z0-9]+(?:[_./:-][a-z0-9]+)*")
_CJK = re.compile(r"[㐀-鿿]+")
_STOP_CJK = ("怎么", "什么", "为什么", "之前", "后来", "是怎么", "那次", "是什么", "有没有", "一下", "这个", "那个", "如何", "处理", "问题", "情况")


def prerank_enabled() -> bool:
    return str(os.environ.get("EVOLVING_PROFILE_PROCESS_PRERANK", "0")).strip().casefold() in {"1", "true", "on", "yes"}


def query_terms(query: str) -> set[str]:
    lowered = str(query or "").casefold()
    terms = {t for t in _LATIN.findall(lowered) if len(t) > 1}
    cjk = lowered
    for stop in _STOP_CJK:
        cjk = cjk.replace(stop, " ")
    for run in _CJK.findall(cjk):
        for width in (2, 3, 4):
            terms.update(run[i:i + width] for i in range(len(run) - width + 1))
    return terms


def _text_of(record: dict[str, Any]) -> str:
    parts = [str(record.get("text") or "")]
    for key in ("failure_signature", "repair_actions"):
        value = record.get(key)
        if isinstance(value, list):
            parts.extend(str(v) for v in value)
    return " ".join(parts).casefold()


def preorder(query: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """返回新顺序的列表（稳定排序：得分相同保持原顺序）。"""
    terms = query_terms(query)
    if not terms or len(records) < 2:
        return list(records)
    texts = [_text_of(r) for r in records]
    distinct = {t: None for t in texts}
    n = max(1, len(distinct))
    df = {term: sum(1 for t in distinct if term in t) for term in terms}
    idf = {term: math.log(1 + n / (1 + d)) for term, d in df.items() if d}
    cache: dict[str, float] = {}

    def score(text: str) -> float:
        if text not in cache:
            # 长词（3-4 字或拉丁整词）比 2 字片段更能说明话题，按长度加权
            cache[text] = sum(idf[term] * (1.0 if len(term) <= 2 else 1.6) for term in idf if term in text)
        return cache[text]

    order = sorted(range(len(records)), key=lambda i: -score(texts[i]))
    return [records[i] for i in order]


_LEVEL_RANK = {"strong": 0, "medium": 1, "weak": 2}
_CASE_WORDS = re.compile(r"故障|修复|经验|实际|案例|复盘|failure|repair|fix|incident|case|retrospective", re.I)


def rerank(query: str, main_query: str | None, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """通用相关度判定之后的重排：只在同一相关度档位（强/中/弱）内，用词面稀有度加权命中替代
    通用模块那串近似随机的同档小数分值；档位之间的先后、`故障/修复` 类问题的执行案例优先都保持不变。
    不增删任何一行，也不改任何字段。"""
    terms = query_terms(query)
    if not terms or len(rows) < 2:
        return list(rows)
    texts = [_text_of(r) for r in rows]
    distinct = {t: None for t in texts}
    n = max(1, len(distinct))
    idf = {}
    for term in terms:
        d = sum(1 for t in distinct if term in t)
        if d:
            idf[term] = math.log(1 + n / (1 + d))
    lex = {t: sum(idf[term] * (1.0 if len(term) <= 2 else 1.6) for term in idf if term in t) for t in distinct}
    wants_cases = bool(_CASE_WORDS.search(str(main_query or query)))
    role = {"execution_case": 0, "source_claim": 1, "mechanism_discussion": 2}

    def key(i: int):
        row = rows[i]
        return ((role.get(row.get("candidate_role"), 1) if wants_cases else 0), _LEVEL_RANK.get(row.get("relevance_level"), 3),
                -lex[texts[i]], -float(row.get("relevance_score") or 0.0))
    return [rows[i] for i in sorted(range(len(rows)), key=key)]
