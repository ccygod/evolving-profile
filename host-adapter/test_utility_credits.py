"""K4 五档信用、K6 降级建议、读路径标注（标注不过滤）、批次撤回。"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import utility_config as C  # noqa: E402
from lib import utility_credits as U  # noqa: E402

CFG = C.load_config()


def task(tid, host="claude-code"):
    return {"task_id": tid, "check_id": "c-" + tid, "host": host, "model": "m", "kind": "dialog", "stratum": "control",
            "memories": [{"id": "x"}]}


def add(store, mid, delta, tid, *, family="claude", basis="judge", stable=True, scope="drop", batch="b1"):
    return store.record_event(task=task(tid), memory_id=mid, family=family, delta=delta, basis=basis, stable=stable,
                              scope=scope, root_cause=None, gate_note="", batch_id=batch)


def test_tier_mapping():
    assert U.tier_for(1, "deterministic", True) == 2 and U.tier_for(1, "deterministic", False) == 1
    assert U.tier_for(-1, "judge", True) == -2 and U.tier_for(-1, "judge", False) == -1
    assert U.tier_for(0, "judge", True) == 0
    assert U.tier_for(1, "passive", True) == 1


def test_events_idempotent_and_batch_revoke(tmp_path):
    s = U.CreditStore(tmp_path / "c.sqlite")
    assert add(s, "m1", -1, "t1") is True
    assert add(s, "m1", -1, "t1") is False  # 同一事件不重复入账
    add(s, "m1", 1, "t2", batch="b2")
    assert len(s.events("m1")) == 2
    assert s.revoke_batch("b1") == 1
    assert [e["task_id"] for e in s.events("m1")] == ["t2"]  # 撤回只是标记，原行仍在
    assert s.conn.execute("SELECT COUNT(*) FROM memory_events").fetchone()[0] == 2


def test_summary_labels_and_insufficient_flag(tmp_path):
    s = U.CreditStore(tmp_path / "c.sqlite")
    add(s, "m1", -1, "t1")
    add(s, "m1", -1, "t2")
    sm = U.credit_summary(s, "m1", CFG)
    assert sm["all"]["label"] == U.INSUFFICIENT and sm["all"]["n"] == 2  # 不足 3 次不下结论
    add(s, "m1", -1, "t3")
    sm = U.credit_summary(s, "m1", CFG)
    assert sm["all"]["label"] == "strong_harmful" and sm["all"]["harmful_ci"][0] > 0.3
    for i in range(3):
        add(s, "m2", 1, f"u{i}", stable=False)
    assert U.credit_summary(s, "m2", CFG)["all"]["label"] == "helpful"
    for i, d in enumerate([1, -1, 0, 0]):
        add(s, "m3", d, f"v{i}", stable=False)
    assert U.credit_summary(s, "m3", CFG)["all"]["label"] == "neutral"


def test_split_by_host_family(tmp_path):
    s = U.CreditStore(tmp_path / "c.sqlite")
    for i in range(3):
        add(s, "m1", -1, f"a{i}", family="claude")
        add(s, "m1", 1, f"b{i}", family="codex")
    sm = U.credit_summary(s, "m1", CFG)
    assert sm["by_family"]["claude"]["label"] in ("strong_harmful", "harmful")
    assert sm["by_family"]["codex"]["label"] in ("strong_helpful", "helpful")
    assert sm["all"]["n"] == 6


def test_demotion_list_needs_enough_samples_and_separated_intervals(tmp_path):
    s = U.CreditStore(tmp_path / "c.sqlite")
    for i in range(3):
        add(s, "few", -1, f"f{i}")
    for i in range(6):
        add(s, "bad", -1, f"b{i}", stable=True)
    add(s, "mixed", 1, "x0")
    for i in range(5):
        add(s, "mixed", -1, f"x{i + 1}", stable=False)
    cands = U.demotion_candidates(s, CFG)
    ids = [c["memory_id"] for c in cands]
    assert "bad" in ids and "few" not in ids
    assert cands[0]["action"] == "suggest_cold_archive" and "有害" in cands[0]["one_line"]
    assert CFG["demotion"]["apply_enabled"] is False


def test_fallback_only_when_primary_confidence_very_low():
    assert U.should_fallback(0.05, CFG) and U.should_fallback(None, CFG) and not U.should_fallback(0.6, CFG)
    off = C.load_config(overrides={"demotion": {"fallback_enabled": False}})
    assert not U.should_fallback(0.0, off)
    got = U.pick_fallback([{"id": str(i), "score": i / 10} for i in range(6)], CFG)
    assert len(got) == CFG["demotion"]["fallback_limit"] and all(g["demoted_fallback"] for g in got) and got[0]["id"] == "5"


def test_lookup_annotates_but_never_filters_or_reorders(tmp_path):
    s = U.CreditStore(tmp_path / "c.sqlite")
    for i in range(3):
        add(s, "bad", -1, f"b{i}")
    s.conn.close()
    look = U.UtilityLookup(tmp_path / "c.sqlite", CFG)
    cands = [{"id": "ok", "score": 1}, {"id": "bad", "score": 0.5}, {"id": "none", "score": 0.1}]
    before = [c["id"] for c in cands]
    out = look.annotate(cands, "claude")
    assert [c["id"] for c in out] == before and len(out) == 3
    assert "utility_hint" not in out[0] and out[1]["utility_hint"]["label"] == "strong_harmful"
    assert look.annotation("bad", "codex") is None  # 别的宿主家族没数据
    missing = U.UtilityLookup(tmp_path / "nope.sqlite", CFG)
    assert missing.annotation("bad") is None and missing.annotate([{"id": "a"}]) == [{"id": "a"}]


def test_lookup_is_read_only(tmp_path):
    import sqlite3

    import pytest
    U.CreditStore(tmp_path / "c.sqlite").conn.close()
    look = U.UtilityLookup(tmp_path / "c.sqlite", CFG)
    with pytest.raises(sqlite3.OperationalError):
        look.conn.execute("DELETE FROM memory_events")
