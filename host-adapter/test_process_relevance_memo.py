"""过程记忆相关度分类记忆化：开关、结果逐字节一致、并发隔离、守门（上游读到新键就报错）。"""
import inspect
import json
import re
import threading

from lib import recall_relevance as rr
from lib.process_memory import ProcessMemoryStore
from lib import process_relevance_memo as memo


TS = "2026-01-01T00:00:00+00:00"


def _store(tmp_path, n_dup=30):
    store = ProcessMemoryStore(tmp_path / "store.json")
    texts = ["pagination filtering before offset", "potato soup recipe", "retry the failing deploy script after fixing the path",
             "tool=refresh_runtime_guidance; outcome=ambiguous", "修复了连接超时的问题，重试后恢复"]
    for i in range(n_dup):
        for j, text in enumerate(texts):
            store._append({"process_memory_id": f"pm_{i}_{j}", "kind": "episode", "maturity": "verified", "text": text,
                           "source_trace_ids": [f"pm_src_{i}"], "created_at": TS, "updated_at": TS, "primary_context": {"session_id": f"s{i}"}})
    store._append({"created_at": TS, "updated_at": TS, "process_memory_id": "pm_ctx", "kind": "episode", "maturity": "verified", "text": "pagination filtering before offset",
                   "scope_verification": {"status": "verified", "source": "x"}, "primary_context": {"project": "demo"}})
    return store


def _dump(store, query, **kw):
    page = store.search_page(query, include_unverified=True, limit=50, **kw)
    return json.dumps(page, ensure_ascii=False, sort_keys=True)


def test_memo_gives_identical_results_and_computes_less(tmp_path, monkeypatch):
    store = _store(tmp_path)
    for query in ["pagination filtering offset", "重试 连接超时 修复", "deploy script path", "没有任何相关内容的问题xyz"]:
        monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_RELEVANCE_MEMO", "0")
        plain = _dump(store, query)
        monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_RELEVANCE_MEMO", "1")
        before = dict(memo.STATS)
        fast = _dump(store, query)
        assert fast == plain
        calls = memo.STATS["calls"] - before["calls"]
        computed = memo.STATS["computed"] - before["computed"]
        assert calls > 100 and computed <= 10


def test_switch_off_does_not_touch_classifier(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_RELEVANCE_MEMO", "0")
    original = rr.classify_candidate
    store = _store(tmp_path, 2)
    before = dict(memo.STATS)
    _dump(store, "pagination filtering offset")
    assert rr.classify_candidate is original and memo.STATS == before


def test_classifier_restored_after_error_and_other_threads_bypass(monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_RELEVANCE_MEMO", "1")
    original = rr.classify_candidate
    seen = {}
    with memo.memoized_classification():
        assert rr.classify_candidate is not original
        t = threading.Thread(target=lambda: seen.update(r=rr.classify_candidate("x y", {"text": "x y z"})))
        t.start(); t.join()
        before = memo.STATS["calls"]
    assert seen["r"]["level"] in {"strong", "medium", "weak", "none", "unknown"}
    assert memo.STATS["calls"] == before
    assert rr.classify_candidate is original
    try:
        with memo.memoized_classification():
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert rr.classify_candidate is original


def test_returned_relation_is_not_shared_between_records(monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_RELEVANCE_MEMO", "1")
    with memo.memoized_classification():
        a = rr.classify_candidate("pagination", {"text": "pagination offset"})
        a["candidate_role"] = "mutated"
        b = rr.classify_candidate("pagination", {"text": "pagination offset"})
    assert "candidate_role" not in b


def test_upstream_guard_classifier_reads_only_known_record_keys():
    """记忆化键只覆盖 正文 + source_context + scope_verification + primary_context；上游若读了别的键必须同步改键。"""
    source = "".join(inspect.getsource(fn) for fn in (rr.classify_candidate, rr.subject_witness, rr.task_scope_alignment, rr.subject_contract))
    keys = set(re.findall(r"record\.get\(['\"](\w+)['\"]", source)) | set(re.findall(r"record\[['\"](\w+)['\"]", source))
    assert keys <= {"source_context", "scope_verification", "primary_context"}, keys
