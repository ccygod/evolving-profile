"""The daily token guard says when it could not count, and a damaged settings file does not reset the limits."""
import json

import pytest

import evolving_profile_api.engine.daily_token_budget as dtb
from evolving_profile_api.engine import offledger_usage


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(dtb, "_last_settings", {})
    monkeypatch.setattr(dtb, "_cache", {"ts": 0.0, "mtime": None, "result": None})
    monkeypatch.setenv("EVOLVING_PROFILE_RUNTIME_SETTINGS", str(tmp_path / "s.json"))
    monkeypatch.setenv("EVOLVING_PROFILE_OFFLEDGER_LLM_USAGE", str(tmp_path / "u.jsonl"))


def _write(tmp_path, text):
    (tmp_path / "s.json").write_text(text)


@pytest.mark.asyncio
async def test_damaged_settings_keep_the_last_limits(tmp_path):
    _write(tmp_path, json.dumps({"daily_token_budget": {"warn_tokens": 1_000_000, "downgrade_tokens": 2_000_000,
                                                        "hard_cap_tokens": 3_000_000}}))
    first = await dtb.get_daily_token_budget(None, force_refresh=True)
    assert first["hard_cap_tokens"] == 3_000_000 and "incomplete" not in first
    _write(tmp_path, "{broken")
    second = await dtb.get_daily_token_budget(None, force_refresh=True)
    assert second["hard_cap_tokens"] == 3_000_000 and second["incomplete"] == ["limits"]


@pytest.mark.asyncio
async def test_missing_settings_and_log_are_normal():
    assert "incomplete" not in await dtb.get_daily_token_budget(None, force_refresh=True)


@pytest.mark.asyncio
async def test_unreadable_outside_log_is_reported(monkeypatch):
    def broken(*_):
        raise PermissionError("no")
    monkeypatch.setattr(offledger_usage, "usage_since", broken)
    assert (await dtb.get_daily_token_budget(None, force_refresh=True))["incomplete"] == ["model calls made outside the API"]


@pytest.mark.asyncio
async def test_failed_database_count_is_reported(monkeypatch):
    def broken(*_):
        raise RuntimeError("db down")
    monkeypatch.setattr(dtb, "acquire_with_retry", broken)
    state = await dtb.get_daily_token_budget(object(), force_refresh=True)
    assert state["incomplete"] == ["model calls of the API"] and state["effective_tier"] == "ok"
