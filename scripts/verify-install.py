#!/usr/bin/env python3
"""After scripts/install.py on a clean computer: does a new user really have a working EP? (Used by CI.)

ONLY for a computer or HOME that is thrown away afterwards: it puts made-up facts and a made-up conversation into the
memory bank. On a computer somebody uses, run ``ep doctor`` instead; that one leaves nothing behind.

    verify-install.py --throwaway [--removed]

Goes further than ``ep doctor``: a conversation goes in through the real Stop hook and comes out through the MCP
server, the console page and its scripts load, and settings that were there before are still there.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
from v6 import services  # noqa: E402

ROOT = Path.home() / ".evolving-profile"
FACT = "我家的猫叫团子，今年四岁，只吃三文鱼味的猫粮。"
CODE = uuid.uuid4().hex[:6]
SAID = f"阳台那盆薄荷每周三浇一次水，出差时请邻居老周帮忙，他家的门牌是 {CODE}。"  # only ever said in the conversation


def get(address: str) -> bytes:
    with urllib.request.urlopen(address, timeout=60) as response:
        return response.read()


def hook_commands() -> dict[str, str]:
    groups = json.loads((Path.home() / ".codex" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    return {event: group[0]["hooks"][0]["command"] for event, group in groups.items()}


def clean_env() -> dict[str, str]:
    """What a host program passes on: nothing of EP's."""
    return {k: v for k, v in os.environ.items() if not k.startswith(("EVOLVING_", "EP_", "PG", "HINDSIGHT", "PYTHON"))}


def conversation(folder: Path, session: str) -> Path:
    rows = [{"type": "session_meta", "payload": {"id": session, "cwd": str(Path.home()), "originator": "codex_cli_rs"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                  "content": [{"type": "input_text", "text": SAID}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                  "content": [{"type": "output_text", "text": "记住了，周三浇水。"}]}}]
    path = folder / f"rollout-{time.strftime('%Y-%m-%dT%H-%M-%S')}-{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    # ratchet: a made-up conversation, new file
    path.write_text("".join(json.dumps({"timestamp": stamp, **row}, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    return path


def capture() -> str:
    session = str(uuid.uuid4())
    transcript = conversation(Path.home() / ".codex" / "sessions" / time.strftime("%Y/%m/%d"), session)
    event = {"session_id": session, "turn_id": str(uuid.uuid4()), "transcript_path": str(transcript), "cwd": str(Path.home()),
             "hook_event_name": "Stop", "last_assistant_message": "记住了，周三浇水。", "stop_hook_active": False}
    done = subprocess.run(hook_commands()["Stop"], shell=True, input=json.dumps(event, ensure_ascii=False).encode(),
                          capture_output=True, timeout=120, env=clean_env())
    if done.returncode:
        raise RuntimeError(f"Stop hook: {done.stderr.decode(errors='replace')[-600:]}")
    queue = ROOT / "codex" / "state" / "retention-queue.json"
    if not queue.is_file() or CODE not in queue.read_text(encoding="utf-8"):
        raise RuntimeError("the conversation was not kept: " + done.stderr.decode(errors="replace")[-600:])
    # The scheduler stores a conversation once it has been quiet for ten minutes. Make it that old instead of waiting.
    settings = ROOT / "codex.json"
    before = settings.read_text(encoding="utf-8")
    # ratchet: checks a fresh installation, nothing else writes here
    settings.write_text(json.dumps({**json.loads(before), "retainTailMinAgeSeconds": 0, "shortTaskTailMinAgeSeconds": 0}), encoding="utf-8")
    try:
        found("帮忙浇薄荷的邻居门牌是多少？", CODE, 180)
    finally:
        settings.write_text(before, encoding="utf-8")
    return "kept, stored and found"


def post(address: str, body: dict) -> str:
    request = urllib.request.Request(address, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read().decode()


def memories() -> str:
    setup = services.read_setup(ROOT)
    return f"{services.url(setup, 'api')}/v1/default/banks/{setup['bank_id']}/memories"


def found(question: str, answer: str, seconds: float) -> None:
    limit = time.monotonic() + seconds
    while answer not in (text := post(memories() + "/recall", {"query": question})):
        if time.monotonic() > limit:
            raise RuntimeError(f"not found after {seconds:.0f} s: {text[:300]}")
        time.sleep(3)


def mcp_answer(command: list[str], env: dict[str, str]) -> str:
    requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "verify", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    done = subprocess.run(command, input="".join(json.dumps(r) + "\n" for r in requests).encode(), capture_output=True,
                          timeout=120, env={**clean_env(), **env})
    replies = {row.get("id"): row for row in map(json.loads, filter(None, done.stdout.decode().splitlines()))}
    tools = [tool["name"] for tool in replies[2]["result"]["tools"]]
    if "user_recall" not in tools:
        raise RuntimeError(f"user_recall is missing: {tools}")
    return f"{len(tools)} tools"


def claude_mcp() -> str:
    entry = json.loads((Path.home() / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]["evolving_profile_controller"]
    return mcp_answer([entry["command"], *entry["args"]], entry["env"])


def recall() -> str:
    post(memories(), {"items": [{"content": FACT}], "async": True})
    found("我的猫叫什么？", "团子", 120)
    return "stored by the worker and found"


def scheduled() -> str:
    """Every background job that has run by now did so without an error."""
    limit = time.monotonic() + 240
    while True:
        with sqlite3.connect(ROOT / "state" / "v6-scheduler.sqlite3") as db:
            rows = db.execute("SELECT name, CASE WHEN next_due_at=0 THEN 'never' ELSE last_status END, last_summary_json FROM job_state WHERE interval_seconds>0").fetchall()
        waiting = [name for name, status, _ in rows if status in ("never", "running")]
        if not waiting or time.monotonic() > limit:
            break
        time.sleep(5)
    failed = [(name, status, error) for name, status, error in rows if status in ("error", "failed", "partial")]
    if failed or waiting:
        raise RuntimeError(f"failed: {failed}; never finished: {waiting}")
    return f"{len(rows)} jobs"


def console() -> str:
    setup = services.read_setup(ROOT)
    page = get(services.url(setup, "console") + "/zh-CN").decode()
    script = re.search(r'/_next/static/[^"\\]+\.js', page)
    if not script or not get(services.url(setup, "console") + script.group()):
        raise RuntimeError("the page came without its scripts")
    banks = get(services.url(setup, "console") + "/api/banks").decode()
    if setup["bank_id"] not in banks:
        raise RuntimeError("the console does not show the bank: " + banks[:300])
    return "page, scripts and bank list"


def untouched() -> str:
    settings = json.loads((Path.home() / ".claude" / "settings.json").read_text(encoding="utf-8"))
    if settings.get("theme") != "dark" or "keep-me" not in (Path.home() / ".codex" / "config.toml").read_text(encoding="utf-8"):
        raise RuntimeError("settings that were there before are gone")
    return "earlier settings kept"


def removed() -> str:
    left = [str(path) for path in (Path.home() / ".claude.json", Path.home() / ".claude" / "settings.json",
                                   Path.home() / ".codex" / "config.toml", Path.home() / ".codex" / "hooks.json")
            if path.is_file() and "evolving" in path.read_text(encoding="utf-8")]
    if left or any(services.status(ROOT)["services"].values()):
        raise RuntimeError(f"still there: {left}, {services.status(ROOT)}")
    return "nothing left running or connected"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--throwaway", action="store_true", help="confirms that this HOME is only for testing")
    parser.add_argument("--removed", action="store_true", help="after --uninstall: is everything disconnected?")
    args = parser.parse_args()
    if not args.throwaway or (ROOT / "state" / "runtime-deploy.json").exists():
        print("没有运行：这个检查会往记忆库里写假内容，只能用在测试专用的电脑或家目录（加 --throwaway）。"
              "平时检查请用 ep doctor。", file=sys.stderr)
        return 2
    checks = [removed, untouched] if args.removed else [claude_mcp, recall, capture, console, untouched, scheduled]
    failed = 0
    for check in checks:
        try:
            print("ok    ", check.__name__, check(), flush=True)
        except Exception as error:  # noqa: BLE001  report every check, not only the first
            failed += 1
            print("FAILED", check.__name__, f"{type(error).__name__}: {error}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
