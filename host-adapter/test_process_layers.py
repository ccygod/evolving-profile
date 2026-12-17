import pytest

from lib import process_layers as L
from lib.process_memory import ProcessMemoryStore

TS = "2026-01-01T00:00:00+00:00"


def mk(id, kind, **kw):
    return {"process_memory_id": id, "kind": kind, "text": id, "created_at": TS, "updated_at": TS, "source_trace_ids": kw.pop("source_trace_ids", ["pm_t1"]), **kw}


def test_layer_of():
    assert [L.layer_of(k) for k in ("trace", "process_observation", "episode", "pattern", "skill")] == ["raw", "raw", "curated", "curated", "skill"]


def test_provenance_reaches_raw_through_layers_and_flags_missing():
    recs = {r["process_memory_id"]: r for r in [
        mk("pm_t1", "trace"), mk("pm_t2", "trace"),
        mk("pm_e1", "episode", source_trace_ids=["pm_t1"]), mk("pm_e2", "episode", source_trace_ids=["pm_t2"]),
        mk("pm_p", "pattern", derived_from=["pm_e1", "pm_e2"], source_trace_ids=["pm_t1", "pm_t2"]),
        mk("pm_s", "skill", derived_from=["pm_p"], source_trace_ids=["pm_t1", "pm_gone"])]}
    chain = L.provenance_chain(recs, "pm_s")
    assert chain["traceable"] and set(chain["raw_ids"]) == {"pm_t1", "pm_t2"} and chain["missing"] == ["pm_gone"]
    assert chain["layers"][0] == "skill" and "raw" in chain["layers"]


def test_external_locator_counts_as_traceable_and_orphan_is_not():
    recs = {"pm_o": mk("pm_o", "process_observation", source_trace_ids=["codex_thread_history:019f2530"]),
            "pm_e": mk("pm_e", "episode", source_trace_ids=["pm_nowhere"])}
    assert L.provenance_chain(recs, "pm_o")["external_locators"] == ["codex_thread_history:019f2530"]
    assert L.provenance_chain(recs, "pm_e")["traceable"] is False
    assert L.provenance_chain(recs, "pm_unknown")["traceable"] is False


def test_cycle_does_not_hang():
    recs = {"a": mk("a", "pattern", derived_from=["b"]), "b": mk("b", "pattern", derived_from=["a"])}
    assert L.provenance_chain(recs, "a")["traceable"] is False


def test_raw_immutability_detection():
    a = [mk("r1", "trace"), mk("r2", "trace"), mk("e1", "episode")]
    b = [mk("r1", "trace", updated_at="later", selection_exposure={"shown": 3}), mk("e1", "episode", text="changed"), mk("r3", "trace")]
    assert L.raw_immutability_violations(a, b) == [{"id": "r2", "problem": "removed"}]
    c = [{**a[0], "text": "tampered"}, *a[1:]]
    assert L.raw_immutability_violations(a, c) == [{"id": "r1", "problem": "content_changed"}]
    assert L.raw_immutability_violations(a, a + [mk("r9", "trace")]) == []


def test_new_skill_fields_off_by_default_and_versioning_chain():
    skill = mk("pm_s1", "skill", task_archetype=["x"], derived_from=["pm_p"])
    assert L.layer_fields_for_new_skill([], skill, enabled=False) == {}
    first = L.layer_fields_for_new_skill([], skill, enabled=True)
    assert first["skill_version"] == 1 and "supersedes" not in first
    v1 = {**skill, **first}
    second = L.layer_fields_for_new_skill([v1], {**skill, "process_memory_id": "pm_s2"}, enabled=True)
    assert second["skill_version"] == 2 and second["supersedes"] == ["pm_s1"] and second["skill_lineage"] == first["skill_lineage"]


@pytest.fixture
def store(tmp_path):
    store = ProcessMemoryStore(tmp_path / "s.json")
    lineage = "lineage:demo"
    for version in (1, 2, 3):
        store._append(mk(f"pm_v{version}", "skill", skill_lineage=lineage, skill_version=version, rollout_state="active"))
    return store, lineage


def test_rollback_marks_higher_versions_and_deletes_nothing(store):
    s, lineage = store
    before = len(s._read()["records"])
    result = L.rollback_skill_lineage(s, lineage, 1, reason="newer regressed")
    assert result["rolled_back"] == ["pm_v2", "pm_v3"] and result["deleted"] == []
    rows = {r["process_memory_id"]: r for r in s._read()["records"]}
    assert len(rows) == before and rows["pm_v1"]["rollout_state"] == "active"
    assert rows["pm_v3"]["rollout_state"] == "rolled_back" and rows["pm_v3"]["rollout_history"][-1]["reason"] == "newer regressed"
    again = L.rollback_skill_lineage(s, lineage, 1)
    assert again["rolled_back"] == [] and again["restored"] == []     # 幂等


def test_rollback_forward_restores_and_validates(store):
    s, lineage = store
    L.rollback_skill_lineage(s, lineage, 1)
    result = L.rollback_skill_lineage(s, lineage, 3)
    assert result["restored"] == ["pm_v3"]
    assert {r["process_memory_id"]: r["rollout_state"] for r in s._read()["records"]}["pm_v3"] == "active"
    with pytest.raises(ValueError):
        L.rollback_skill_lineage(s, lineage, 9)
    with pytest.raises(ValueError):
        L.rollback_skill_lineage(s, "lineage:none", 1)
