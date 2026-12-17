"""F2 结果信号按修复成本定权并合入偏好证据：映射与权重、沉默接受、对不上/无表时行为不变、不改判定。虚构数据。"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import preference_governance as g  # noqa: E402
import preference_signals as s  # noqa: E402


def make_db(path, rows, sources=()):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE signals (id TEXT PRIMARY KEY, type TEXT NOT NULL, category TEXT NOT NULL, host TEXT, session_id TEXT,"
               " turn_index INTEGER, turn_key TEXT, prompt_fingerprint TEXT, check_id TEXT, at TEXT, source_path TEXT, locator TEXT,"
               " confidence REAL, rule TEXT, evidence TEXT)")
    db.execute("CREATE TABLE sources (path TEXT PRIMARY KEY, adapter TEXT, host TEXT, size INTEGER, mtime_ns INTEGER, session_id TEXT,"
               " turns INTEGER, skip TEXT, signals INTEGER, processed_at TEXT, extractor_version TEXT)")
    for i, (kind, host, session, day) in enumerate(rows):
        db.execute("INSERT INTO signals(id,type,category,host,session_id,at,confidence) VALUES(?,?,?,?,?,?,?)",
                   (f"s{i}", kind, "coding", host, session, day + "T10:00:00+00:00", 0.6))
    for i, (session, n) in enumerate(sources):
        db.execute("INSERT INTO sources(path,session_id,signals) VALUES(?,?,?)", (f"p{i}", session, n))
    db.commit(); db.close()
    return path


def test_weights_follow_the_prd_repair_cost_chain():
    w = g.load_config()["signal_weights"]
    chain = [w[k]["weight"] for k in ("user_edit", "explicit_correction", "rework", "reask", "silent_acceptance")]
    assert chain == sorted(chain, reverse=True) and len(set(chain)) == 5     # 改稿 > 纠正 > 返工 > 重问 > 沉默接受
    weights = [r["weight"] for r in w.values() if isinstance(r, dict) and "weight" in r]
    assert w["user_edit"]["weight"] == max(weights) and w["silent_acceptance"]["weight"] == min(weights)


def test_block_maps_types_counts_and_picks_the_strongest(tmp_path):
    db = make_db(tmp_path / "s.sqlite", [("correction", "codex", "S1", "2026-12-01"), ("correction", "codex", "S1", "2026-12-01"),
                                         ("reask", "codex", "S1", "2026-12-02"), ("test_failed", "codex", "S1", "2026-12-02"),
                                         ("commit_reverted", "claude-code", "S2", "2026-12-03")])
    block = s.evidence_block(s.read_signals(["S1", "S2", "NOPE"], db))
    assert block["strongest"] == "correction" and block["by_type"]["correction"]["count"] == 2
    assert block["by_type"]["rework"]["weight"] == 0.4 and "reask" in block["by_type"]
    assert block["ignored_types"] == {"test_failed": 1}                        # 工程状态不计权重
    assert block["groups"] == 3 and block["effect_on_verdict"] == "none"       # 同宿主同日只算一组


def test_silent_acceptance_is_a_session_processed_with_no_signals(tmp_path):
    db = make_db(tmp_path / "s.sqlite", [("correction", "codex", "S1", "2026-12-01")], sources=[("S1", 1), ("S3", 0)])
    only_silent = s.evidence_block(s.read_signals(["S3"], db))
    assert only_silent["strongest"] == "silent_acceptance" and only_silent["strongest_weight"] == 0.1
    assert s.evidence_block(s.read_signals(["S9"], db)) is None                  # 没被抽取过：什么都不能说


def test_missing_table_or_no_match_leaves_the_proposal_untouched(tmp_path):
    proposal = {"target_id": "x", "confidence_inputs": {"k": 1}}
    assert s.attach_to_proposal(proposal, ["S1"], db_path=tmp_path / "missing.sqlite") == (proposal, None)
    db = make_db(tmp_path / "s.sqlite", [("correction", "codex", "S1", "2026-12-01")])
    assert s.attach_to_proposal(proposal, ["other"], db_path=db) == (proposal, None)
    assert s.attach_to_proposal(proposal, [], db_path=db) == (proposal, None)
    merged, block = s.attach_to_proposal(proposal, ["S1"], db_path=db)
    assert merged["confidence_inputs"]["k"] == 1 and merged["confidence_inputs"]["outcome_signals"] == block
    assert "outcome_signals" not in proposal["confidence_inputs"]                # 不改入参


def test_session_ids_from_metadata_and_refs():
    assert s.session_ids_from_metadata({"session_ids": "a, b,None", "session_id": "c"}) == ["a", "b", "c"]
    assert s.session_ids_from_metadata(None) == []
    assert s.session_ids_from_refs([{"source_record": {"session_id": "z"}}, {"memory_id": "m"}]) == ["z"]


def test_link_units_counts_units_and_types(tmp_path):
    db = make_db(tmp_path / "s.sqlite", [("correction", "codex", "S1", "2026-12-01"), ("reask", "codex", "S2", "2026-12-01")])
    units = [{"id": "u1", "evidence_refs": [{"memory_id": "m1"}]}, {"id": "u2", "evidence_refs": [{"memory_id": "m2"}]},
             {"id": "u3", "evidence_refs": [{"memory_id": "m3"}]}]
    out = s.link_units(units, {"m1": ["S1"], "m2": ["S2"], "m3": ["S9"]}, db_path=db)
    assert out["linked"] == 2 and out["units_by_type"] == {"correction": 1, "reask": 1} and out["with_sessions"] == 3


def test_switch_defaults(monkeypatch):
    monkeypatch.delenv("EP_PREF_SIGNAL_EVIDENCE_MERGE", raising=False)
    monkeypatch.delenv("EP_PREF_SIGNAL_AFFECTS_PROMOTION", raising=False)
    assert g.switch("signal_evidence_merge") is True and g.switch("signal_affects_promotion") is False


def test_guard_signals_only_carry_mapped_types(tmp_path):
    db = make_db(tmp_path / "s.sqlite", [("correction", "codex", "S1", "2026-12-01"), ("build_failed", "codex", "S1", "2026-12-01")])
    out = s.signals_for_guard(s.read_signals(["S1"], db))
    assert [x["type"] for x in out] == ["correction"]
