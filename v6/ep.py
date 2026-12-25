"""``ep``: everything after the installation.

    ep status            which parts answer
    ep doctor            the same, plus one real memory written, found and deleted, and every connection tried
    ep start | stop | restart
    ep backup            one backup now; the scheduler makes one every day
    ep connect | disconnect [claude codex claude-desktop cursor workbuddy antigravity]
"""
from __future__ import annotations

import importlib.util
import json
import sys
import urllib.error
import urllib.request
import uuid

from v6 import autostart, backup, host_connect, services
from v6.host_capture_check import untrusted_hooks


def call(method: str, address: str, body: dict | None = None, timeout: float = 120) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(address, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=timeout) as response:
        return json.loads(response.read() or b"{}")


def memory_round_trip(setup: dict) -> str:
    """Write, find and delete in a bank of its own: the user's memories are not touched."""
    base = f"{services.url(setup, 'api')}/v1/default/banks/ep-selftest-{uuid.uuid4().hex[:8]}"
    call("PUT", base, {})
    try:
        text = "体检用的一条记忆：周五下午三点在蓝色会议室评审发布计划。"
        call("POST", base + "/memories", {"items": [{"content": text}], "async": False}, 300)
        found = call("POST", base + "/memories/recall", {"query": "发布计划在哪里评审？"})
        if "蓝色会议室" not in json.dumps(found, ensure_ascii=False):
            raise RuntimeError("写进去的记忆没有查到")
    finally:
        call("DELETE", base)
    return "写入、查到、删除都正常"


def doctor(root) -> int:
    setup, problems = services.read_setup(root), 0

    def show(name: str, ok: bool, detail: str) -> None:
        nonlocal problems
        problems += not ok
        print(f"  {'通过  ' if ok else '没通过'} {name}：{detail}", flush=True)

    for name, ready in services.status(root)["services"].items():
        log = root / "logs" / f"{name}.log"
        show(name, ready, "在运行" if ready else f"没有应答，日志 {log}")
        for line in [] if ready else services.telling_lines(log):
            print(f"           {line}")
    try:
        show("记忆读写", True, memory_round_trip(setup))
    except (OSError, ValueError, RuntimeError) as error:
        detail = error.read().decode(errors="replace")[:300] if isinstance(error, urllib.error.HTTPError) else error
        model_failed = "Fact extraction failed" in str(detail)
        show("记忆读写", False, ("大模型没有回应或拒绝了请求。检查网页“记忆库配置”里的接口地址、密钥和余额；"
                              "对话仍在照常记录。原始报错：" if model_failed else "") + f"{type(error).__name__}: {detail}")
    # The probe that also runs every half hour: the real hooks with a made-up prompt, and the MCP server.
    spec = importlib.util.spec_from_file_location("ep_injection_probe", root / "bin" / "ep-injection-probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    config = probe.default_config(root, retrieval_interval_hours=0, python=str(services.python_of(root / "runtime")),
                                  timeout=90, mcp_timeout=90)
    config["workspace"].mkdir(exist_ok=True)
    for name, row in probe.run_checks(config).items():
        show(name, row["ok"], row["detail"])
    waiting = untrusted_hooks()
    if waiting:
        print(f"  要你做 codex：{len(waiting)} 个钩子还没有被信任，Codex 不会自动记录和送记忆。打开 Codex 输入 /hooks，把 EP 的几项设为信任")
    print("全部通过" if not problems else f"{problems} 项没通过。每一项的原因和处理办法：{root / 'AGENT-GUIDE.md'}")
    return 1 if problems else 0


def start(root) -> int:
    result = autostart.install_autostart(root / "runtime", root)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def stop(root) -> int:
    stopped = services.request_stop(root)
    print("已停止" if stopped else "没有全部停下")
    return 0 if stopped else 1


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    root = services.default_state_root()
    action, rest = (sys.argv[1:2] or ["help"])[0], sys.argv[2:]
    if action == "status":
        return services.main(["status", "--state-root", str(root)])
    if action == "doctor":
        return doctor(root)
    if action == "start":
        return start(root)
    if action == "stop":
        return stop(root)
    if action == "restart":
        return stop(root) or start(root)
    if action == "backup":
        return backup.main()
    if action in ("connect", "disconnect"):
        return host_connect.main([action, *rest, "--state-root", str(root)])
    print(__doc__)
    return 0 if action in ("help", "-h", "--help") else 2


if __name__ == "__main__":
    sys.exit(main())
