"""Shared test isolation for the host adapter."""
import pytest


@pytest.fixture(autouse=True)
def _private_source_cache(tmp_path_factory, monkeypatch):
    # Decompressed rollouts are cached on disk; tests must never write into the real EP state.
    monkeypatch.setenv('EVOLVING_PROFILE_SOURCE_CACHE', str(tmp_path_factory.mktemp('source-cache')))
