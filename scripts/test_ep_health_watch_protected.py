"""protected_paths: a path the services depend on must raise a critical alert once it disappears."""
import importlib.util
import json
import plistlib
from pathlib import Path

spec = importlib.util.spec_from_file_location("ep_health_watch", Path(__file__).with_name("ep-health-watch.py"))
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)


def setup_home(tmp_path):
    home = tmp_path / "home"
    (home / "Library" / "LaunchAgents").mkdir(parents=True)
    api = home / "src" / "api"
    api.mkdir(parents=True)
    script = home / "bin" / "run-api.zsh"
    script.parent.mkdir()
    script.write_text(f"#!/bin/zsh\nEP_ROOT={api}\ncd \"$EP_ROOT\"\nexec python -m app >> {home}/logs/api.log\n")
    plist = {"Label": "com.evolving-profile.api", "ProgramArguments": ["/bin/zsh", str(script)],
             "WorkingDirectory": str(api)}
    (home / "Library" / "LaunchAgents" / "com.evolving-profile.api.plist").write_bytes(plistlib.dumps(plist))
    manifest = home / ".evolving-profile" / "state" / "protected-paths.json"
    return home, api, script, manifest


def run(home, manifest):
    return hw.check_protected_paths(plist_dir=home / "Library" / "LaunchAgents", manifest=manifest, home=home)


def test_existing_dependencies_are_recorded_and_healthy(tmp_path):
    home, api, script, manifest = setup_home(tmp_path)
    out = run(home, manifest)
    assert out["status"] == "ok"
    recorded = json.loads(manifest.read_text())["paths"]
    assert str(api) in recorded and str(script) in recorded
    assert recorded[str(api)]["referenced_by"] == ["com.evolving-profile.api.plist"]


def test_runtime_only_paths_never_count(tmp_path):
    home, *_ , manifest = setup_home(tmp_path)
    run(home, manifest)
    recorded = json.loads(manifest.read_text())["paths"]
    assert not any(p.endswith(".log") for p in recorded)  # the log file is created at runtime


def test_deleted_dependency_is_critical_once_it_was_seen(tmp_path):
    home, api, script, manifest = setup_home(tmp_path)
    assert run(home, manifest)["status"] == "ok"
    script.unlink()
    out = run(home, manifest)
    assert out["status"] == "critical"
    assert any(a["id"] == "protected_paths:missing" for a in out["alerts"])
    assert str(script) in out["details"]["missing"]


def test_never_existing_path_does_not_alarm(tmp_path):
    home, api, script, manifest = setup_home(tmp_path)
    # a service refers to a directory that was never created (for example created lazily on first use)
    script.write_text(script.read_text() + f"\nmkdir -p {home}/lazy/created/later\n")
    assert run(home, manifest)["status"] == "ok"


def test_path_no_longer_referenced_is_forgotten(tmp_path):
    home, api, script, manifest = setup_home(tmp_path)
    run(home, manifest)
    plist = home / "Library" / "LaunchAgents" / "com.evolving-profile.api.plist"
    plist.unlink()
    api.rmdir()
    assert run(home, manifest)["status"] == "ok"
    assert json.loads(manifest.read_text())["paths"] == {}


def test_missing_manifest_or_launch_dir_is_not_an_error(tmp_path):
    home = tmp_path / "empty"
    home.mkdir()
    out = hw.check_protected_paths(plist_dir=home / "nope", manifest=home / "state" / "m.json", home=home)
    assert out["status"] == "ok"
