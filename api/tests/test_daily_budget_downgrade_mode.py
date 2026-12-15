"""Only eco_same_model and local_4b are downgrade modes; anything else, including the removed
fallback_member, stays on eco_same_model."""

import json

import evolving_profile_api.engine.daily_token_budget as dtb


def _settings(tmp_path, **budget):
    path = tmp_path / "runtime-settings.json"
    path.write_text(json.dumps({"daily_token_budget": budget}), encoding="utf-8")
    return dtb.load_daily_budget_settings(path)[0]


def test_unknown_or_removed_modes_fall_back_to_eco(tmp_path):
    for mode in ("cheapest_please", "fallback_member"):
        assert _settings(tmp_path, downgrade_mode=mode)["downgrade_mode"] == "eco_same_model"


def test_local_4b_is_kept(tmp_path):
    assert _settings(tmp_path, downgrade_mode="local_4b")["downgrade_mode"] == "local_4b"
