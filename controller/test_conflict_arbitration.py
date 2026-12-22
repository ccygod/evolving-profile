import sys
from pathlib import Path

CONTROLLER_DIR = Path(__file__).resolve().parent
API_ROOT = Path(__file__).resolve().parent.parent / "api"
for p in (CONTROLLER_DIR, API_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from controller import arbitrate_conflicting_candidates
from evolving_profile_api.engine.memories.supersession import (
    filter_extracted_against_tombstones,
    matches_superseded_tombstone,
)


def test_same_scope_superseded_by_suppresses_old_and_annotates_winner():
    candidates = [
        {"id": "old-1", "text": "预算为 500 万", "supersession_scope": "proj:tjufe", "superseded_by_id": "new-1"},
        {"id": "new-1", "text": "预算调整为 320 万", "supersession_scope": "proj:tjufe"},
    ]
    kept, meta = arbitrate_conflicting_candidates(candidates)
    assert [c["id"] for c in kept] == ["new-1"]
    assert kept[0]["supersedes"] == ["old-1"]
    assert meta["suppressed_ids"] == ["old-1"]


def test_different_scope_parallel_facts_are_not_falsely_superseded():
    candidates = [
        {"id": "a", "text": "商学院项目预算 500 万", "supersession_scope": "proj:business", "superseded_by_id": "b"},
        {"id": "b", "text": "管科项目预算 320 万", "supersession_scope": "proj:mgmt"},
    ]
    kept, meta = arbitrate_conflicting_candidates(candidates)
    assert {c["id"] for c in kept} == {"a", "b"}
    assert meta["suppressed_ids"] == []


def test_reingested_overturned_claim_with_more_specific_wording_is_blocked_by_tombstone():
    tombstones = [
        {
            "old_memory_id": "old-1",
            "superseded_by_id": "new-1",
            "scope_key": "proj:tjufe",
            "old_claim_text": "使用 qwen3.7-flash 作为主力提取模型",
            "effective_from": "2026-12-01T07:00:00+00:00",
        }
    ]
    # Re-ingested with more specific wording and older/no occurred_start -> blocked
    hit = matches_superseded_tombstone(
        "根据早先配置记录，EP 系统继续使用 qwen3.7-flash 作为主力提取模型来提取事实",
        "proj:tjufe",
        None,
        tombstones,
    )
    assert hit is not None
    assert hit["superseded_by_id"] == "new-1"

    # Different scope must NOT be blocked
    miss_scope = matches_superseded_tombstone(
        "使用 qwen3.7-flash 作为主力提取模型",
        "proj:other",
        None,
        tombstones,
    )
    assert miss_scope is None

    # Strictly newer valid event must NOT be blocked
    miss_newer = matches_superseded_tombstone(
        "使用 qwen3.7-flash 作为主力提取模型",
        "proj:tjufe",
        "2026-12-02T00:00:00+00:00",
        tombstones,
    )
    assert miss_newer is None


def test_tied_live_facts_surface_as_unresolved_conflict():
    candidates = [
        {"id": "c1", "text": "方案 A 报价 120 万", "fact_type": "world", "scope_key": "proj:x", "slot_key": "budget", "occurred_start": "2026-11-20T00:00:00Z"},
        {"id": "c2", "text": "方案 A 报价 135 万", "fact_type": "world", "scope_key": "proj:x", "slot_key": "budget", "occurred_start": "2026-11-20T00:00:00Z"},
    ]
    kept, meta = arbitrate_conflicting_candidates(candidates)
    assert {c["id"] for c in kept} == {"c1", "c2"}
    assert all(c["conflict_status"] == "unresolved_conflict" for c in kept)
    assert meta["unresolved_conflict_groups"] == ["proj:x::budget"]


def test_filter_extracted_against_tombstones_keeps_aligned_survivors():
    from types import SimpleNamespace

    tombstones = [
        {
            "old_memory_id": "old-1",
            "superseded_by_id": "new-1",
            "scope_key": "proj:tjufe",
            "old_claim_text": "使用 qwen3.7-flash 作为主力提取模型",
            "effective_from": "2026-12-01T07:00:00+00:00",
        }
    ]
    ef1 = SimpleNamespace(what="refluxed")
    pf1 = SimpleNamespace(
        fact_text="早先文档提到继续使用 qwen3.7-flash 作为主力提取模型",
        tags=["proj:tjufe"],
        occurred_start=None,
    )
    ef2 = SimpleNamespace(what="fresh")
    pf2 = SimpleNamespace(
        fact_text="现在已经切换到 claude-haiku-5-5 作为主力模型",
        tags=["proj:tjufe"],
        occurred_start="2026-12-01T10:00:00+00:00",
    )
    kept_ex, kept_pr, suppressed = filter_extracted_against_tombstones([ef1, ef2], [pf1, pf2], tombstones)
    assert len(suppressed) == 1
    assert kept_ex == [ef2]
    assert kept_pr == [pf2]


def test_rewritten_observation_is_as_new_as_its_last_source():
    rows = [
        {"id": "rewritten", "type": "observation", "slot_key": "s", "scope": "x", "occurred_start": "2026-09-20T00:00:00Z",
         "mentioned_at": "2026-12-22T00:00:00Z", "text": "5609"},
        {"id": "older", "type": "observation", "slot_key": "s", "scope": "x", "occurred_start": "2026-12-11T00:00:00Z",
         "mentioned_at": "2026-12-11T00:00:00Z", "text": "2189"},
    ]
    kept, _ = arbitrate_conflicting_candidates(rows)
    assert [c["id"] for c in kept] == ["rewritten"]
