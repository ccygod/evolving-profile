"""The health watch surfaces ops-config-check findings as warn alerts (and stays silent when the script is not installed)."""
import importlib.util
import plistlib
from pathlib import Path

spec = importlib.util.spec_from_file_location("ep_health_watch", Path(__file__).with_name("ep-health-watch.py"))
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)


def test_findings_become_warn_alerts(tmp_path, monkeypatch):
    home = tmp_path / "home"
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "com.evolving-profile.gone.plist").write_bytes(
        plistlib.dumps({"Label": "com.evolving-profile.gone", "ProgramArguments": ["/bin/sh", str(tmp_path / "missing.py")]}))
    ep = home / ".evolving-profile"
    (ep / "profiles").mkdir(parents=True)
    (ep / "profiles" / "evolving-profile-api.env").write_text("EVOLVING_PROFILE_API_LLM_1_BASE_URL=https://docs.example.com/get-api-key\n")
    monkeypatch.setattr(hw, "HOME", home)
    monkeypatch.setattr(hw, "EP", ep)
    out = hw.check_ops_config()
    ids = {a["id"] for a in out["alerts"]}
    assert out["status"] == "warn"
    assert "ops_config:env:bad_endpoint:EVOLVING_PROFILE_API_LLM_1_BASE_URL" in ids
    assert any(i.startswith("ops_config:launchd:missing_path:com.evolving-profile.gone") for i in ids)
    assert all(not i.startswith("ops_config:doc-keys") for i in ids)
