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
