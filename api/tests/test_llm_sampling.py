import pytest

from evolving_profile_api.engine.llm_sampling import accepts_temperature, effective_temperature


def test_default_table_drops_temperature_for_haiku_family(monkeypatch):
    monkeypatch.delenv("EVOLVING_PROFILE_API_LLM_NO_TEMPERATURE_MODELS", raising=False)
    monkeypatch.delenv("EVOLVING_PROFILE_API_LLM_SAMPLING_TABLE", raising=False)
    assert effective_temperature("claude-haiku-5-5", 0.0) is None
    assert effective_temperature("anthropic/Claude-Haiku-5-5", 0.3) is None
    assert effective_temperature("gpt-6.1-terra", 0.0) == 0.0
    assert effective_temperature("claude-haiku-5-5", None) is None


def test_table_is_configurable_and_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_API_LLM_NO_TEMPERATURE_MODELS", "foo-*, *-bar")
    assert not accepts_temperature("foo-1") and not accepts_temperature("x-bar") and accepts_temperature("claude-haiku-5-5")
    monkeypatch.setenv("EVOLVING_PROFILE_API_LLM_NO_TEMPERATURE_MODELS", "")
    assert accepts_temperature("foo-1")
    monkeypatch.setenv("EVOLVING_PROFILE_API_LLM_NO_TEMPERATURE_MODELS", "foo-*")
    monkeypatch.setenv("EVOLVING_PROFILE_API_LLM_SAMPLING_TABLE", "0")
    assert accepts_temperature("foo-1")


@pytest.mark.asyncio
async def test_wrapper_does_not_send_temperature_to_listed_model(monkeypatch):
    from evolving_profile_api.engine.llm_wrapper import LLMProvider

    monkeypatch.delenv("EVOLVING_PROFILE_API_LLM_NO_TEMPERATURE_MODELS", raising=False)
    seen = {}

    class _Impl:
        def supports_attempt_scoped_concurrency(self):
            return False

        async def call(self, **kw):
            seen.update(kw)
            return "ok"

    llm = LLMProvider(provider="mock", api_key="x", base_url="", model="claude-haiku-5-5")
    llm._provider_impl = _Impl()
    await llm.call(messages=[{"role": "user", "content": "hi"}], temperature=0.0, scope="consolidation")
    assert seen["temperature"] is None
    llm.model = "gpt-6.1-terra"
    await llm.call(messages=[{"role": "user", "content": "hi"}], temperature=0.0, scope="consolidation")
    assert seen["temperature"] == 0.0
