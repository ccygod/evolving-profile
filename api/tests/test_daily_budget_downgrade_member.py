"""Downgrade modes: fallback_member routes to a named member; local_4b never means "the last member"."""

import json
from types import SimpleNamespace

import evolving_profile_api.engine.daily_token_budget as dtb
import evolving_profile_api.engine.memory_engine as me


def _settings(tmp_path, **budget):
    path = tmp_path / "runtime-settings.json"
    path.write_text(json.dumps({"daily_token_budget": budget}), encoding="utf-8")
    return dtb.load_daily_budget_settings(path)[0]


def test_fallback_member_mode_and_model_are_read_from_settings(tmp_path):
    cfg = _settings(tmp_path, downgrade_mode="fallback_member", downgrade_model=" claude-haiku-5-5 ")
    assert cfg["downgrade_mode"] == "fallback_member"
    assert cfg["downgrade_model"] == "claude-haiku-5-5"
    state = dtb.evaluate_budget_state(16_000_000, cfg, today_str="2026-12-15")
    assert state["effective_tier"] == "downgrade"
    assert state["downgrade_model"] == "claude-haiku-5-5"


def test_unknown_mode_still_falls_back_to_eco(tmp_path):
    cfg = _settings(tmp_path, downgrade_mode="cheapest_please")
    assert cfg["downgrade_mode"] == "eco_same_model"
    assert cfg["downgrade_model"] == ""


def _engine(members, monkeypatch):
    built = []

    def fake_member_to_llm(member, config, defaults):
        built.append(member.model)
        return SimpleNamespace(model=member.model)

    monkeypatch.setattr(me, "_member_to_llm", fake_member_to_llm)
    members = [SimpleNamespace(model=m, base_url="https://x", provider="openai") for m in members]
    cache: dict = {}
    return (lambda model: me._downgrade_member_llm(members, cache, None, None, model)), built


def test_the_named_member_is_chosen_by_exact_model_and_built_once(monkeypatch):
    pick, built = _engine(["qwen3.7-flash", "claude-haiku-5-5"], monkeypatch)
    assert pick("claude-haiku-5-5").model == "claude-haiku-5-5"
    assert pick("claude-haiku-5-5").model == "claude-haiku-5-5"
    assert built == ["claude-haiku-5-5"]


def test_an_unknown_or_empty_model_never_picks_some_other_member(monkeypatch):
    pick, built = _engine(["qwen3.7-flash", "claude-haiku-5-5"], monkeypatch)
    assert pick("claude-haiku") is None
    assert pick("") is None
    assert built == []
