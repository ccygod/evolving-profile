"""The hourly events sync writes session summaries in the six-column format, like the nightly job."""

from pathlib import Path

import v6.daemon as daemon


def _run(tmp_path, monkeypatch, env_value=None):
    ev = tmp_path / "events"
    ev.mkdir()
    for name in ("replay.py", "agent_typed.py", "ledger.py", "entity_state.py", "summarize.py"):
        (ev / name).write_text("")
    calls = []
    monkeypatch.setattr(daemon, "_run_cmd", lambda cmd, **kw: calls.append((cmd, kw)) or {"status": "ok"})
    monkeypatch.setattr(daemon, "_code_dir", lambda root, name, legacy: ev)
    if env_value is None:
        monkeypatch.delenv("EP_EPISODE_SIX_COLUMN", raising=False)
    else:
        monkeypatch.setenv("EP_EPISODE_SIX_COLUMN", env_value)
    daemon._run_events_sync_py("python", tmp_path)
    return {Path(cmd[1]).name: kw for cmd, kw in calls if len(cmd) > 1}


def test_summaries_default_to_six_column(tmp_path, monkeypatch):
    calls = _run(tmp_path, monkeypatch)
    assert calls["summarize.py"]["env"] == {"EP_EPISODE_SIX_COLUMN": "1"}
    assert calls["ledger.py"].get("env") is None
    # Who typed a message is settled after the adapters and before the ledger is built from it.
    assert list(calls).index("replay.py") < list(calls).index("agent_typed.py") < list(calls).index("ledger.py")


def test_explicit_setting_wins(tmp_path, monkeypatch):
    calls = _run(tmp_path, monkeypatch, env_value="0")
    assert calls["summarize.py"]["env"] == {"EP_EPISODE_SIX_COLUMN": "0"}
