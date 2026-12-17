"""模板化 pattern 去重：只算不同会话的真实复现、被合并者带取代标记、可按批回退、检索闸门排除。"""
from lib import process_dedupe as dd
from lib.process_memory import ProcessMemoryStore

TS = "2026-01-01T00:00:%02d+00:00"


def _seed(tmp_path):
    store = ProcessMemoryStore(tmp_path / "r.json")
    rows = [{"process_memory_id": f"pm_pattern_{i}", "kind": "pattern", "maturity": "diagnosed", "status": "candidate", "text": "模板文字  A\n同一段",
             "source_trace_ids": [f"historical:codex_thread_history:s{i % 3}:x"], "primary_context": {"session_id": f"s{i % 3}"} if i < 5 else {"session_id": "isolated"},
             "created_at": TS % i, "updated_at": TS % i} for i in range(6)]
    rows.append({"process_memory_id": "pm_pattern_solo", "kind": "pattern", "maturity": "diagnosed", "text": "独一份", "source_trace_ids": ["t"], "created_at": TS % 9, "updated_at": TS % 9})
    for r in rows:
        store._append(r)
    return store


def test_plan_counts_real_sessions_not_copies(tmp_path):
    store = _seed(tmp_path)
    p = dd.plan(store._read()["records"])
    assert p["groups"] == 1 and p["merged_total"] == 5
    e = p["entries"][0]
    assert e["representative"] == "pm_pattern_0" and e["member_count"] == 6
    assert e["real_session_count"] == 3 and e["synthetic_sessions"] == ["isolated"]


def test_apply_marks_merged_and_revert_restores(tmp_path):
    store = _seed(tmp_path)
    before = {r["process_memory_id"]: dict(r) for r in store._read()["records"]}
    res = dd.apply_plan(store, dd.plan(store._read()["records"]), batch_id="b1")
    assert res["merged"] == 5
    rows = {r["process_memory_id"]: r for r in store._read()["records"]}
    assert rows["pm_pattern_3"]["superseded_by"] == "pm_pattern_0" and rows["pm_pattern_3"]["status"] == "deprecated"
    assert rows["pm_pattern_0"]["instance_count"] == 3 and rows["pm_pattern_0"]["represents_count"] == 6
    assert len(rows) == len(before)  # 不删除
    # 重复执行不重复合并
    assert dd.apply_plan(store, dd.plan(store._read()["records"]), batch_id="b2")["merged"] == 0
    assert dd.revert_batch(store, "b1")["restored"] == 5
    after = {r["process_memory_id"]: r for r in store._read()["records"]}
    for pid, old in before.items():
        for key in ("status", "text"):
            assert after[pid].get(key) == old.get(key)
        assert "superseded_by" not in after[pid] and "instance_count" not in after[pid]


def test_deprecated_members_leave_search(tmp_path):
    store = _seed(tmp_path)
    assert store.search_page("模板文字", include_unverified=True, limit=50)["total_count"] == 6
    dd.apply_plan(store, dd.plan(store._read()["records"]), batch_id="b1")
    page = store.search_page("模板文字", include_unverified=True, limit=50)
    assert [r["process_memory_id"] for r in page["records"]] == ["pm_pattern_0"]
