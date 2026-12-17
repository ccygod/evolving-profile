"""Keep model-call accounting out of the real EP state while tests run."""
import pytest

import llm_budget_guard as guard


@pytest.fixture(autouse=True)
def _private_llm_guard_state(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp("llm-guard")
    monkeypatch.setattr(guard, "USAGE_LOG", root / "usage.jsonl")
    monkeypatch.setenv("EVOLVING_PROFILE_LLM_PRIORITY_DIR", str(root / "priority"))
