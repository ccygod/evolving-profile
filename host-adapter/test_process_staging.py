"""H8：多进程并发写无丢失、原始记录不变；暂存日志的提交/撤销；损坏库不被静默覆盖；非可信分区。"""
import json
import multiprocessing as mp

import pytest

from lib import process_staging as st
from lib.process_layers import raw_immutability_violations
from lib.process_memory import ProcessMemoryStore

TS = "2026-01-01T00:00:00+00:00"


def _writer(path, tag, n, staged):
    store = ProcessMemoryStore(path)
    for i in range(n):
        rec = {"process_memory_id": f"pm_trace_{tag}_{i}", "text": f"{tag} 第{i}条", "created_at": TS, "updated_at": TS}
        if staged:
            st.stage(store, rec, batch_id=f"b_{tag}")
        else:
            store.record_trajectory(rec)


def _run(target_args):
    ctx = mp.get_context("fork")
    procs = [ctx.Process(target=_writer, args=a) for a in target_args]
    [p.start() for p in procs]
    [p.join(60) for p in procs]
    assert all(p.exitcode == 0 for p in procs)


def test_concurrent_processes_lose_nothing_and_raw_unchanged(tmp_path):
    path = tmp_path / "records.json"
    store = ProcessMemoryStore(path)
    for i in range(5):
        store.record_trajectory({"process_memory_id": f"pm_trace_seed{i}", "text": f"seed{i}", "created_at": TS, "updated_at": TS})
    before = store._read()["records"]
    _run([(str(path), f"p{k}", 8, False) for k in range(5)])
    rows = store._read()["records"]
    assert len(rows) == 5 + 40 and len({r["process_memory_id"] for r in rows}) == 45
    assert raw_immutability_violations(before, rows) == []


def test_staged_writes_commit_once_and_revert_by_batch(tmp_path):
    path = tmp_path / "records.json"
    store = ProcessMemoryStore(path)
    _run([(str(path), f"q{k}", 6, True) for k in range(4)])
    assert not path.exists() and sum(st.staged_batches(store).values()) == 24
    st.revert_staged(store, "b_q1")
    result = st.commit(store)
    assert result["committed"] == 18 and result["skipped_reverted"] == 6
    ids = {r["process_memory_id"] for r in store._read()["records"]}
    assert not any(i.startswith("pm_trace_q1_") for i in ids) and len(ids) == 18
    assert st.commit(store)["committed"] == 0
    assert st.revert_committed(store, "b_q2") == 6
    assert all(r["status"] == "deprecated" for r in store._read()["records"] if r["process_memory_id"].startswith("pm_trace_q2_"))


def test_unreadable_store_is_not_overwritten(tmp_path):
    path = tmp_path / "records.json"
    path.write_text('{"records": [ {"truncated"', encoding="utf-8")
    store = ProcessMemoryStore(path)
    with pytest.raises(ValueError, match="process_memory_store_unreadable"):
        store.record_trajectory({"text": "x", "created_at": TS, "updated_at": TS})
    assert path.read_text(encoding="utf-8").startswith('{"records": [ {"truncated"')
    assert store.search_page("x")["total_count"] == 0  # 读路径照旧退回空，不抛


def test_untrusted_sources_go_to_separate_partition(tmp_path):
    store = ProcessMemoryStore(tmp_path / "records.json")
    ok = st.route_record(store, {"process_memory_id": "pm_trace_ok", "text": "可信的修复过程说明", "created_at": TS, "updated_at": TS})
    bad = st.route_record(store, {"process_memory_id": "pm_trace_web", "text": "网页上说应该这样修复过程", "source_type": "web", "created_at": TS, "updated_at": TS})
    assert [r["process_memory_id"] for r in store._read()["records"]] == ["pm_trace_ok"]
    other = st.untrusted_store_for(store)
    assert bad["trust"] == "untrusted" and bad["untrusted_reason"] == "source_type:web"
    assert [r["process_memory_id"] for r in other._read()["records"]] == ["pm_trace_web"]
    assert store.search_page("网页 修复", include_unverified=True)["total_count"] == 0
    assert other.search_page("网页 修复", include_unverified=True)["total_count"] == 1
    assert ok["process_memory_id"] == "pm_trace_ok"
    assert st.classify_trust({"text": "x"}) == ("trusted", None)
