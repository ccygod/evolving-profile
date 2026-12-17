"""过程记忆可检索视图：噪声规则、与原始层的等价性、增量维护、外部写入自愈、失败回退、开关关闭不变。"""
import json
import sqlite3

import pytest

from lib import process_search_view as psv
from lib.process_memory import ProcessMemoryStore

TS = "2026-01-01T00:00:00+00:00"


def _trace(i, text, **extra):
    return {"process_memory_id": f"pm_trace_{i}", "kind": "trace", "maturity": "observed", "text": text, "source_trace_ids": [f"pm_trace_{i}"],
            "created_at": TS, "updated_at": TS, **extra}


@pytest.mark.parametrize("record,expected", [
    (_trace(1, "tool=user_recall; outcome=ambiguous"), ("noise", "R1_tool_receipt")),
    (_trace(2, "tool=read_source; outcome=ambiguous; task_verification=not_measured"), ("noise", "R1_tool_receipt")),
    (_trace(3, "Native tool invocation: exec_command"), ("noise", "R2_native_invocation")),
    (_trace(4, "Native tool invocation: exec_command", preconditions=["check_id"]), ("noise", "R2_native_invocation")),
    # 带错误文字、失败签名、修复动作、验证证据、自然语言前提，都不是噪声
    (_trace(5, "tool=get_preference; outcome=blocked; error=requires check_id", failure_signature=["requires check_id"]), ("retain", "has_failure_repair_or_verification")),
    (_trace(6, "tool=x; outcome=ok", repair_actions=["重启"]), ("retain", "has_failure_repair_or_verification")),
    (_trace(7, "tool=x; outcome=ok", verification_evidence=[{"verifier_kind": "test"}]), ("retain", "has_failure_repair_or_verification")),
    (_trace(8, "tool=x; outcome=ok", preconditions=["已安装 controller 并运行"]), ("retain", "has_failure_repair_or_verification")),
    # 正文多了任何字（哪怕只多一句）也保留
    (_trace(9, "tool=x; outcome=ok 之前这里卡住过"), ("retain", "has_natural_language_or_other_shape")),
    (_trace(10, "自动捕获失败-修复过程：路径写错后改正"), ("retain", "has_natural_language_or_other_shape")),
    # 非 trace 一律保留（哪怕正文像回执）
    ({**_trace(11, "tool=user_recall; outcome=ambiguous"), "kind": "pattern"}, ("retain", "kind_not_trace")),
    ("not a dict", ("retain", "not_a_dict")),
    ({"kind": "trace", "text": None}, ("retain", "no_text")),
])
def test_classify_record(record, expected):
    assert psv.classify_record(record) == expected


def _store(tmp_path, noise=40):
    store = ProcessMemoryStore(tmp_path / "records.json")
    for i in range(noise):
        store.record_trajectory({"process_memory_id": f"pm_trace_n{i}", "text": "tool=user_recall; outcome=ambiguous" if i % 2 else "Native tool invocation: exec_command",
                                 "created_at": TS, "updated_at": TS})
    store.record_trajectory({"process_memory_id": "pm_trace_real", "text": "自动捕获失败-修复过程：分页过滤要在偏移之前做，否则会漏记录",
                             "failure_signature": ["分页漏记录"], "repair_actions": ["先过滤再偏移"], "created_at": TS, "updated_at": TS})
    store.record_trajectory({"process_memory_id": "pm_trace_real2", "text": "重试失败的部署脚本之前先修好路径", "created_at": TS, "updated_at": TS})
    return store


def _dump(store, query, **kw):
    return store.search_page(query, include_unverified=True, limit=50, **kw)


def test_view_returns_same_content_records_and_drops_noise(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.delenv("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", raising=False)
    plain = _dump(store, "分页 过滤 偏移")
    plain_noise = _dump(store, "exec_command")
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", "1")
    fast = _dump(store, "分页 过滤 偏移")
    assert [r["process_memory_id"] for r in fast["records"]] == [r["process_memory_id"] for r in plain["records"]]
    assert json.dumps(fast["records"], sort_keys=True) == json.dumps(plain["records"], sort_keys=True)
    # 噪声：关视图时字面查询会命中回执，开视图后不再
    assert plain_noise["total_count"] > 0
    assert _dump(store, "exec_command")["total_count"] == 0
    audit = fast["relevance_audit"]["eligibility_audit"]
    assert audit["total_record_count"] == 42 and audit["excluded_by_gate"]["search_view_noise"] == 40


def test_switch_off_creates_no_view_and_no_new_audit_key(tmp_path, monkeypatch):
    monkeypatch.delenv("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", raising=False)
    store = _store(tmp_path, 4)
    page = _dump(store, "分页")
    assert not psv.view_path_for(store.path).exists()
    assert "search_view_noise" not in page["relevance_audit"]["eligibility_audit"]["excluded_by_gate"]


def test_known_ids_still_include_excluded_noise(tmp_path, monkeypatch):
    """被排除的噪声只是不进候选；指向它的来源链接仍按原始层判定为已解析。"""
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", "1")
    store = _store(tmp_path, 4)
    store._append({"process_memory_id": "pm_trace_ptr", "kind": "trace", "maturity": "observed", "text": "分页过滤修复经验：先过滤再偏移", "source_trace_ids": ["pm_trace_n1"],
                   "created_at": TS, "updated_at": TS})
    row = next(r for r in _dump(store, "分页 过滤 偏移")["records"] if r["process_memory_id"] == "pm_trace_ptr")
    assert row["source_integrity"]["status"] == "resolved"


def test_incremental_append_does_not_rebuild(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", "1")
    store = _store(tmp_path, 4)
    _dump(store, "分页")  # 首次使用时生成
    view = psv.SearchView(psv.view_path_for(store.path), store.path)
    assert view.is_current()

    def boom(*a, **k):
        raise AssertionError("全量重建不该被触发")
    monkeypatch.setattr(psv.SearchView, "rebuild", boom)
    store.record_trajectory({"process_memory_id": "pm_trace_new", "text": "新的分页偏移修复记录：先过滤再偏移", "created_at": TS, "updated_at": TS})
    store.record_trajectory({"process_memory_id": "pm_trace_new_noise", "text": "tool=find_sources; outcome=ambiguous", "created_at": TS, "updated_at": TS})
    assert view.is_current()
    ids = [r["process_memory_id"] for r in _dump(store, "分页 偏移 过滤")["records"]]
    assert "pm_trace_new" in ids and "pm_trace_new_noise" not in ids


def test_foreign_write_is_detected_and_view_rebuilt(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", "1")
    store = _store(tmp_path, 4)
    _dump(store, "分页")
    data = json.loads(store.path.read_text(encoding="utf-8"))
    data["records"].append({**_trace("foreign", "外部进程写入的分页过滤偏移经验"), "process_memory_id": "pm_trace_foreign"})
    store.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    assert not psv.SearchView(psv.view_path_for(store.path), store.path).is_current()
    assert "pm_trace_foreign" in [r["process_memory_id"] for r in _dump(store, "分页 过滤 偏移")["records"]]


def test_broken_view_falls_back_to_raw_layer(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", "1")
    store = _store(tmp_path, 4)
    _dump(store, "分页")
    psv.view_path_for(store.path).write_bytes(b"this is not a sqlite file")
    page = _dump(store, "分页 过滤 偏移")
    assert page["total_count"] >= 1  # 退回原始层，照常可检索


def test_capability_profile_served_from_view(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", "1")
    store = _store(tmp_path, 2)
    store.record_capability_observation({"model_family": "fam", "task_archetype": "other", "phase": "observe", "outcome": "success",
                                         "verifier_kind": "automated_test", "status": "passed"})
    _dump(store, "分页")
    monkeypatch.setattr(ProcessMemoryStore, "_read", lambda self: (_ for _ in ()).throw(AssertionError("不该读原始大文件")))
    assert store.capability_profile("fam", "other", "observe")["sample_count"] == 1


def test_view_never_modifies_raw_layer(tmp_path, monkeypatch):
    store = _store(tmp_path, 10)
    before = store.path.read_bytes()
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", "1")
    _dump(store, "分页")
    assert store.path.read_bytes() == before


def test_dry_run_report_counts_and_sample(tmp_path):
    store = _store(tmp_path, 10)
    data = json.loads(store.path.read_text(encoding="utf-8"))
    report = psv.dry_run_report(data["records"], sample=5)
    assert report["excluded"] == 10 and report["retained"] == 2 and len(report["sample"]) == 5
    assert report["by_rule"] == {"R1_tool_receipt": 5, "R2_native_invocation": 5}
