"""One malformed host profile must not fail discovery for every host."""
import copy
from pathlib import Path

from lib.host_integration.environment import _search_roots, discover_hosts, native_environment
from lib.host_integration.registry import load_registry

REGISTRY = Path(__file__).resolve().parents[1] / "config" / "host-integrations.v1.json"


def test_registry_app_entries_are_objects():
    for profile in load_registry(REGISTRY)["profiles"]:
        for app in profile.get("apps", []):
            assert isinstance(app, dict) and isinstance(app.get("path"), str), profile["id"]


def test_discovery_survives_string_and_malformed_app_entries():
    registry = copy.deepcopy(load_registry(REGISTRY))
    registry["profiles"][0]["apps"] = ["/Applications/Example.app", 7, {"bundle_id": "x"}]
    report = discover_hosts(registry, {**native_environment(), "platform": "macos"})
    assert len(report["hosts"]) == len(registry["profiles"])


def test_search_roots_cover_user_level_installs_under_a_minimal_path(tmp_path):
    roots = _search_roots("macos", tmp_path, exec_path=["/usr/bin", "/bin"])
    assert roots[:2] == ["/usr/bin", "/bin"]
    assert str(tmp_path / ".npm-global/bin") in roots and "/opt/homebrew/bin" in roots
    assert len(roots) == len(set(roots))
    assert _search_roots("windows", tmp_path, exec_path=["C:/x"]) == ["C:/x"]


def test_symlinked_cli_is_detected_but_symlinked_config_is_not(tmp_path):
    bindir = tmp_path / ".npm-global/bin"; bindir.mkdir(parents=True)
    real = tmp_path / "pkg/cli.js"; real.parent.mkdir(); real.write_text("x")
    (bindir / "examplecli").symlink_to(real)
    (bindir / "dangling").symlink_to(tmp_path / "missing")
    cfg_real = tmp_path / "real.toml"; cfg_real.write_text("x")
    (tmp_path / ".example").mkdir(); (tmp_path / ".example/config.toml").symlink_to(cfg_real)
    profile = {**copy.deepcopy(load_registry(REGISTRY)["profiles"][0]), "id": "example", "apps": [],
               "executables": ["examplecli", "dangling"], "config": {"paths": {"macos": [".example/config.toml"]}}}
    env = {**native_environment(include_apps=False), "platform": "macos", "home": str(tmp_path),
           "search_roots": [str(bindir)]}
    host = discover_hosts({**load_registry(REGISTRY), "profiles": [profile]}, env, {"bypass_cache": True})["hosts"][0]
    found = host["installation"]["candidates"]
    assert [c["path"] for c in found] == [str(bindir / "examplecli")] and found[0]["via_symlink"] and found[0]["executed"] is False
    assert host["configuration"]["candidates"] == []
