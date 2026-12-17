import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("process_memory_audit", Path(__file__).with_name("process-memory-audit.py"))
audit_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit_module)

TS = "2026-01-01T00:00:00+00:00"


def mk(id, kind, **kw):
    return {"process_memory_id": id, "kind": kind, "text": kw.pop("text", id), "created_at": TS, "updated_at": TS,
            "source_trace_ids": kw.pop("source_trace_ids", ["pm_t1"]), "outcome": "ambiguous", **kw}


def test_audit_counts_instances_contrast_and_classes():
    recs = [mk("pm_t1", "trace", primary_context={"session_id": "s1"}), mk("pm_t2", "trace", primary_context={"session_id": "s2"}),
            mk("pm_e1", "episode", source_trace_ids=["pm_t1"], primary_context={"session_id": "s1"}),
            mk("pm_e2", "episode", source_trace_ids=["pm_t2"], primary_context={"session_id": "s2"}),
            mk("pm_p", "pattern", derived_from=["pm_e1", "pm_e2"], source_trace_ids=["pm_t1", "pm_t2"], maturity="replicated"),
            mk("pm_orphan", "process_draft", source_trace_ids=["pm_gone"])]
    signals = [{"session_id": "s1", "type": "test_failed", "at": "1"}, {"session_id": "s1", "type": "test_recovered", "at": "2"},
               {"session_id": "s2", "type": "test_failed", "at": "1"}, {"session_id": "s2", "type": "test_recovered", "at": "2"}]
    report = audit_module.audit(recs, signals)
    assert report["by_layer"] == {"raw": 2, "curated": 4}
    assert report["h1_traceability"]["pattern"] == {"traceable_internal_raw": 1}
    assert report["h1_traceability"]["process_draft"] == {"untraceable": 1}
    assert report["h2_decisions"]["hold_for_surprise"] == 1      # 模式：两个现场都有失败到成功信号
    assert report["h2_decisions"]["not_independent"] == 3        # 两个单现场 episode + 孤立草稿
