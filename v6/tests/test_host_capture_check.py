"""Host capture check: detects dropped Codex hook trust, a missing EP MCP server and uncaptured sessions."""

import json
import os
import time
from pathlib import Path

from v6.host_capture_check import check_codex

SID_OK = "01a00000-0000-7000-8000-000000000001"
SID_MISSING = "01a00000-0000-7000-8000-000000000002"
SID_DIAG = "01a00000-0000-7000-8000-000000000003"


def _setup(tmp: Path, *, trusted: bool, mcp: bool) -> tuple[Path, Path]:
    codex, state = tmp / "codex", tmp / "state"
    codex.mkdir()
    (state / "codex/state").mkdir(parents=True)
    hooks = codex / "hooks.json"
    hooks.write_text(json.dumps({"hooks": {
        "Stop": [{"hooks": [{"type": "command", "command": "python /x/host-adapter/retain.py"}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python /x/host-adapter/recall.py"}]}],
    }}))
    toml = 'model = "m"\n'
    if trusted:
        for event in ("stop", "user_prompt_submit"):
            toml += f'\n[hooks.state."{hooks}:{event}:0:0"]\ntrusted_hash = "sha256:00"\n'
    if mcp:
        toml += '\n[mcp_servers.evolving_profile_controller]\ncommand = "python"\n'
    (codex / "config.toml").write_text(toml)
    (state / "codex.json").write_text(json.dumps({"diagnosticCwds": ["/probe"]}))
    (state / "codex/state/retention-queue.json").write_text(json.dumps(
        {"sessions": {f"bank::/p::{SID_OK}": {}}, "items": []}))
    day = codex / "sessions/2030/01/01"
    day.mkdir(parents=True)
    old = time.time() - 7200
    for sid, cwd in ((SID_OK, "/p"), (SID_MISSING, "/work"), (SID_DIAG, "/probe/sub")):
        f = day / f"rollout-2030-01-01T00-00-00-{sid}.jsonl"
        f.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": cwd}}) + "\n")
        os.utime(f, (old, old))
    return codex, state


def test_healthy_wiring_only_reports_the_uncaptured_session(tmp_path):
    codex, state = _setup(tmp_path, trusted=True, mcp=True)
    out = check_codex(codex, state)
    assert out["status"] == "attention"
    assert set(out["findings"]) == {"uncaptured_sessions"}
    assert out["findings"]["uncaptured_sessions"]["count"] == 1
    assert out["findings"]["uncaptured_sessions"]["newest"]["session_id"] == SID_MISSING


def test_rewritten_config_without_trust_and_mcp_is_flagged(tmp_path):
    codex, state = _setup(tmp_path, trusted=False, mcp=False)
    out = check_codex(codex, state)
    assert out["findings"]["untrusted_hooks"] == ["stop", "user_prompt_submit"]
    assert out["findings"]["mcp_missing"] == "evolving_profile_controller"


def test_all_captured_is_ok_and_no_codex_is_skipped(tmp_path):
    codex, state = _setup(tmp_path, trusted=True, mcp=True)
    queue = state / "codex/state/retention-queue.json"
    queue.write_text(json.dumps({"sessions": {}, "items": [{"session_id": SID_OK}, {"session_id": SID_MISSING}]}))
    assert check_codex(codex, state)["status"] == "ok"
    assert check_codex(tmp_path / "nope", state)["status"] == "skipped"


def test_active_sessions_are_not_reported(tmp_path):
    codex, state = _setup(tmp_path, trusted=True, mcp=True)
    for f in (codex / "sessions").rglob("*.jsonl"):
        os.utime(f, None)
    assert check_codex(codex, state)["status"] == "ok"
