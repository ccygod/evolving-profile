"""Model calls made outside the API process count toward the same daily token budget."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from evolving_profile_api.engine import daily_token_budget as budget
from evolving_profile_api.engine.offledger_usage import usage_since


def line(at, tokens, status="ok"):
    return json.dumps({"at": at.isoformat(), "scope": "s", "model": "m", "status": status, "total_tokens": tokens}) + "\n"


NOW = datetime.now(timezone.utc)
START = NOW - timedelta(hours=3)


def test_only_today_counts_and_errors_are_split_out(tmp_path):
    log = tmp_path / "u.jsonl"
    log.write_text(line(NOW - timedelta(days=1), 900) + line(NOW - timedelta(hours=1), 100)
                   + line(NOW, 40, status="error"))
    assert usage_since(START, log) == {"calls": 2, "total_tokens": 140, "error_tokens": 40}


def test_damaged_lines_and_a_missing_file_count_as_nothing(tmp_path):
    log = tmp_path / "u.jsonl"
    log.write_text("not json\n" + '{"at": "garbage"}\n' + line(NOW, 5))
    assert usage_since(START, log)["total_tokens"] == 5
    assert usage_since(START, tmp_path / "missing.jsonl") == {"calls": 0, "total_tokens": 0, "error_tokens": 0}


def test_naive_timestamps_are_read_as_utc(tmp_path):
    log = tmp_path / "u.jsonl"
    log.write_text(json.dumps({"at": NOW.replace(tzinfo=None).isoformat(), "total_tokens": 9}) + "\n")
    assert usage_since(START, log)["total_tokens"] == 9


@pytest.mark.asyncio
async def test_daily_budget_includes_usage_reported_by_outside_scripts(tmp_path, monkeypatch):
    log = tmp_path / "u.jsonl"
    log.write_text(line(NOW, 12_000_000))
    monkeypatch.setenv("EVOLVING_PROFILE_OFFLEDGER_LLM_USAGE", str(log))
    state = await budget.get_daily_token_budget(None, force_refresh=True)
    assert state["today_tokens"] >= 12_000_000
    assert state["today_calls"] >= 1


@pytest.mark.asyncio
async def test_a_large_outside_total_reaches_the_pause_tiers(tmp_path, monkeypatch):
    log = tmp_path / "u.jsonl"
    log.write_text(line(NOW, 30_000_000))
    monkeypatch.setenv("EVOLVING_PROFILE_OFFLEDGER_LLM_USAGE", str(log))
    state = await budget.get_daily_token_budget(None, force_refresh=True)
    assert state["effective_tier"] in ("downgrade", "hard_cap")
