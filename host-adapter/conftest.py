"""Shared test isolation for the host adapter."""
import os
import sys
from pathlib import Path

import pytest

# EP's own switch file (<state root>/config/switches.env) must not leak the owner's live switches
# into tests, including hook scripts the tests start as subprocesses (they inherit this).
os.environ.setdefault('EVOLVING_PROFILE_SWITCH_FILE', 'off')
# Both default to on in production; most tests inspect records.json directly, so they opt in explicitly.
os.environ.setdefault('EVOLVING_PROFILE_PROCESS_JOURNAL', '0')
os.environ.setdefault('EVOLVING_PROFILE_PROCESS_SEARCH_VIEW', '0')
# 单元测试不连线上的打分服务；test_tool_judge.py 自己打开。
os.environ['EVOLVING_PROFILE_TOOL_JUDGE'] = 'off'
# 也不查线上账本；test_ask_outcome.py 自己打开。
os.environ['EVOLVING_PROFILE_ASK_OUTCOME'] = 'off'

# runtime_settings 在相邻的 guidance/ 目录：干净 shell 里直接跑 pytest 也要能找到它
_GUIDANCE = Path(__file__).resolve().parent.parent / 'guidance'
if _GUIDANCE.is_dir() and str(_GUIDANCE) not in sys.path:
    sys.path.insert(0, str(_GUIDANCE))


@pytest.fixture(autouse=True)
def _private_source_cache(tmp_path_factory, monkeypatch):
    # Decompressed rollouts are cached on disk; tests must never write into the real EP state.
    monkeypatch.setenv('EVOLVING_PROFILE_SOURCE_CACHE', str(tmp_path_factory.mktemp('source-cache')))
    # The real cache also shrinks with free disk space; keep tests independent of this machine's disk.
    import lib.session_paths as sp
    monkeypatch.setattr(sp, 'SOURCE_CACHE_MIN_FREE_BYTES', 0)
    # The judge's mode comes from the owner's live settings file; tests must not depend on it.
    import copy
    import lib.jev_judge as jj
    from runtime_settings import DEFAULT_SETTINGS
    monkeypatch.setattr(jj, 'load_runtime_settings', lambda *a, **k: copy.deepcopy(DEFAULT_SETTINGS))


@pytest.fixture(autouse=True)
def _no_leaked_synthetic_mark():
    # Code under test marks its own process as synthetic, which switches capture off for every later test.
    before = os.environ.pop('EP_SYNTHETIC_TYPE', None)
    yield
    os.environ.pop('EP_SYNTHETIC_TYPE', None)
    if before is not None:
        os.environ['EP_SYNTHETIC_TYPE'] = before


@pytest.fixture(autouse=True)
def _private_llm_guard_state(tmp_path_factory, monkeypatch):
    # Every model call goes through guidance/llm_budget_guard.py. Tests use fake openers, so keep the
    # usage log and the foreground-priority markers private, and never ask a live API for the budget.
    import llm_budget_guard as guard
    root = tmp_path_factory.mktemp('llm-guard')
    monkeypatch.setattr(guard, 'USAGE_LOG', root / 'usage.jsonl')
    monkeypatch.setattr(guard, 'budget_tier', lambda **kwargs: None)
    monkeypatch.setenv('EVOLVING_PROFILE_LLM_PRIORITY_DIR', str(root / 'priority'))
