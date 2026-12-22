"""过程记忆检索的相关度分类记忆化（只做提速，不改任何判定结果）。

背景：过程记忆库的记录多，但正文去重后种类少得多（大多是重复的工具回执）。`classify_candidate` 是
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
from collections import OrderedDict
from contextlib import contextmanager
from typing import Any, Iterator

from lib import recall_relevance as _rr

_LOCK = threading.RLock()
_PURE_TEXT_FUNCTIONS = ("_terms", "_scope_terms", "_semantic_text")
# 跨调用常驻的内容侧缓存：只缓存 _scope_terms（正文侧最贵的一项，且结果集较小），按条数封顶、
# 超长文本不缓存。设 0 关闭。宿主适配器是按会话常驻的进程，同会话第二次起检索受益。
_PERSIST_MAX = int(os.environ.get("EVOLVING_PROFILE_PROCESS_TERMS_CACHE", "512") or 0)
_PERSIST_TEXT_LIMIT = 1500
_PERSIST: "OrderedDict[tuple, frozenset]" = OrderedDict()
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
    # 查询侧的文本函数（_terms / _scope_terms / _semantic_text）是只依赖入参文本的纯函数，
    # 同一次检索里对同一个查询会被每条候选重复算一遍；这里按入参做单次调用内的缓存。
    # 集合类结果每次返回副本（调用方会就地 update）。缓存随本次调用结束丢弃，不跨调用常驻。
    originals = {name: getattr(_rr, name) for name in _PURE_TEXT_FUNCTIONS}
    text_caches: dict[str, dict] = {name: {} for name in _PURE_TEXT_FUNCTIONS}

    def wrap(name):
        inner = originals[name]
        store = text_caches[name]
        copy_result = name in {"_terms", "_scope_terms"}

        def cached(text, *args, **kwargs):
            if threading.get_ident() != owner or kwargs or not isinstance(text, str):
                return inner(text, *args, **kwargs)
            key = (text, args)
            hit = store.get(key)
            if hit is None:
                persist = name == "_scope_terms" and _PERSIST_MAX > 0 and len(text) <= _PERSIST_TEXT_LIMIT
                if persist:
                    kept = _PERSIST.get(key)
                    if kept is not None:
                        _PERSIST.move_to_end(key)
                        hit = store[key] = kept
                if hit is None:
                    hit = store[key] = inner(text, *args)
                    if persist:
                        hit = store[key] = frozenset(hit)
                        _PERSIST[key] = hit
                        while len(_PERSIST) > _PERSIST_MAX:
                            _PERSIST.popitem(last=False)
            return set(hit) if copy_result else hit
        return cached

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
        for name in _PURE_TEXT_FUNCTIONS:
            setattr(_rr, name, wrap(name))
        try:
            yield
        finally:
            if cache:  # 只省时间、不改结果：恒记未改变
                try:
                    from lib.mechanism_fires import fire
                    fire("process_relevance_memo", False)
                except Exception:  # noqa: BLE001
                    pass
            _rr.classify_candidate = original
            for name, fn in originals.items():
                setattr(_rr, name, fn)
