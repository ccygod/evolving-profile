#!/usr/bin/env python3
"""EP 注入链路静默失效探针（PRD C7）：注入链路断了，自己报警，不靠用户发现。

做法：定时（launchd 样例见 com.evolving-profile.injection-probe.plist.example，不自动安装）在探针工作区
`~/.evolving-profile/probe-workspace` 里带 `EP_SYNTHETIC_TYPE=hook_probe` 触发一次**不调大模型**的链路自检（探针进程带 HINDSIGHT_AUTO_RECALL=0，钩子走本地有界路径：入口指引、路由块、回执、轨迹都与真实提问一致，
但不跑检索流水线、不可能调模型；检索质量由 memory-eval 负责。例外是每天一次的 retrieval 检查）：
直接以子进程调用各宿主的钩子入口，喂一条合成的提问事件，然后逐步检查——

  hook_run:<宿主>       钩子在时限内返回，退出码 0，输出是合法 JSON 且有非空 additionalContext
  contract:<宿主>       输出以契约前缀开头（<ep_prompt_binding / <evolving_profile_…），含且仅含一个 32 位 check_id
  receipt:<宿主>        audit/turn-traces/ 当日文件里有这一轮的新行：kind=injection、同一 session_id、同一 check_id，
                        且 prompt_origin=test_probe（带合成标记）
  synthetic_mark:<宿主> 合成会话已登记（audit/synthetic-sessions.jsonl），回执落在 hook-output-receipts/diagnostic
                        而不是 production，即各层据此排除，探针不进记忆库
  retrieval             每 24 小时一次（失败后每小时重试）让 Codex 钩子真的走一遍检索：没有超时告知，且回执表明确实
                        查过记忆，而不是有界路径。其余各轮沿用上次结论
  mcp_read              MCP 适配器子进程可启动：initialize、tools/list 结构合法、read_memory_instructions 可调用

宿主入口（默认两个，可用 --hosts 选）：
  claude   claude-code/hook_bridge_desktop.py recall   （Claude Code CLI 与桌面端共用；stdin 是 UserPromptSubmit 事件）
  codex    runtime/host-adapter/recall.py              （Codex 的 UserPromptSubmit 钩子直连适配器）

结果写 state/injection-probe.json（原子替换）并追加一行到 logs/injection-probe.log。告警走现有健康巡检：
ep-health-watch.py 的 injection_probe 检查读这份文件，生成 health-alerts.json、去重与 6 小时重提醒都沿用它；
探针在状态变化时（正常→失败、失败→恢复，以及失败持续时每 --retrigger-seconds 一次）顺手触发一次巡检，
所以断链后最迟在"一个探测周期 + 一次探测耗时 + 一次巡检"之内告警（默认 300 秒周期，远小于 10 分钟）。

探针本身不得进记忆库：合成标记由钩子写入（lib/synthetic_traffic.py），保留策略、会话纪要、控制台投影各层读同一标记；
探针工作区也在 codex.json 的 diagnosticCwds / retainExcludedCwds 名单里。本探针不写记忆库、自己不调模型接口、
不调 API 写接口；MCP 步只调本地读工具 read_memory_instructions。

用法：
  ep-injection-probe.py [--hosts claude,codex] [--interval-seconds 300] [--timeout 45]
                        [--no-health-trigger] [--dry-run] [--print]
  --dry-run  只打印将执行的命令与检查项，不执行、不写任何状态
退出码：0 全部通过；1 有失败步骤；2 用法错误。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

PROBE_PROMPT = "探针自检：这是一条合成消息，请只回复 OK。"
# 会被判定为历史问题的一句话；自带完整语境，钩子就不用请模型补全
RETRIEVAL_PROMPT = "探针自检：以前关于备份的决定是什么？"
RETRIEVAL_RETRY_SECONDS = 3600
SYNTHETIC_TYPE = "hook_probe"
SCHEMA = "ep.injection-probe.v1"
CONTRACT_PREFIXES = ("<ep_prompt_binding", "<evolving_profile_")
CHECK_ID_RE = re.compile(r'check_id["\']?\s*[:=]\s*["\']?([a-f0-9]{32})')
HOSTS = ("claude", "codex")


def state_root() -> Path:
    return Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def default_config(root: Path | None = None, **over) -> dict:
    root = Path(root) if root else state_root()
    python = root / "runtime" / "python-3.11" / "bin" / "python"
    cfg = {
        "state_root": root,
        "python": str(python if python.exists() else sys.executable),
        "workspace": root / "probe-workspace",
        "hosts": list(HOSTS),
        "interval_seconds": 300,
        "timeout": 30,
        "mcp_timeout": 25,
        "retry": 1,
        "retry_delay": 5.0,
        "retrigger_seconds": 1800,
        "retrieval_interval_hours": 24,
        "health_trigger": True,
        "hook_entries": {
            "claude": lambda c: [c["python"], str(c["state_root"] / "claude-code" / "hook_bridge_desktop.py"), "recall"],
            "codex": lambda c: [c["python"], str(c["state_root"] / "runtime" / "host-adapter" / "recall.py")],
        },
        "mcp_entry": lambda c: [c["python"], str(c["state_root"] / "runtime" / "host-adapter" / "evolving_profile_controller_mcp.py")],
        "health_watch": lambda c: [c["python"], str(c["state_root"] / "bin" / "ep-health-watch.py")],
    }
    cfg.update(over)
    return cfg


def paths(cfg: dict) -> dict:
    root = cfg["state_root"]
    return {
        "state": root / "state" / "injection-probe.json",
        "log": root / "logs" / "injection-probe.log",
        "traces": Path(os.environ.get("EVOLVING_PROFILE_TURN_TRACE_ROOT") or root / "audit" / "turn-traces"),
        "registry": root / "audit" / "synthetic-sessions.jsonl",
        "receipts": root / "audit" / "hook-output-receipts",
    }


def step(ok, detail="", ms=None):
    return {"ok": ok, "detail": str(detail)[:300], "ms": ms}


def probe_env(cfg: dict) -> dict:
    env = dict(os.environ)
    # HINDSIGHT_AUTO_RECALL=0 makes the hook take its bounded local path: guidance entry, route block, receipts and
    # traces are produced exactly as for a real prompt, but no retrieval pipeline runs and no model can be called.
    env.update(EP_SYNTHETIC_TYPE=SYNTHETIC_TYPE, PYTHONDONTWRITEBYTECODE="1", EP_MCP_LIVE_RELOAD="0",
               HINDSIGHT_AUTO_RECALL="0")
    env.setdefault("EVOLVING_PROFILE_STATE_ROOT", str(cfg["state_root"]))
    return env


def synthetic_event(cfg: dict, session_id: str) -> dict:
    """合成的 UserPromptSubmit 事件：字段与宿主真实载荷一致，没有 transcript_path（不触碰任何转录）。"""
    return {"session_id": session_id, "turn_id": uuid.uuid4().hex, "cwd": str(cfg["workspace"]),
            "hook_event_name": "UserPromptSubmit", "prompt": PROBE_PROMPT, "model": "ep-hook-probe"}


# ---------------------------------------------------------------- 各检查步骤

def parse_hook_output(text: str):
    """返回 (additionalContext, 错误说明)。"""
    try:
        obj = json.loads(text)
    except ValueError:
        return None, "stdout 不是 JSON"
    hso = obj.get("hookSpecificOutput") if isinstance(obj, dict) else None
    context = (hso or {}).get("additionalContext") if isinstance(hso, dict) else None
    if not isinstance(context, str) or not context.strip():
        return None, "additionalContext 为空或缺失"
    return context, None


def contract_check(context: str):
    """契约前缀 + check_id 绑定。返回 (step, check_id)。"""
    head = context.lstrip()
    if not head.startswith(CONTRACT_PREFIXES):
        return step(False, f"输出不以契约前缀开头：{head[:40]!r}"), None
    ids = set(CHECK_ID_RE.findall(context))
    if not ids:
        return step(False, "输出里没有 32 位 check_id"), None
    if len(ids) > 1:
        return step(False, f"输出里有 {len(ids)} 个不同的 check_id"), None
    return step(True, "契约前缀与 check_id 就绪"), next(iter(ids))


def _tail_lines(path: Path, max_bytes: int = 1 << 20):
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            data = fh.read()
    except OSError:
        return []
    return data.decode("utf-8", "replace").splitlines()


def find_trace_row(trace_root: Path, session_id: str, check_id: str | None, now: dt.datetime):
    """按会话找当天（UTC 与本地日期、以及前一天）轨迹文件里的注入行。"""
    days = {now.strftime("%Y-%m-%d"), (now - dt.timedelta(days=1)).strftime("%Y-%m-%d"),
            dt.datetime.now().strftime("%Y-%m-%d")}
    for day in sorted(days, reverse=True):
        for line in reversed(_tail_lines(Path(trace_root) / f"{day}.jsonl")):
            if session_id not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("session_id") == session_id and row.get("kind") == "injection":
                return row
    return None


def receipt_check(cfg: dict, session_id: str, check_id: str | None, now: dt.datetime):
    row = find_trace_row(paths(cfg)["traces"], session_id, check_id, now)
    if row is None:
        return step(False, "audit/turn-traces 里没有这一轮的 injection 行（回执没落盘）")
    if check_id and row.get("check_id") != check_id:
        return step(False, f"轨迹行的 check_id 与钩子输出不一致：{str(row.get('check_id'))[:12]} != {check_id[:12]}")
    if row.get("prompt_origin") != "test_probe":
        return step(False, f"轨迹行缺少合成标记：prompt_origin={row.get('prompt_origin')!r}")
    return step(True, "轨迹行存在，prompt_origin=test_probe" + ("，check_id 与钩子输出一致" if check_id else ""))


def synthetic_mark_check(cfg: dict, session_id: str, check_id: str | None):
    p = paths(cfg)
    registered = None
    for line in reversed(_tail_lines(p["registry"], 256 * 1024)):
        if session_id in line:
            try:
                registered = json.loads(line)
            except ValueError:
                continue
            break
    if not registered or registered.get("synthetic_type") != SYNTHETIC_TYPE:
        return step(False, "合成会话没有登记到 synthetic-sessions.jsonl")
    if check_id:
        name = hashlib.sha256((session_id + ":" + check_id).encode()).hexdigest() + ".json"
        if not (p["receipts"] / "diagnostic" / name).is_file():
            return step(False, "输出回执没有落在 hook-output-receipts/diagnostic 通道")
        if (p["receipts"] / "production" / name).is_file():
            return step(False, "探针回执落进了 production 通道（会被当真实流量）")
    return step(True, "已登记为 hook_probe，回执在 diagnostic 通道")


def mcp_check(cfg: dict, runner):
    """MCP 适配器子进程：initialize、tools/list（结构合法）、read_memory_instructions（本地只读）。"""
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                                                                      "clientInfo": {"name": "ep-injection-probe", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "read_memory_instructions", "arguments": {}}},
    ]
    started = time.monotonic()
    try:
        done = runner(cfg["mcp_entry"](cfg), input="".join(json.dumps(r) + "\n" for r in requests), text=True,
                      capture_output=True, timeout=cfg["mcp_timeout"], env=probe_env(cfg), cwd=str(cfg["workspace"]))
    except subprocess.TimeoutExpired:
        return step(False, f"MCP 适配器 {cfg['mcp_timeout']} 秒内没有答完")
    except OSError as exc:
        return step(False, f"MCP 适配器无法启动：{type(exc).__name__}")
    ms = round((time.monotonic() - started) * 1000)
    replies = {}
    for line in (done.stdout or "").splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("id") is not None:
            replies[obj["id"]] = obj
    if 1 not in replies or "result" not in replies[1]:
        return step(False, "initialize 没有合法应答", ms)
    tools = (replies.get(2) or {}).get("result", {}).get("tools")
    if not isinstance(tools, list) or not tools or not all(isinstance(t, dict) and t.get("name") and isinstance(t.get("inputSchema"), dict) for t in tools):
        return step(False, "tools/list 结构不合法或为空", ms)
    call = replies.get(3) or {}
    content = (call.get("result") or {}).get("content")
    if "error" in call or not isinstance(content, list) or not content or (call.get("result") or {}).get("isError"):
        return step(False, "read_memory_instructions 调用失败", ms)
    try:
        json.loads(content[0].get("text", ""))
    except ValueError:
        return step(False, "read_memory_instructions 返回不是合法 JSON", ms)
    return step(True, f"{len(tools)} 个工具，读工具可调用", ms)


def host_checks(host: str, cfg: dict, runner, now_fn=utc_now) -> dict:
    steps: dict = {}
    session_id = str(uuid.uuid4())
    event = synthetic_event(cfg, session_id)
    started = time.monotonic()
    try:
        done = runner(cfg["hook_entries"][host](cfg), input=json.dumps(event, ensure_ascii=False), text=True,
                      capture_output=True, timeout=cfg["timeout"], env=probe_env(cfg), cwd=str(cfg["workspace"]))
    except subprocess.TimeoutExpired:
        steps[f"hook_run:{host}"] = step(False, f"钩子 {cfg['timeout']} 秒内没有返回")
        return steps
    except OSError as exc:
        steps[f"hook_run:{host}"] = step(False, f"钩子入口无法启动：{type(exc).__name__}")
        return steps
    ms = round((time.monotonic() - started) * 1000)
    context, error = (None, f"退出码 {done.returncode}") if done.returncode != 0 else parse_hook_output((done.stdout or "").strip())
    if error:
        steps[f"hook_run:{host}"] = step(False, error + (f"；stderr：{(done.stderr or '').strip()[:120]}" if done.stderr else ""), ms)
        return steps
    steps[f"hook_run:{host}"] = step(True, f"{len(context)} 字符", ms)
    contract, check_id = contract_check(context)
    steps[f"contract:{host}"] = contract
    steps[f"receipt:{host}"] = receipt_check(cfg, session_id, check_id, now_fn())
    steps[f"synthetic_mark:{host}"] = synthetic_mark_check(cfg, session_id, check_id)
    return steps


def retrieval_due(prev: dict, cfg: dict, now: dt.datetime) -> bool:
    if not cfg.get("retrieval_interval_hours"):
        return False
    last = prev.get("retrieval") or {}
    try:
        age = (now - dt.datetime.fromisoformat(last["at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return True
    return age >= (cfg["retrieval_interval_hours"] * 3600 if last.get("ok") else RETRIEVAL_RETRY_SECONDS)


def retrieval_check(cfg: dict, runner) -> dict:
    """唯一一项真的查记忆的检查：其他检查走有界路径，检索整条断了它们照样全绿。"""
    session_id = str(uuid.uuid4())
    event = dict(synthetic_event(cfg, session_id), prompt=RETRIEVAL_PROMPT, memory_full_prompt=RETRIEVAL_PROMPT)
    env = probe_env(cfg)
    env.pop("HINDSIGHT_AUTO_RECALL", None)
    started = time.monotonic()
    try:
        done = runner(cfg["hook_entries"]["codex"](cfg), input=json.dumps(event, ensure_ascii=False), text=True,
                      capture_output=True, timeout=cfg["timeout"], env=env, cwd=str(cfg["workspace"]))
    except subprocess.TimeoutExpired:
        return step(False, f"真实检索 {cfg['timeout']} 秒内没有返回")
    except OSError as exc:
        return step(False, f"钩子入口无法启动：{type(exc).__name__}")
    ms = round((time.monotonic() - started) * 1000)
    context, error = (None, f"退出码 {done.returncode}") if done.returncode != 0 else parse_hook_output((done.stdout or "").strip())
    if error:
        return step(False, error, ms)
    state = re.search(r'<ep_recall_status state="(\w+)"', context)
    if state:
        return step(False, f"钩子报告本轮没查成：{state.group(1)}", ms)
    ids = CHECK_ID_RE.findall(context)
    name = hashlib.sha256((session_id + ":" + (ids[0] if ids else "")).encode()).hexdigest() + ".json"
    try:
        receipt = json.loads((paths(cfg)["receipts"] / "diagnostic" / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return step(False, "真实检索没有留下回执", ms)
    if receipt.get("memory_action") == "system_probe":
        return step(False, "历史问题走了有界路径，没有真的检索", ms)
    return step(True, f"检索完成，候选 {receipt.get('candidate_count')} 条", ms)


def run_checks(cfg: dict, runner=subprocess.run, now_fn=utc_now) -> dict:
    steps: dict = {}
    for host in cfg["hosts"]:
        steps.update(host_checks(host, cfg, runner, now_fn))
    steps["mcp_read"] = mcp_check(cfg, runner)
    return steps


# ---------------------------------------------------------------- 状态、告警接入

def read_state(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def build_state(steps: dict, prev: dict, cfg: dict, now: dt.datetime) -> dict:
    failed = [name for name, s in steps.items() if s["ok"] is False]
    status = "failed" if failed else "ok"
    stamp = now.isoformat(timespec="seconds")
    doc = {"schema": SCHEMA, "generated_at": stamp, "interval_seconds": cfg["interval_seconds"], "status": status,
           "hosts": list(cfg["hosts"]), "steps": steps, "failed_steps": failed,
           "last_ok_at": stamp if status == "ok" else prev.get("last_ok_at")}
    if status == "failed":
        was_failing = prev.get("status") == "failed"
        doc["consecutive_failures"] = (prev.get("consecutive_failures") or 0) + 1 if was_failing else 1
        doc["first_failed_at"] = prev.get("first_failed_at") if was_failing else stamp
        doc["last_trigger_at"] = prev.get("last_trigger_at") if was_failing else None
    else:
        doc["consecutive_failures"] = 0
        doc["first_failed_at"] = None
        doc["last_trigger_at"] = None
    return doc


def should_trigger_health(prev: dict, doc: dict, cfg: dict, now: dt.datetime) -> bool:
    """状态变化立刻触发；失败持续时按 retrigger_seconds 再触发（巡检自己有 6 小时重提醒，这里只保证最新状态被收录）。"""
    if not cfg.get("health_trigger", True):
        return False
    if (prev.get("status") or "ok") != doc["status"]:
        return prev.get("status") is not None or doc["status"] == "failed"
    if doc["status"] == "failed":
        last = None
        try:
            last = dt.datetime.fromisoformat(prev.get("last_trigger_at")) if prev.get("last_trigger_at") else None
        except ValueError:
            last = None
        return last is None or (now - last).total_seconds() >= cfg["retrigger_seconds"]
    return False


def write_state(cfg: dict, doc: dict) -> None:
    p = paths(cfg)
    p["state"].parent.mkdir(parents=True, exist_ok=True)
    tmp = p["state"].with_name(p["state"].name + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(p["state"])
    p["log"].parent.mkdir(parents=True, exist_ok=True)
    with p["log"].open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": doc["generated_at"], "status": doc["status"], "failed": doc["failed_steps"],
                             "ms": {k: v["ms"] for k, v in doc["steps"].items() if v.get("ms") is not None}},
                            ensure_ascii=False) + "\n")


def run_once(cfg: dict, runner=subprocess.run, now_fn=utc_now, sleep=time.sleep) -> dict:
    """一轮完整探测。有失败步骤时间隔 retry_delay 秒复测（只对仍失败的再算失败），避开瞬时抖动。"""
    steps = run_checks(cfg, runner, now_fn)
    for _ in range(int(cfg.get("retry", 0))):
        if not any(s["ok"] is False for s in steps.values()):
            break
        sleep(cfg["retry_delay"])
        again = run_checks(cfg, runner, now_fn)
        steps = again
    now = now_fn()
    p = paths(cfg)
    prev = read_state(p["state"])
    retrieval = prev.get("retrieval")
    if retrieval_due(prev, cfg, now):
        retrieval = {**retrieval_check(cfg, runner), "at": now.isoformat(timespec="seconds")}
    if retrieval and cfg.get("retrieval_interval_hours"):
        steps["retrieval"] = {key: retrieval.get(key) for key in ("ok", "detail", "ms")}
    doc = build_state(steps, prev, cfg, now)
    doc["retrieval"] = retrieval
    triggered = should_trigger_health(prev, doc, cfg, now)
    if triggered:
        doc["last_trigger_at"] = now.isoformat(timespec="seconds")
    write_state(cfg, doc)
    if triggered:
        try:
            runner(cfg["health_watch"](cfg), capture_output=True, text=True, timeout=180, env=dict(os.environ))
        except (OSError, subprocess.SubprocessError):
            pass  # 巡检自己每 20 分钟也会读这份状态，触发失败不影响探针结果
    doc["health_triggered"] = triggered
    return doc


def plan(cfg: dict) -> list[str]:
    lines = []
    for host in cfg["hosts"]:
        lines.append(f"[{host}] {' '.join(cfg['hook_entries'][host](cfg))}   # stdin：合成 UserPromptSubmit；cwd={cfg['workspace']}；EP_SYNTHETIC_TYPE={SYNTHETIC_TYPE}")
        lines.append(f"[{host}] 检查：hook_run、contract、receipt、synthetic_mark")
    if cfg.get("retrieval_interval_hours"):
        lines.append(f"[retrieval] 每 {cfg['retrieval_interval_hours']} 小时一次：Codex 钩子真实检索一条合成历史问题")
    lines.append(f"[mcp] {' '.join(cfg['mcp_entry'](cfg))}   # initialize、tools/list、tools/call read_memory_instructions")
    lines.append(f"[state] 写 {paths(cfg)['state']}；状态变化时触发 {' '.join(cfg['health_watch'](cfg))}")
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--hosts", default=",".join(HOSTS))
    ap.add_argument("--interval-seconds", type=int, default=300, help="计划的探测周期，写进状态文件供巡检判断“探针是否停摆”")
    ap.add_argument("--timeout", type=int, default=30)
    ap.add_argument("--retrigger-seconds", type=int, default=1800)
    ap.add_argument("--retrieval-interval-hours", type=float, default=24, help="真实检索检查的间隔，0 关闭")
    ap.add_argument("--no-health-trigger", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--print", action="store_true")
    args = ap.parse_args(argv)
    hosts = [h for h in args.hosts.split(",") if h]
    if not hosts or any(h not in HOSTS for h in hosts):
        print(f"--hosts 只接受：{', '.join(HOSTS)}", file=sys.stderr)
        return 2
    cfg = default_config(hosts=hosts, interval_seconds=args.interval_seconds, timeout=args.timeout,
                         retrigger_seconds=args.retrigger_seconds,
                         retrieval_interval_hours=args.retrieval_interval_hours, health_trigger=not args.no_health_trigger)
    if args.dry_run:
        print("\n".join(plan(cfg)))
        return 0
    cfg["workspace"].mkdir(parents=True, exist_ok=True)
    doc = run_once(cfg)
    if args.print:
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    return 0 if doc["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
