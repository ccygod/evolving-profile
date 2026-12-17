"""B5: the derived-layer filter follows the supersession flag.

Review / acceptance fixes, 2026-12-17. Fictional data; test pg0 instance.
"""


from evolving_profile_api.engine.memories import lifecycle


# --------------------------------------------------------------------------- B5


def test_b5_derived_filter_follows_the_chain_flag(monkeypatch):
    monkeypatch.delenv(lifecycle.ENV_DERIVED_FILTER, raising=False)
    monkeypatch.setattr(lifecycle, "supersession_enabled", lambda: False)
    assert lifecycle.retired_observation_clause("") == ""
    monkeypatch.setattr(lifecycle, "supersession_enabled", lambda: True)
    assert lifecycle.derived_filter_enabled() and lifecycle.retired_observation_clause("") != ""
