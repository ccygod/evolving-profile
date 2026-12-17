import json
from pathlib import Path

import pytest

from lib.host_integration import probes

CAPS = json.loads(probes.CAPABILITIES.read_text(encoding="utf-8"))


def test_every_live_host_has_a_probe_entry():
    for host in CAPS["hosts"]:
        if host["usage"] in ("in_use", "configured_idle"):
            key = "claude-desktop" if host["id"] == "claude-desktop-chat" else host["id"]
            if host["id"] in ("claude-code", "claude-desktop-chat"):
                continue          # 入口名泛化 / 只有 MCP，没有钩子可探
            assert key in probes.HOST_PROBES, host["id"]


def test_expected_host_ids_are_canonical_labels():
    from lib.host_identity import KNOWN_HOSTS
    for host, spec in probes.HOST_PROBES.items():
        assert spec["expected_host"] is None or spec["expected_host"] in KNOWN_HOSTS, host


def test_commands_run_in_probe_workspace_with_synthetic_marker():
    for host, spec in probes.HOST_PROBES.items():
        for event in spec["events"]:
            cmd = probes.build_command(host, event, "M1")
            if not cmd["automatable"]:
                continue
            assert cmd["cwd"].endswith("probe-workspace")
            assert cmd["env"]["EP_SYNTHETIC_TYPE"] == "hook_probe"
            assert "probe-workspace" in cmd["shell"] and "EP_SYNTHETIC_TYPE=hook_probe" in cmd["shell"]


def test_manual_only_hosts_say_so():
    for host in ("workbuddy", "wps"):
        assert probes.build_command(host, "recall", "M")["automatable"] is False
        assert probes.checklist(host)["manual_step"]


def test_claude_bridge_probe_carries_entrypoint_and_prompt_marker():
    cmd = probes.build_command("claude-cli", "recall", "ZZ9")
    assert cmd["env"]["CLAUDE_CODE_ENTRYPOINT"] == "cli"
    assert "ZZ9" in cmd["stdin"]["prompt"] and cmd["stdin"]["hook_event_name"] == "UserPromptSubmit"
    assert probes.build_command("claude-desktop", "session", "M")["stdin"]["source"] == "startup"


def test_antigravity_probe_uses_the_host_payload_shape():
    stdin = probes.build_command("antigravity", "recall", "AG1")["stdin"]
    assert "AG1" in stdin["lastUserInput"] and stdin["conversationId"] and stdin["modelName"]


def test_dry_run_never_spawns(monkeypatch, capsys):
    def boom(*a, **k):
        raise AssertionError("must not spawn")
    monkeypatch.setattr(probes.subprocess, "run", boom)
    assert probes.main(["simulate", "--host", "codex", "--event", "recall"]) == 0
    assert "EP_SYNTHETIC_TYPE" in capsys.readouterr().out
    assert probes.main(["simulate", "--host", "wps", "--event", "recall"]) == 1


def test_verify_reads_receipts_and_checks_fields(tmp_path):
    ingress = tmp_path / "prompt-ingress.jsonl"
    rows = [{"at": "2026-12-17T01:00:00+00:00", "host_id": "claude-desktop", "model": None, "source": "claude-desktop-userpromptsubmit", "prompt_preview": "[probe K1] x"},
            {"at": "2026-12-17T01:01:00+00:00", "host_id": "claude-desktop", "model": "claude-opus-5-5", "source": "claude-desktop-userpromptsubmit", "prompt_preview": "[probe K2] x"},
            {"at": "2026-12-17T01:02:00+00:00", "host_id": "unidentified:recall", "model": "unidentified:recall", "source": "x", "prompt_preview": "[probe K3] x"}]
    ingress.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    assert probes.verify("claude-desktop", "K1", ingress=ingress)["checks"]["model_present"] is False
    ok = probes.verify("claude-desktop", "K2", ingress=ingress)
    assert ok["pass"] is True
    bad = probes.verify("claude-desktop", "K3", ingress=ingress)
    assert bad["pass"] is False and bad["checks"]["not_unidentified_host"] is False
    assert probes.verify("claude-desktop", "NOPE", ingress=ingress)["found"] is False
    assert probes.verify("claude-desktop", "K2", since="2026-12-18", ingress=ingress)["found"] is False
