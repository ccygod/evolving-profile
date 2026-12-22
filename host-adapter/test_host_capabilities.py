"""config/host-capabilities.v1.json：结构、枚举、与宿主注册表和 host_identity 的一致性。"""
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CAPS = json.loads((ROOT / "config" / "host-capabilities.v1.json").read_text(encoding="utf-8"))
REGISTRY = json.loads((ROOT / "config" / "host-integrations.v1.json").read_text(encoding="utf-8"))
HOSTS = CAPS["hosts"]


def test_schema_and_unique_ids():
    assert CAPS["schema"] == "ep.host-capabilities.v1"
    ids = [h["id"] for h in HOSTS]
    assert len(ids) == len(set(ids))


def test_every_registry_profile_reference_exists():
    profile_ids = {p["id"] for p in REGISTRY["profiles"]}
    for host in HOSTS:
        ref = host.get("registry_profile")
        assert ref is None or ref in profile_ids, host["id"]


def test_every_in_use_registry_profile_is_covered():
    covered = {h.get("registry_profile") for h in HOSTS}
    for profile in REGISTRY["profiles"]:
        if profile["id"] in ("generic_mcp",):
            continue
        assert profile["id"] in covered, f"registry profile {profile['id']} has no capability row"


def test_enum_values_are_declared():
    enums = CAPS["enums"]
    for host in HOSTS:
        assert host["usage"] in enums["usage"], host["id"]
        assert host["integration"]["mode"] in enums["integration_mode"], host["id"]
        assert host["capabilities"]["user_input"] in enums["user_input"], host["id"]
        report = host["capabilities"]["model_id"]
        assert report in enums["model_report"], (host["id"], report)
        limit = host["limits"]["inline_context_chars"]
        assert limit["source"] in enums["limit_source"], host["id"]
        assert (limit["value"] is None) == (limit["source"] == "unknown"), host["id"]


def test_host_ids_are_the_labels_the_adapters_write():
    from lib.host_identity import KNOWN_HOSTS
    for host in HOSTS:
        if host["usage"] in ("in_use", "configured_idle"):
            assert host["id"] in KNOWN_HOSTS or host["id"] == "claude-desktop-chat", host["id"]


def test_inline_limits_agree_with_the_fit_module():
    """读路径限长用 lib/host_fit.DEFAULT_HOST_LIMITS；这里登记的 EP 预算必须与它一致，改一处漏另一处就会被发现。"""
    from lib.host_fit import CHARS, DEFAULT_HOST_LIMITS, DEFAULT_HOST_UNITS
    for host in HOSTS:
        assert host["limits"]["inline_context_chars"].get("unit", CHARS) == DEFAULT_HOST_UNITS.get(host["id"], CHARS), host["id"]
        budget = host["limits"]["inline_context_chars"].get("ep_budget")
        if host["id"] in DEFAULT_HOST_LIMITS:
            assert budget == DEFAULT_HOST_LIMITS[host["id"]], host["id"]
        else:
            assert budget is None, host["id"]


def test_delivery_override_keys_and_null_means_inherit():
    for host in HOSTS:
        override = host["delivery_override"]
        assert {"injection_mode", "annotate", "tier_hint"} <= set(override), host["id"]
        assert override["injection_mode"] in (None, "legacy", "annotate"), host["id"]


def test_hooks_carry_events_the_bridge_actually_registers():
    """Claude 桌面端的钩子事件要与 install_cli_hooks.build() 注册的一致。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("ich", ROOT / "claude-code" / "install_cli_hooks.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    registered = set(module.build("py", "bridge"))
    declared = {h["event"] for h in next(x for x in HOSTS if x["id"] == "claude-desktop")["integration"]["hooks"]}
    assert declared == registered


def test_retired_hosts_are_marked_not_covered_by_probes():
    retired = [h["id"] for h in HOSTS if h["usage"] == "retired"]
    assert retired == ["hermes"]
