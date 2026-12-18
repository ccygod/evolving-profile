"""One malformed host profile must not fail discovery for every host."""
import copy
from pathlib import Path

from lib.host_integration.environment import discover_hosts, native_environment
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
