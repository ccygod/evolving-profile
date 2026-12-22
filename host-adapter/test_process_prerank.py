"""重排：同档位内按稀有词命中排序；档位与案例优先不变；不增删行；开关关闭时顺序不变。"""
from lib import process_prerank as pr
from lib.process_memory import ProcessMemoryStore

TS = "2026-01-01T00:00:00+00:00"


def _row(i, text, level="weak", score=0.4, role="source_claim"):
    return {"process_memory_id": f"r{i}", "text": text, "relevance_level": level, "relevance_score": score, "candidate_role": role}


def test_rerank_prefers_rare_terms_within_level():
    rows = [_row(1, "一般的分页说明"), _row(2, "链路图节点错位的根因是布局而不是箭头", score=0.36), _row(3, "另一段通用说明")]
    out = pr.rerank("链路图节点错位的根因", None, rows)
    assert out[0]["process_memory_id"] == "r2"
    assert sorted(r["process_memory_id"] for r in out) == ["r1", "r2", "r3"]


def test_rerank_never_crosses_levels_and_keeps_case_priority():
    rows = [_row(1, "无关", level="weak"), _row(2, "无关内容", level="strong", score=0.95),
            _row(3, "链路图节点错位", level="medium", score=0.7)]
    assert [r["process_memory_id"] for r in pr.rerank("链路图节点错位", None, rows)] == ["r2", "r3", "r1"]
    cases = [_row(1, "链路图节点错位 讨论", role="mechanism_discussion"), _row(2, "别的", role="execution_case")]
    assert pr.rerank("链路图节点错位怎么修复", None, cases)[0]["process_memory_id"] == "r2"


def test_rerank_keeps_original_order_without_terms_or_ties():
    rows = [_row(1, "a"), _row(2, "b")]
    assert pr.rerank("", None, rows) == rows
    assert [r["process_memory_id"] for r in pr.rerank("zzzz", None, rows)] == ["r1", "r2"]


def test_switch_gates_store_ordering(tmp_path, monkeypatch):
    store = ProcessMemoryStore(tmp_path / "r.json")
    for i, text in enumerate(["检索 说明 通用 条目一", "检索 说明 通用 条目二", "检索失败的根因是索引没有刷新，刷新后恢复"]):
        store._append({"process_memory_id": f"pm_trace_{i}", "kind": "trace", "maturity": "observed", "text": text, "failure_signature": ["x"],
                       "source_trace_ids": [f"pm_trace_{i}"], "created_at": TS, "updated_at": TS})
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_PRERANK", "0")
    base = [r["process_memory_id"] for r in store.search_page("检索失败的根因 索引没有刷新", include_unverified=True)["records"]]
    # On without any variable: hosts that start the adapter directly (Codex) set none.
    monkeypatch.delenv("EVOLVING_PROFILE_PROCESS_PRERANK")
    new = [r["process_memory_id"] for r in store.search_page("检索失败的根因 索引没有刷新", include_unverified=True)["records"]]
    assert sorted(base) == sorted(new) and new[0] == "pm_trace_2"
