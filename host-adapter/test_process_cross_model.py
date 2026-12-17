from lib import process_cross_model as cm


def _r(host, fam, outcome, action, i=0):
    return {"kind": "episode", "task_archetype": ["debugging"], "process_dimensions": ["recovery"], "failure_signature": ["timeout"],
            "repair_actions": [action], "outcome": outcome, "environment_fingerprint": {"host_id": host}, "model_profile": {"family": fam},
            "primary_context": {"session_id": f"{host}{i}"}}


def test_table_groups_by_fingerprint_and_flags_divergence():
    recs = [_r("codex", "famA", "correct", "增大超时"), _r("codex", "famA", "correct", "增大超时", 1), _r("claude-code", "famB", "regressed", "重启服务"),
            _r("codex", "unknown", "correct", "x"), {"kind": "trace", "text": "tool=x", "outcome": "ambiguous"}]
    t = cm.comparison_table(recs, signals_by_session={"claude-code0": [{"type": "correction"}]})
    assert t["records_scanned"] == 4 and t["fingerprints_with_multiple_known_actors"] == 1
    cand = t["candidates"][0]
    assert cand["divergent"] and cand["known_actors"] == 2
    b = next(a for a in cand["actors"] if a["host"] == "claude-code")
    assert b["signals"] == {"correction": 1} and b["top_actions"] == ["重启服务"]


def test_single_actor_is_not_candidate():
    assert cm.comparison_table([_r("codex", "famA", "correct", "a")])["candidates"] == []


def test_distill_default_off_and_fake_extractor(monkeypatch):
    t = cm.comparison_table([_r("codex", "famA", "correct", "a"), _r("claude-code", "famB", "regressed", "b")])
    fake = lambda fp, actors: {"text": "共性：先看超时再重试"}
    monkeypatch.delenv("EVOLVING_PROFILE_PROCESS_CROSS_MODEL", raising=False)
    assert cm.distill_candidates(t, fake) == []
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_CROSS_MODEL", "1")
    out = cm.distill_candidates(t, fake)
    assert out[0]["rollout_state"] == "shadow" and out[0]["text"].startswith("共性")
    assert cm.distill_candidates(t, lambda *a: (_ for _ in ()).throw(RuntimeError("x"))) == []
