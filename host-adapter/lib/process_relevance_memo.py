"""过程记忆检索的相关度分类记忆化（只做提速，不改任何判定结果）。

背景：过程记忆库有约 1.6 万条记录，但正文去重后只有约 1 千种。`classify_candidate` 是
纯函数，只读 query、main_query、记录正文（_CONTENT_FIELDS 拼接）以及记录里的
`source_context`、`scope_verification`、`primary_context` 三个字段（其中 primary_context
仅在 scope_verification 非空时参与判定）。守门测试会扫描上游源码，读到别的记录键就报错。同一次检索里这些输入
相同的记录只需分类一次。本模块在一次 `apply_relevance_policy` 调用期间，把
`recall_relevance.classify_candidate` 临时换成带缓存的同签名包装，调用结束即还原；
`apply_relevance_policy` 本体、排序、审计字段一概不动。

开关：环境变量 EVOLVING_PROFILE_PROCESS_RELEVANCE_MEMO，默认开（"0/false/off/no" 关闭）。
只对发起调用的线程生效，其他线程照常走原函数。
"""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from lib import recall_relevance as _rr

_LOCK = threading.RLock()
STATS: dict[str, int] = {"calls": 0, "computed": 0}


def memo_enabled() -> bool:
    return str(os.environ.get("EVOLVING_PROFILE_PROCESS_RELEVANCE_MEMO", "1")).strip().casefold() not in {"0", "false", "off", "no", ""}


def _record_key(record: Any) -> tuple | None:
    """分类函数读到的全部记录输入；任何一项无法稳定序列化就不缓存（返回 None）。"""
    if not isinstance(record, dict):
        return None
    try:
        witness = record.get("source_context")
        verification = record.get("scope_verification")
        # primary_context 只在 scope_verification 非空时才会被 subject_witness 读到；
        # 否则不计入键，避免每个会话一个键把去重打散。多数记录这三项都为空，不必序列化。
        return (_rr._content(record),
                json.dumps(witness, ensure_ascii=False, sort_keys=True, default=str) if witness else None,
                json.dumps(verification, ensure_ascii=False, sort_keys=True, default=str) if verification else None,
                json.dumps(record.get("primary_context"), ensure_ascii=False, sort_keys=True, default=str) if verification else None)
    except (TypeError, ValueError):
        return None


@contextmanager
def memoized_classification() -> Iterator[None]:
    if not memo_enabled():
        yield
        return
    owner = threading.get_ident()
    original = _rr.classify_candidate
    cache: dict[tuple, dict] = {}

    def classify(query, record, main_query=None):
        if threading.get_ident() != owner:
            return original(query, record, main_query)
        STATS["calls"] += 1
        key = _record_key(record)
        if key is None:
            STATS["computed"] += 1
            return original(query, record, main_query)
        full = (str(query), None if main_query is None else str(main_query), key)
        hit = cache.get(full)
        if hit is None:
            STATS["computed"] += 1
            hit = cache[full] = original(query, record, main_query)
        # 调用方会在返回的字典上追加键，所以每次给一份顶层副本；内层结构只读。
        return dict(hit)

    with _LOCK:
        _rr.classify_candidate = classify
        try:
            yield
        finally:
            _rr.classify_candidate = original
