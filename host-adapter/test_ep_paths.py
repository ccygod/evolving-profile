"""EVOLVING_PROFILE_STATE_ROOT 在调用时生效：钩子流程只写新状态目录，真实（此处为伪造的）HOME 下不得出现 .evolving-profile 文件。"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import ep_paths  # noqa: E402


def snapshot(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) if root.exists() else []


def test_state_and_audit_root_read_env_at_call_time(monkeypatch, tmp_path):
    monkeypatch.delenv("EVOLVING_PROFILE_STATE_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    assert ep_paths.state_root() == tmp_path / "h" / ".evolving-profile"
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path / "s"))
    assert ep_paths.state_root() == tmp_path / "s"  # 导入之后才设置也生效
    assert ep_paths.audit_root() == tmp_path / "s" / "audit"


def test_config_paths_resolve(monkeypatch, tmp_path):
    monkeypatch.delenv("EVOLVING_PROFILE_STATE_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    assert ep_paths.resolve("~/.evolving-profile/audit/x") == tmp_path / "h" / ".evolving-profile/audit/x"
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path / "s"))
    assert ep_paths.resolve("~/.evolving-profile/audit/x") == tmp_path / "s/audit/x"
    # 配置里显式给的绝对路径仍以配置为准
    assert ep_paths.resolve(str(tmp_path / "explicit/x")) == tmp_path / "explicit/x"


def run_hook(script, payload, env):
    return subprocess.run([sys.executable, str(HERE / script)], input=json.dumps(payload), text=True, capture_output=True,
                          env=env, timeout=60, cwd=str(HERE))


@pytest.mark.parametrize("script,payload_extra", [
    ("recall.py", {"hook_event_name": "UserPromptSubmit", "prompt": "帮我看看虚构项目的合同金额是多少"}),
    ("session_start.py", {"hook_event_name": "SessionStart", "source": "resume"}),
])
def test_hook_flow_writes_only_to_state_root(tmp_path, script, payload_extra):
    home, state = tmp_path / "home", tmp_path / "state"
    home.mkdir(); state.mkdir()
    env = {**os.environ, "HOME": str(home), "EVOLVING_PROFILE_STATE_ROOT": str(state), "EP_SYNTHETIC_TYPE": "hook_probe"}
    before_home = snapshot(home)
    run_hook(script, {"session_id": "22222222-2222-2222-2222-222222222222", "cwd": str(tmp_path), "turn_id": "t1", **payload_extra}, env)
    assert snapshot(home) == before_home == []  # 伪造的 HOME 下没有新增任何文件
    if script == "recall.py":
        assert any(name.startswith("audit/") for name in snapshot(state))  # 审计确实写到了新目录


def test_no_hardcoded_audit_paths_left_in_scope():
    """范围内文件不再用 Path.home() 拼审计目录（配置默认值字符串由 ep_paths.resolve 处理）。"""
    pattern = re.compile(r"Path\.home\(\)\s*/\s*['\"]\.evolving-profile[^'\"]*audit")
    files = [HERE / n for n in ("recall.py", "guidance_entry.py", "host_receipt_projection.py", "session_start.py", "evidence_workspace.py")]
    files += [HERE / "lib" / n for n in ("jev_judge.py", "raw_session_evidence.py", "session_context_index.py", "journal_audit.py")]
    for f in files:
        assert not pattern.search(f.read_text(encoding="utf-8")), f.name
