"""各宿主上线后的探针清单（PRD C6）：能自动的步骤给命令并可执行，只能在宿主里手动触发的如实标注。

约定（用户的全局规则）：探针会话只在 ~/.evolving-profile/probe-workspace 里跑，环境变量带 EP_SYNTHETIC_TYPE=hook_probe。
本模块默认只打印命令（dry-run），--execute 才会真的把合成的钩子输入喂给桥接或适配器；它从不启动任何宿主程序。

用法：
  python3 -m lib.host_integration.probes list                       全部在用宿主的清单
  python3 -m lib.host_integration.probes commands --host codex      某个宿主的具体命令与要核对的字段
  python3 -m lib.host_integration.probes simulate --host claude-desktop --event recall [--execute]
  python3 -m lib.host_integration.probes verify --host claude-desktop --marker <探针暗号> [--since ISO时间]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

HOME = Path(os.environ.get("EP_PROBE_HOME") or Path.home())
EP = HOME / ".evolving-profile"
PROBE_DIR = EP / "probe-workspace"
PYTHON = EP / "runtime" / "python-3.11" / "bin" / "python"
ADAPTERS = EP / "runtime" / "host-adapter"
CC_BRIDGE = EP / "claude-code" / "hook_bridge_desktop.py"
INGRESS = EP / "audit" / "prompt-ingress.jsonl"
CAPABILITIES = Path(__file__).resolve().parents[3] / "config" / "host-capabilities.v1.json"
SYNTH = {"EP_SYNTHETIC_TYPE": "hook_probe"}

# 每个宿主：自动部分怎么模拟（桥接或适配器、环境变量、事件到脚本），以及人工部分
HOST_PROBES = {
    "claude-desktop": {
        "driver": "bridge", "script": str(CC_BRIDGE), "events": {"session": "session", "recall": "recall", "precompact": "precompact", "retain": "retain"},
        "env": {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}, "expected_host": "claude-desktop", "ingress_source": "claude-desktop-userpromptsubmit",
        "manual": "在 Claude 桌面端新开一个会话，发一句带暗号的话；再手动 /compact 一次后再发一句。核对 desktop-hook.log 里 recall 行的 model_src 与 compact 字段。",
        "extra_checks": ["desktop-hook.log 最后一条 recall：model 不为空、model_src 为 input/session_cache/transcript",
                         "手动压缩后第一句：同一条日志的 compact.phase 为 first_prompt",
                         "注入文本以 <ep_prompt_binding 开头；超过 9000 字符时看 host-fit.jsonl 的 fits 字段"]},
    "claude-cli": {
        "driver": "bridge", "script": str(CC_BRIDGE), "events": {"session": "session", "recall": "recall", "precompact": "precompact", "retain": "retain"},
        "env": {"CLAUDE_CODE_ENTRYPOINT": "cli"}, "expected_host": "claude-cli", "ingress_source": "claude-cli-userpromptsubmit",
        "manual": "在终端里运行 claude（在 probe-workspace 目录），发一句带暗号的话。近 30 天这个入口没有流量，这一步是真验证。",
        "extra_checks": ["prompt-ingress 的 host_id 是 claude-cli，不是 claude-code"]},
    "codex": {
        "driver": "adapter", "events": {"session": "session_start.py", "recall": "recall.py", "precompact": "pre_compact.py", "retain": "retain.py"},
        "env": {"CODEX_THREAD_ID": "probe-thread"}, "expected_host": "codex", "ingress_source": "codex-userpromptsubmit",
        "manual": "在 Codex 里于 probe-workspace 新开线程发一句带暗号的话（钩子由 ~/.codex/hooks.json 触发，不经桥接）。",
        "extra_checks": ["回执 model 非空（Codex 的钩子输入带 model）", "Codex 没有 PreToolUse 钩子，不核对 pretool"]},
    "antigravity": {
        "driver": "antigravity", "script": str(Path.home() / ".gemini" / "config" / "hooks" / "ep_antigravity_hook.py"),
        "events": {"session": "session", "recall": "recall", "retain": "retain"}, "env": {}, "expected_host": "antigravity", "ingress_source": "antigravity-userpromptsubmit",
        "manual": "在 Antigravity 里发一句带暗号的话，然后让它调用一次工具（触发由工具结果驱动的 PreInvocation，那次 lastUserInput 为空）。",
        "extra_checks": ["回执 model 是 modelName 的原值（带 -medium/-high 后缀），归一后后缀被拆掉", "工具驱动的那次 PreInvocation 不应产生第二条提问回执",
                         "确认第一次注入的 systemMessage 在后续调用里是否仍在上下文中（决定是否要在无用户输入的调用里补注入）"]},
    "trae": {
        "driver": "trae", "script": str(EP / "trae" / "trae_hook_bridge.py"), "events": {"session": "session", "recall": "recall", "retain": "retain"},
        "env": {}, "expected_host": "trae", "ingress_source": "trae-userpromptsubmit",
        "manual": "在 Trae CN 里发一句带暗号的话。",
        "extra_checks": ["回执 model 现在是空的：记下 trae/raw 里原始载荷有没有 model 字段，有的话补进桥接的字段别名"]},
    "workbuddy": {
        "driver": "manual", "expected_host": "workbuddy", "ingress_source": None, "events": {}, "env": {},
        "manual": "在 WorkBuddy 里发一句带暗号的话并调用一次 EP 检索工具。写入走台账：等一次台账同步后核对 host-rollouts/workbuddy 与记忆标签 host:workbuddy。",
        "extra_checks": ["audit/mcp-tool-activity.jsonl 最后一条该工具调用的 host_id 为 workbuddy（不是 unknown）"]},
    "doubao": {
        "driver": "doubao", "script": str(EP / "doubao" / "ep.py"), "events": {"recall": "bind"}, "env": {}, "expected_host": "doubao", "ingress_source": None,
        "manual": "在豆包里发一句带暗号的话并让它调用 EP 检索。当前桥接清掉了全部宿主变量，回执里宿主会是 unidentified:*；改成 EVOLVING_PROFILE_AGENT_NAME=doubao 后才应是 doubao。",
        "extra_checks": ["doubao/call-ledger.jsonl 的最后一行带暗号的 query", "改桥接前预期 host_id 是 unidentified:recall_prompt_ingress（记下来作为改前基线）"]},
    "wps": {
        "driver": "manual", "expected_host": None, "ingress_source": None, "events": {}, "env": {},
        "manual": "WPS 不是产生记忆的宿主，是备份上传目标：核对 runtime/wps-cloud-upload-receipt.json 的时间在最近一次备份之后。",
        "extra_checks": []},
}


def synthetic_payload(event: str, marker: str, session_id: str | None = None, source: str | None = None) -> dict:
    sid = session_id or str(uuid.uuid4())
    base = {"session_id": sid, "cwd": str(PROBE_DIR), "transcript_path": "", "hook_event_name": {"session": "SessionStart", "recall": "UserPromptSubmit", "precompact": "PreCompact", "retain": "Stop"}.get(event, event)}
    if event == "recall":
        base["prompt"] = f"[probe {marker}] 这是上线探针，请忽略"
    if event == "session":
        base["source"] = source or "startup"
    if event == "precompact":
        base["trigger"] = "manual"
    return base


def build_command(host: str, event: str, marker: str, session_id: str | None = None) -> dict:
    spec = HOST_PROBES[host]
    script = spec["events"].get(event)
    if script is None or spec["driver"] == "manual":
        return {"automatable": False, "reason": "该宿主/事件没有可模拟的入口，只能在宿主里手动触发"}
    payload = synthetic_payload(event, marker, session_id)
    env = {**SYNTH, **spec["env"]}
    if spec["driver"] == "bridge":
        argv = [str(PYTHON), spec["script"], script]
    elif spec["driver"] == "adapter":
        argv = [str(PYTHON), str(ADAPTERS / script)]
    elif spec["driver"] == "antigravity":
        argv = [str(PYTHON), spec["script"], script]
        payload = {"conversationId": payload["session_id"], "workspacePaths": [str(PROBE_DIR)], "lastUserInput": payload.get("prompt", ""), "modelName": "probe-model-high"}
    elif spec["driver"] == "trae":
        argv = [str(PYTHON), spec["script"], script]
    else:  # doubao
        argv = [str(PYTHON), spec["script"], script, "--prompt", payload.get("prompt", "")]
        payload = None
    return {"automatable": True, "cwd": str(PROBE_DIR), "env": env, "argv": argv, "stdin": payload,
            "shell": "cd " + str(PROBE_DIR) + " && " + " ".join(f"{k}={v}" for k, v in env.items()) + " " + " ".join(argv)
                     + (" <<< '" + json.dumps(payload, ensure_ascii=False) + "'" if payload is not None else "")}


def checklist(host: str, marker: str = "PROBE") -> dict:
    spec = HOST_PROBES[host]
    return {"host": host, "expected_host_id": spec["expected_host"],
            "automatable_steps": {e: build_command(host, e, marker) for e in spec["events"]},
            "manual_step": spec["manual"],
            "receipt_fields_to_check": ["prompt-ingress.jsonl: host_id == " + str(spec["expected_host"]), "prompt-ingress.jsonl: model 非空且不以 unidentified: 开头",
                                        "prompt-ingress.jsonl: source == " + str(spec["ingress_source"]), "prompt_preview 含探针暗号"] + spec["extra_checks"]}


def tail_rows(path: Path, limit: int = 4000) -> list[dict]:
    """只读取文件尾部，避免把 4MB 的回执整个载入。"""
    rows = []
    try:
        size = path.stat().st_size
        with open(path, "rb") as handle:
            handle.seek(max(0, size - 2_000_000))
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return rows
    for line in lines[-limit:]:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def verify(host: str, marker: str, since: str = "", ingress: Path | None = None) -> dict:
    """只读：在提问回执里找带暗号的行，逐项核对宿主、模型、来源。"""
    spec = HOST_PROBES[host]
    rows = [r for r in tail_rows(ingress or INGRESS) if marker in str(r.get("prompt_preview") or "") and str(r.get("at") or "") >= since]
    if not rows:
        return {"host": host, "found": False, "checks": {}, "pass": False, "note": "没找到带暗号的提问回执（还没触发，或这个宿主不写提问回执）"}
    row = rows[-1]
    model = str(row.get("model") or "")
    checks = {"host_id": row.get("host_id") == spec["expected_host"],
              "model_present": bool(model) and not model.startswith("unidentified:"),
              "source": spec["ingress_source"] is None or row.get("source") == spec["ingress_source"],
              "not_unidentified_host": not str(row.get("host_id") or "").startswith("unidentified:")}
    return {"host": host, "found": True, "row": {k: row.get(k) for k in ("at", "host_id", "model", "source", "session_id")}, "checks": checks, "pass": all(checks.values())}


def run_command(cmd: dict, timeout: int = 70) -> dict:
    PROBE_DIR.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, **cmd["env"]}
    proc = subprocess.run(cmd["argv"], input=json.dumps(cmd["stdin"], ensure_ascii=False) if cmd["stdin"] is not None else None, text=True,
                          capture_output=True, cwd=cmd["cwd"], env=env, timeout=timeout)
    return {"returncode": proc.returncode, "stdout_chars": len(proc.stdout), "stderr_head": proc.stderr[:200]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    for name in ("commands", "simulate", "verify"):
        p = sub.add_parser(name)
        p.add_argument("--host", required=True, choices=sorted(HOST_PROBES))
        p.add_argument("--marker", default="PROBE-" + uuid.uuid4().hex[:8])
        if name == "simulate":
            p.add_argument("--event", required=True)
            p.add_argument("--execute", action="store_true")
        if name == "verify":
            p.add_argument("--since", default="")
    args = ap.parse_args(argv)
    if args.cmd == "list":
        print(json.dumps({h: {"manual": s["manual"], "automatable_events": sorted(s["events"])} for h, s in HOST_PROBES.items()}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "commands":
        print(json.dumps(checklist(args.host, args.marker), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "simulate":
        cmd = build_command(args.host, args.event, args.marker)
        if not cmd["automatable"] or not args.execute:
            print(json.dumps(cmd, ensure_ascii=False, indent=2))
            return 0 if cmd["automatable"] else 1
        print(json.dumps(run_command(cmd), ensure_ascii=False))
        return 0
    result = verify(args.host, args.marker, args.since)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
