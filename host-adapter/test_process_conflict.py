from lib import process_conflict as pc


def claim(id, key, value, source_type, at=None, **kw):
    return {"id": id, "key": key, "value": value, "source_type": source_type, **({"at": at} if at else {}), **kw}


def winner(result, key="port"):
    return (result["resolutions"][key]["winner"] or {}).get("id")


def test_order_constant():
    assert pc.ORDER == ("current_instruction", "safety_forget", "environment_truth", "skill_preference", "background")


def test_each_adjacent_pair_follows_order():
    chain = [("a", "user_prompt"), ("b", "safety_policy"), ("c", "runtime_probe"), ("d", "skill"), ("e", "summary")]
    for i in range(len(chain) - 1):
        high, low = chain[i], chain[i + 1]
        result = pc.resolve_conflicts([claim(low[0], "port", 1, low[1]), claim(high[0], "port", 2, high[1])])
        assert winner(result) == high[0]
        assert result["resolutions"]["port"]["overridden"][0]["id"] == low[0]       # 落败的保留并标注
        assert result["resolutions"]["port"]["overridden"][0]["overridden_by"] == high[0]


def test_unknown_source_falls_to_background_and_loses():
    result = pc.resolve_conflicts([claim("x", "k", 1, "mystery"), claim("y", "k", 2, "preference")])
    assert winner(result, "k") == "y"


def test_same_class_newer_wins_and_tie_is_unresolved():
    newer = pc.resolve_conflicts([claim("o", "k", 1, "skill", at="2026-01-01"), claim("n", "k", 2, "skill", at="2026-02-01")])
    assert winner(newer, "k") == "n" and newer["resolutions"]["k"]["rule"] == "recency_within_class"
    tie = pc.resolve_conflicts([claim("p", "k", 1, "skill", at="2026-01-01"), claim("q", "k", 2, "skill", at="2026-01-01")])
    assert tie["resolutions"]["k"]["winner"] is None and len(tie["resolutions"]["k"]["unresolved"]) == 2
    agree = pc.resolve_conflicts([claim("p", "k", 1, "skill"), claim("q", "k", 1, "skill")])
    assert agree["resolutions"]["k"]["winner"] is not None


def test_forget_suppresses_environment_truth_but_not_current_instruction():
    claims = [claim("env", "k", 1, "runtime_probe"), claim("cur", "k2", 5, "user_prompt"),
              claim("f", None, None, "forget_request", action="forget", targets=["env", "cur"])]
    result = pc.resolve_conflicts(claims)
    assert [s["id"] for s in result["suppressed"]] == ["env"]
    assert "k" not in result["resolutions"] and winner(result, "k2") == "cur"


def test_independent_keys_do_not_interfere_and_switch_default_off():
    result = pc.resolve_conflicts([claim("a", "x", 1, "skill"), claim("b", "y", 2, "summary")])
    assert winner(result, "x") == "a" and winner(result, "y") == "b"
    assert pc.conflict_order_enabled({}) is False and pc.conflict_order_enabled({"EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER": "on"})
