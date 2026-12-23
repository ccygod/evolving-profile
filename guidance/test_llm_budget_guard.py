"""Scripts that call the model endpoint themselves share the daily token budget with the API."""
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import llm_budget_guard as guard  # noqa: E402


class FakeResponse(io.BytesIO):
    def __init__(self, payload):
        super().__init__(json.dumps(payload).encode())


@pytest.fixture(autouse=True)
def fresh_cache():
    guard._tier_cache.update(at=0.0, tier=None)
    yield
    guard._tier_cache.update(at=0.0, tier=None)


def test_background_call_pauses_at_downgrade_and_hard_cap():
    for tier in ("downgrade", "hard_cap"):
        guard._tier_cache.update(at=0.0, tier=None)
        with pytest.raises(guard.BudgetPaused) as raised:
            guard.ensure_background_allowed(fetch=lambda tier=tier: {"effective_tier": tier})
        assert raised.value.tier == tier


def test_ok_and_warn_tiers_let_work_through():
    for tier in ("ok", "warn"):
        guard._tier_cache.update(at=0.0, tier=None)
        guard.ensure_background_allowed(fetch=lambda tier=tier: {"effective_tier": tier})


def test_unreachable_budget_api_fails_open():
    def broken():
        raise ConnectionError("api down")
    guard.ensure_background_allowed(fetch=broken)  # monitoring trouble must not stop the work


def test_disabled_guard_never_pauses():
    guard.ensure_background_allowed(fetch=lambda: {"enabled": False, "effective_tier": "hard_cap"})


def test_tier_is_cached_between_calls():
    calls = []
    def fetch():
        calls.append(1)
        return {"effective_tier": "ok"}
    guard.budget_tier(fetch=fetch)
    guard.budget_tier(fetch=fetch)
    assert len(calls) == 1


def test_guarded_call_records_usage_and_returns_the_body(tmp_path):
    log = tmp_path / "usage.jsonl"
    guard._tier_cache.update(at=guard.time.monotonic(), tier="ok")
    body = {"model": "m1", "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}, "choices": []}
    with guard.guarded_urlopen("req", timeout=5, scope="test_scope", path=log, opener=lambda r, timeout: FakeResponse(body)) as response:
        assert json.loads(response.read())["model"] == "m1"
    row = json.loads(log.read_text().splitlines()[0])
    assert row["scope"] == "test_scope" and row["total_tokens"] == 120 and row["status"] == "ok"


def test_failed_call_is_counted_as_an_error_row(tmp_path):
    log = tmp_path / "usage.jsonl"
    guard._tier_cache.update(at=guard.time.monotonic(), tier="ok")
    def refuse(request, timeout):
        raise TimeoutError("slow")
    with pytest.raises(TimeoutError):
        guard.guarded_urlopen("req", scope="s", path=log, opener=refuse, sleep=lambda seconds: None)
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert rows and all(row["status"] == "error" and row["caller"] == "s" for row in rows)


def test_paused_background_call_never_reaches_the_network(tmp_path):
    guard._tier_cache.update(at=guard.time.monotonic(), tier="hard_cap")
    def must_not_run(request, timeout):
        raise AssertionError("network used while paused")
    with pytest.raises(guard.BudgetPaused):
        guard.guarded_urlopen("req", scope="s", path=tmp_path / "u.jsonl", opener=must_not_run)


def test_interactive_call_is_counted_but_never_paused(tmp_path):
    log = tmp_path / "usage.jsonl"
    guard._tier_cache.update(at=guard.time.monotonic(), tier="hard_cap")
    body = {"usage": {"total_tokens": 7}}
    with guard.guarded_urlopen("req", scope="live", background=False, path=log, opener=lambda r, timeout: FakeResponse(body)) as response:
        response.read()
    assert json.loads(log.read_text())["total_tokens"] == 7


def test_usage_is_recorded_once_per_response(tmp_path):
    log = tmp_path / "usage.jsonl"
    guard._tier_cache.update(at=guard.time.monotonic(), tier="ok")
    with guard.guarded_urlopen("req", scope="s", path=log, opener=lambda r, timeout: FakeResponse({"usage": {"total_tokens": 5}})) as response:
        response.read()
        response.read()
    assert len(log.read_text().splitlines()) == 1


def test_recording_never_raises_even_if_the_log_cannot_be_written(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    guard.record_usage("s", "m", {"total_tokens": 1}, path=blocker / "child" / "usage.jsonl")  # parent is a file


# ---- usage field mapping (both naming families) and estimation
def test_normalize_usage_understands_both_naming_families():
    chat = guard.normalize_usage({"prompt_tokens": 10, "completion_tokens": 5})
    assert (chat["prompt_tokens"], chat["completion_tokens"], chat["total_tokens"], chat["estimated"]) == (10, 5, 15, False)
    review = guard.normalize_usage({"input_tokens": 70, "output_tokens": 30})
    assert (review["prompt_tokens"], review["completion_tokens"], review["total_tokens"], review["estimated"]) == (70, 30, 100, False)
    # a reported total that is larger than the parts wins; a smaller one never lowers the sum
    assert guard.normalize_usage({"input_tokens": 70, "output_tokens": 30, "total_tokens": 130})["total_tokens"] == 130
    assert guard.normalize_usage({"input_tokens": 70, "output_tokens": 30, "total_tokens": 5})["total_tokens"] == 100


def test_normalize_usage_estimates_from_characters_only_when_nothing_is_reported():
    estimated = guard.normalize_usage(None, prompt_chars=300, completion_chars=31)
    assert estimated == {"prompt_tokens": 100, "completion_tokens": 11, "total_tokens": 111, "estimated": True}
    assert guard.normalize_usage({"input_tokens": 1}, prompt_chars=900)["estimated"] is False
    assert guard.normalize_usage(None)["total_tokens"] == 0


def test_review_endpoint_usage_is_counted_in_tokens_not_just_calls(tmp_path):
    log = tmp_path / "usage.jsonl"
    guard._tier_cache.update(at=guard.time.monotonic(), tier="ok")
    body = {"model": "judge", "usage": {"input_tokens": 70, "output_tokens": 30}}
    with guard.call_model("req", timeout=5, caller="jev_test", priority="foreground", path=log,
                          opener=lambda r, timeout: FakeResponse(body)) as response:
        response.read()
    row = json.loads(log.read_text().splitlines()[0])
    assert (row["prompt_tokens"], row["completion_tokens"], row["total_tokens"]) == (70, 30, 100)
    assert "estimated" not in row
    # the API's daily budget adds up exactly this field
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))
    from evolving_profile_api.engine.offledger_usage import usage_since
    from datetime import datetime, timezone
    assert usage_since(datetime(2000, 1, 1, tzinfo=timezone.utc), log)["total_tokens"] == 100


def test_missing_usage_is_estimated_from_request_and_response_size_and_marked(tmp_path):
    import urllib.request
    log = tmp_path / "usage.jsonl"
    guard._tier_cache.update(at=guard.time.monotonic(), tier="ok")
    request = urllib.request.Request("http://localhost/x", data=b"x" * 600)
    payload = {"model": "judge", "choices": []}
    with guard.call_model(request, timeout=5, caller="est_test", priority="foreground", path=log,
                          opener=lambda r, timeout: FakeResponse(payload)) as response:
        raw = response.read()
    row = json.loads(log.read_text().splitlines()[0])
    assert row["estimated"] is True and row["prompt_tokens"] == 200
    assert row["completion_tokens"] == -(-len(raw) // 3) and row["total_tokens"] == 200 + row["completion_tokens"]


def test_failed_call_is_never_estimated(tmp_path):
    log = tmp_path / "usage.jsonl"
    guard.record_usage("s", None, None, status="error", path=log, prompt_chars=900, completion_chars=900)
    row = json.loads(log.read_text().splitlines()[0])
    assert row["total_tokens"] == 0 and "estimated" not in row


def _chain_settings(tmp_path):
    settings = tmp_path / "runtime-settings.json"
    settings.write_text(json.dumps({"providers": {
        "primary": {"name": "main-co", "base_url": "https://api.example.test/v1", "model": "big-1", "api_key": "secret-1"},
        "fallbacks": [{"name": "alt-a", "base_url": "https://alt.example.test/v1/", "model": "small-1", "api_key": "secret-2"}]}}))
    return settings


def test_usage_row_names_the_chain_member_the_call_was_addressed_to(tmp_path, monkeypatch):
    import urllib.request
    monkeypatch.setattr(guard, "STATE_ROOT", tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "runtime-settings.json").write_text(_chain_settings(tmp_path).read_text())
    guard._tier_cache.update(at=guard.time.monotonic(), tier="ok")
    log = tmp_path / "usage.jsonl"

    def ask(base, model, body):
        request = urllib.request.Request(guard.chat_completions_url(base), data=json.dumps({"model": model}).encode())
        with guard.call_model(request, timeout=5, caller="member_test", priority="foreground", path=log,
                              opener=lambda r, timeout: FakeResponse(body)) as response:
            response.read()

    ask("https://api.example.test/v1", "big-1", {"model": "big-1", "usage": {"prompt_tokens": 7, "completion_tokens": 3}})
    ask("https://alt.example.test/v1", "small-1", {"model": "small-1", "usage": {"prompt_tokens": 5, "completion_tokens": 1}})
    ask("https://elsewhere.example.test/v1", "judge-9", {"model": "judge-9", "usage": {"prompt_tokens": 2, "completion_tokens": 2}})
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [(r["role"], r["slot"], r["via_fallback"], r["provider"]) for r in rows] == [
        ("primary", 0, False, "main-co"), ("fallback", 1, True, "alt-a"), ("other", None, False, "elsewhere.example.test")]
    assert "secret" not in log.read_text()


def test_failed_call_still_says_which_model_was_asked_for(tmp_path, monkeypatch):
    import urllib.request
    monkeypatch.setattr(guard, "STATE_ROOT", tmp_path)
    log = tmp_path / "usage.jsonl"
    request = urllib.request.Request("https://api.example.test/v1/chat/completions", data=json.dumps({"model": "big-1"}).encode())

    def boom(r, timeout):
        raise OSError("down")

    with pytest.raises(OSError):
        guard.call_model(request, timeout=5, caller="member_test", priority="foreground", path=log, opener=boom)
    row = json.loads(log.read_text().splitlines()[0])
    assert row["status"] == "error" and row["model"] == "big-1" and row["total_tokens"] == 0


def test_answer_without_model_name_falls_back_to_the_requested_model(tmp_path):
    import urllib.request
    guard._tier_cache.update(at=guard.time.monotonic(), tier="ok")
    log = tmp_path / "usage.jsonl"
    request = urllib.request.Request("https://api.example.test/v1/chat/completions", data=json.dumps({"model": "big-1"}).encode())
    with guard.call_model(request, timeout=5, caller="member_test", priority="foreground", path=log,
                          opener=lambda r, timeout: FakeResponse({"usage": {"prompt_tokens": 1, "completion_tokens": 1}})) as response:
        response.read()
    assert json.loads(log.read_text().splitlines()[0])["model"] == "big-1"


def test_unreadable_settings_leave_the_row_usable(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "STATE_ROOT", tmp_path / "nowhere")
    assert guard.identify_member("https://x.example.test/v1", "m")["role"] == "other"


def test_unknown_budget_and_lost_usage_are_noted_but_never_stop_the_call(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(guard, "_note_quiet", lambda where, exc: seen.append(where))

    def down():
        raise OSError("refused")
    assert guard.budget_tier(force=True, fetch=down) is None
    blocked = tmp_path / "file"
    blocked.write_text("")
    guard.record_usage("s", "m", {"total_tokens": 1}, path=blocked / "u.jsonl")
    assert seen == ["llm_budget_guard.budget_tier", "llm_budget_guard.record_usage"]


def test_note_quiet_survives_a_missing_recorder(monkeypatch, tmp_path):
    monkeypatch.delitem(sys.modules, "ep_quiet_failures", raising=False)
    monkeypatch.setattr(guard, "__file__", str(tmp_path / "a" / "b" / "guard.py"))
    guard._note_quiet("x", ValueError("y"))


def _keyed_call(tmp_path, monkeypatch, *, slot_model="gpt-main", model="gpt-main", system="S" * 5000, opener=None):
    import urllib.request
    monkeypatch.setattr(guard, "provider_chain", lambda path=None: [
        {"slot": 0, "name": "main", "base_url": "https://one.example/v1", "model": slot_model}])
    sent = []

    def record(request, timeout):
        sent.append(json.loads(request.data))
        if opener:
            return opener(request, len(sent))
        return FakeResponse({"usage": {"prompt_tokens": 9, "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 7}}})
    body = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": "hi"}]}
    request = urllib.request.Request("https://one.example/v1/chat/completions", data=json.dumps(body).encode(), method="POST")
    log = tmp_path / "u.jsonl"
    with guard.call_model(request, timeout=5, caller="t", priority="foreground", path=log, opener=record) as response:
        response.read()
    return sent, [json.loads(line) for line in log.read_text().splitlines()]


def test_primary_gpt_calls_name_their_shared_opening_and_count_cache_hits(tmp_path, monkeypatch):
    one, rows = _keyed_call(tmp_path, monkeypatch, system="S" * 4000 + "tail one")
    two, _ = _keyed_call(tmp_path, monkeypatch, system="S" * 4000 + "tail two")
    other, _ = _keyed_call(tmp_path, monkeypatch, system="another job")
    assert one[0]["prompt_cache_key"] == two[0]["prompt_cache_key"] != other[0]["prompt_cache_key"]
    assert rows[0]["cached_tokens"] == 7


def test_other_models_and_endpoints_never_see_the_cache_field(tmp_path, monkeypatch):
    sent, _ = _keyed_call(tmp_path, monkeypatch, slot_model="qwen", model="qwen")
    assert "prompt_cache_key" not in sent[0]
    sent, _ = _keyed_call(tmp_path, monkeypatch, slot_model="gpt-main", model="gpt-else")
    assert "prompt_cache_key" not in sent[0]


def test_an_endpoint_that_refuses_the_cache_field_is_asked_once_without_it(tmp_path, monkeypatch):
    import urllib.error

    def picky(request, count):
        if "prompt_cache_key" in json.loads(request.data):
            raise urllib.error.HTTPError(request.full_url, 400, "unknown field", {}, None)
        return FakeResponse({"usage": {"total_tokens": 5}})
    sent, rows = _keyed_call(tmp_path, monkeypatch, opener=picky)
    assert ["prompt_cache_key" in body for body in sent] == [True, False]
    assert [row["status"] for row in rows] == ["error", "ok"]
