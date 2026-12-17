"""MCP 适配器的写路径在调用时读 EVOLVING_PROFILE_STATE_ROOT：状态目录指到临时目录时，
处理一轮工具调用（含失败调用与过程记忆捕获）不在 HOME 下的 .evolving-profile 新增任何文件。

用伪造 HOME 代替对真实状态目录做快照：线上钩子同时在写真实目录，快照比对会有假失败。"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def snapshot(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) if root.exists() else []


def test_one_round_of_tool_calls_writes_only_under_state_root(tmp_path):
    home, state = tmp_path / "home", tmp_path / "state"
    home.mkdir(); state.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("EVOLVING_PROFILE_", "HINDSIGHT_", "EP_"))}
    env.update({
        "HOME": str(home), "EVOLVING_PROFILE_STATE_ROOT": str(state), "EP_SYNTHETIC_TYPE": "hook_probe",
        "EP_MCP_LIVE_RELOAD": "0", "PYTHONPATH": ":".join(str(ROOT / p) for p in ("host-adapter", "guidance")),
        "EVOLVING_PROFILE_GUIDANCE_SRC": str(ROOT / "guidance"),
        # 不连任何服务：上游地址指到一个不监听的端口，失败照常走失败记账路径
        "EVOLVING_PROFILE_STATUS_API_URL": "http://127.0.0.1:9", "EVOLVING_PROFILE_SOURCE_API_URL": "http://127.0.0.1:9",
        "EVOLVING_PROFILE_PROCESS_TRAJECTORY_ASYNC": "1",
    })
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "probe"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "memory_check", "arguments": {
            "full_prompt": "虚构：上周的周报发了吗", "check_id": "probe-check-1"}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "update_task_state", "arguments": {
            "session_id": "33333333-3333-3333-3333-333333333333", "objective": "虚构任务"}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "read_source", "arguments": {
            "memory_id": "44444444-4444-4444-4444-444444444444"}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "no_such_tool", "arguments": {"bogus": 1}}},
    ]
    completed = subprocess.run([sys.executable, str(HERE / "evolving_profile_controller_mcp.py")],
                               input="\n".join(json.dumps(r) for r in requests) + "\n", text=True,
                               capture_output=True, env=env, timeout=90, cwd=str(tmp_path))
    rows = [json.loads(line) for line in completed.stdout.splitlines() if line.strip().startswith("{")]
    assert {r.get("id") for r in rows} >= {1, 2, 3, 4, 5}, completed.stderr[-2000:]
    assert snapshot(home) == [], snapshot(home)  # 伪造 HOME 下没有新增任何文件
    written = snapshot(state)
    assert any(name == "audit/mcp-tool-activity.jsonl" for name in written), written
    assert any(name.startswith("task-state/") for name in written), written
    # 过程记忆捕获在回复之后执行，也落在新状态目录
    assert any(name.startswith("process-memory/") for name in written), written


def test_adapter_has_no_hardcoded_state_write_paths():
    import re
    text = (HERE / "evolving_profile_controller_mcp.py").read_text(encoding="utf-8")
    pattern = re.compile(r"Path\.home\(\)\s*/\s*['\"]\.evolving-profile/(audit|task-state|process-memory|memory-os|guidance-v1/instruction)")
    assert not pattern.search(text)
