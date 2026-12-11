"""Shared test isolation for the host adapter."""
import pytest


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
