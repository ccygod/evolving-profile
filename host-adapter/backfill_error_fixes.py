"""Replay past agent sessions of every host through lib.error_fix to seed the error -> fix ledger.

Whether a command failed is read by lib/tool_outcome.py, the same reader the event ledger uses; a result without a verdict
(unknown, still running, interrupted, rejected) is neither a mistake nor a fix and is left out.

Usage: python backfill_error_fixes.py [--hosts claude,antigravity,workbuddy,doubao,codex] [--since-days 90] [--dry-run]

Each reader turns a host's native transcript into Claude-hook-shaped inputs (shell tools become
``Bash``, file edits become ``Edit``), so one pairing rule serves every host:

* claude       ~/.claude/projects/*/*.jsonl              tool_use / tool_result(is_error)
* antigravity  ~/.gemini/antigravity/brain/*/.../transcript.jsonl  PLANNER_RESPONSE.tool_calls, then one
               GENERIC step per call in order
* workbuddy    ~/.workbuddy/projects/*/*.jsonl            function_call / function_call_result
* doubao       .../agent_mode/workspace/.sessions/*/agents/*/system/trajectory.jsonl  tool_calls / role=tool;
               (no timestamps: file mtime anchors a 1-second-per-step clock)
* codex        ~/.codex/sessions/**/rollout-*.jsonl[.zst]  exec_command; code-mode ``exec`` when it ran one
               command, judged by the CLI's own record of that command
Trae is not replayed: its hook records keep no tool output.

Pending state goes to a throwaway directory; only finished pairs are persisted
(to EP_ERROR_FIX_ROOT, default ~/.evolving-profile/process-memory).
"""
from __future__ import annotations

import argparse
import glob
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import tool_outcome as outcome  # noqa: E402

HOME = Path.home()
ZSTD = next((p for p in ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd", "/usr/bin/zstd") if os.path.exists(p)), "zstd")


def _ts(value) -> float:
    if isinstance(value, (int, float)):
        return value / 1000 if value > 1e11 else float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _json(value):
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _lines(path: str):
    try:
        if path.endswith(".zst"):
            data = subprocess.run([ZSTD, "-dc", path], capture_output=True, check=True).stdout
        else:
            data = Path(path).read_bytes()
    except (OSError, subprocess.CalledProcessError):
        return
    for line in data.decode("utf-8", "replace").splitlines():
        row = _json(line)
        if isinstance(row, dict):
            yield row


def _records(path: str):
    """The Codex adapter's view of a rollout: which recorded commands belong to which call (events/ is beside us or in
    the state directory)."""
    here = Path(__file__).resolve().parent
    for events in (here.parent / "events", here.parents[1] / "events", HOME / ".evolving-profile" / "events"):
        if (events / "adapters" / "codex.py").is_file():
            if str(events) not in sys.path:
                sys.path.append(str(events))
            codex = importlib.import_module("adapters.codex")
            return codex._Records(codex._lines(path))
    raise ImportError("events/adapters/codex.py is not installed")


def _result(failed: bool, text: str) -> dict:
    return {"is_error": True, "error": text[:4000]} if failed else {"stdout": text[:2000]}


def _shell(session, host, cwd, command, failed, text):
    return {"session_id": f"{host}:{session}", "host_id": host, "cwd": cwd or "", "tool_name": "Bash",
            "tool_input": {"command": command}, "tool_response": _result(failed, text)}


def _edit(session, host, path):
    return {"session_id": f"{host}:{session}", "host_id": host, "tool_name": "Edit",
            "tool_input": {"file_path": path}, "tool_response": {"success": True}}


# ---------------------------------------------------------------- readers: yield (timestamp, hook_input)

def read_claude(since: float):
    for path in glob.glob(str(HOME / ".claude/projects/*/*.jsonl")):
        if os.stat(path).st_mtime < since:
            continue
        calls = {}
        for row in _lines(path):
            if row.get("isSidechain"):
                continue
            content = (row.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use":
                    calls[part.get("id")] = (part.get("name"), part.get("input") or {})
                elif part.get("type") == "tool_result" and part.get("tool_use_id") in calls:
                    name, tool_input = calls.pop(part["tool_use_id"])
                    content_value = part.get("content")
                    text = ("\n".join(str(c.get("text") or "") for c in content_value if isinstance(c, dict))
                            if isinstance(content_value, list) else str(content_value or ""))
                    found = outcome.claude(bool(part.get("is_error")), text)
                    if found.ok is None:
                        continue
                    yield _ts(row.get("timestamp")), {
                        "session_id": f"claude:{row.get('sessionId') or Path(path).stem}", "host_id": "claude-code",
                        "cwd": row.get("cwd") or "", "tool_name": name, "tool_input": tool_input,
                        "tool_response": _result(not found.ok, text)}


def read_antigravity(since: float):
    for path in glob.glob(str(HOME / ".gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl")):
        if os.stat(path).st_mtime < since:
            continue
        session = Path(path).parents[2].name
        rows = list(_lines(path))
        if not any(r.get("type") == "USER_INPUT" for r in rows):
            continue  # subagent run
        i = 0
        while i < len(rows):
            row = rows[i]
            calls = row.get("tool_calls") if row.get("type") == "PLANNER_RESPONSE" else None
            if not calls:
                i += 1
                continue
            j = i + 1
            outputs = []
            while j < len(rows) and rows[j].get("type") == "GENERIC":
                outputs.append(rows[j])
                j += 1
            for call, output in zip(calls, outputs):
                args = {k: (_json(v) if isinstance(v, str) and v[:1] in '"{[' else v)
                        for k, v in (call.get("args") or {}).items()}
                at = _ts(output.get("created_at"))
                found = outcome.antigravity(output.get("status"), call.get("name"), str(output.get("content") or ""))
                if call.get("name") == "run_command":
                    if found.ok is None:
                        continue  # still running in the background: no verdict
                    yield at, _shell(session, "antigravity", args.get("Cwd") or "", str(args.get("CommandLine") or ""),
                                     not found.ok, found.text)
                elif found.ok and call.get("name") in {"edit_file", "write_file", "multi_edit_file"}:
                    target = args.get("Path") or args.get("TargetFile") or args.get("AbsolutePath")
                    if target:
                        yield at, _edit(session, "antigravity", str(target))
            i = j


def read_workbuddy(since: float):
    for path in glob.glob(str(HOME / ".workbuddy/projects/*/*.jsonl")):
        if os.stat(path).st_mtime < since:
            continue
        session = Path(path).stem
        calls = {}
        for row in _lines(path):
            kind = row.get("type")
            if kind == "function_call":
                calls[row.get("callId")] = (row.get("name"), _json(row.get("arguments")) or {})
            elif kind == "function_call_result" and row.get("callId") in calls:
                name, args = calls.pop(row["callId"])
                found = outcome.workbuddy(row)
                at = _ts(row.get("timestamp"))
                if name == "Bash":
                    if found.ok is not None:
                        yield at, _shell(session, "workbuddy", "", str(args.get("command") or ""), not found.ok, found.text)
                elif found.ok and name in {"Edit", "Write", "MultiEdit"} and args.get("file_path"):
                    yield at, _edit(session, "workbuddy", str(args["file_path"]))


def read_doubao(since: float):
    pattern = str(HOME / "Library/Application Support/Doubao*/Default/.doubao*/agent_mode/workspace/.sessions/*/agents/*/system/trajectory.jsonl")
    for path in glob.glob(pattern):
        mtime = os.stat(path).st_mtime
        if mtime < since:
            continue
        rows = list(_lines(path))
        session = Path(path).parents[3].name
        calls = {}
        clock = mtime - len(rows)  # no per-row time: one second per step, ending at the file's mtime
        for index, row in enumerate(rows):
            at = clock + index
            for call in row.get("tool_calls") or []:
                function = call.get("function") or {}
                calls[call.get("id")] = (function.get("name"), _json(function.get("arguments")) or {})
            if row.get("role") != "tool" or row.get("tool_call_id") not in calls:
                continue
            name, args = calls.pop(row["tool_call_id"])
            found = outcome.doubao(name, str(row.get("content") or ""), str(args.get("command") or ""))
            if name == "Bash":
                if found.ok is not None:
                    yield at, _shell(session, "doubao", "", str(args.get("command") or ""), not found.ok, found.text)
            elif found.ok and name in {"Edit", "Write", "MultiEdit"} and args.get("file_path"):
                yield at, _edit(session, "doubao", str(args["file_path"]))


_CX_FAILED_OUTPUT = re.compile(r'\\?"exit_code\\?":\s*([1-9]\d*)[^{}]*?\\?"output\\?":\s*\\?"((?:[^"\\]|\\.)*?)\\?"\s*[,}]')
_CX_INNER_CMD =re.compile(r'exec_command\(\{\s*cmd\s*:\s*"((?:[^"\\]|\\.)*)"', re.S)


def _codex_output_text(output) -> str:
    if isinstance(output, list):
        return "\n".join(str(item.get("text") or "") for item in output if isinstance(item, dict))
    if isinstance(output, dict):
        return str(output.get("content") or output.get("output") or json.dumps(output, ensure_ascii=False))
    return str(output or "")


def read_codex(since: float):
    paths = [p for p in glob.glob(str(HOME / ".codex/sessions/**/rollout-*"), recursive=True)
             if p.endswith((".jsonl", ".zst")) and os.stat(p).st_mtime >= since]
    for path in paths:
        session = re.sub(r"\.jsonl(\.zst)?$", "", Path(path).name)[-36:]
        calls, cwd, records = {}, "", _records(path)
        for row in _lines(path):
            payload = row.get("payload") or {}
            if row.get("type") == "turn_context":
                cwd = payload.get("cwd") or cwd
            kind = payload.get("type")
            if kind in {"function_call", "custom_tool_call"}:
                calls[payload.get("call_id")] = payload
                continue
            if kind not in {"function_call_output", "custom_tool_call_output"} or payload.get("call_id") not in calls:
                continue
            call = calls.pop(payload["call_id"])
            name = call.get("name")
            text = _codex_output_text(payload.get("output"))
            found = records.result(payload["call_id"], payload.get("output"))
            at = _ts(row.get("timestamp"))
            if name in {"exec_command", "shell", "local_shell"}:
                args = _json(call.get("arguments")) or {}
                command = args.get("cmd") or args.get("command") or ""
                if isinstance(command, list):
                    command = " ".join(map(str, command))
                if found.ok is not None:
                    yield at, _shell(session, "codex", args.get("workdir") or cwd, str(command), not found.ok, text)
            elif name == "exec":
                source = str(call.get("input") or call.get("arguments") or "")
                if "write_stdin" in source and "exec_command" not in source:
                    continue  # polling a running process: neither a mistake nor a fix
                if source.count("exec_command(") != 1 or "*** Begin Patch" in source:
                    continue  # several commands share one output: the error cannot be tied to one of them
                inner =_CX_INNER_CMD.search(source)
                command = (_json(f'"{inner.group(1)}"') or inner.group(1)) if inner else source
                # Code mode prints the inner tool's JSON; the error lives in its "output" field.
                inner_outputs = [(_json(f'"{body}"') or body) for code, body in _CX_FAILED_OUTPUT.findall(text)]
                if inner_outputs:
                    text = "\n".join(str(o) for o in inner_outputs)
                elif found.ok is False:
                    text = found.text
                if found.ok is not None:
                    yield at, _shell(session, "codex", cwd, str(command), not found.ok, text)
            elif name == "apply_patch":
                for target in re.findall(r"\*\*\* (?:Update|Add) File: (\S+)", str(call.get("input") or "")):
                    yield at, _edit(session, "codex", target)


READERS = {"claude": read_claude, "antigravity": read_antigravity, "workbuddy": read_workbuddy,
           "doubao": read_doubao, "codex": read_codex}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hosts", default=",".join(READERS))
    parser.add_argument("--since-days", type=float, default=90)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--samples", type=int, default=6)
    args = parser.parse_args()
    os.environ["HINDSIGHT_MIDTASK_STATE_DIR"] = tempfile.mkdtemp(prefix="ep-errorfix-backfill-")
    from lib import error_fix

    since = time.time() - args.since_days * 86400
    persist = error_fix.persist
    if args.dry_run:
        error_fix.persist = lambda pair: None
    report = {}
    try:
        for host in [h.strip() for h in args.hosts.split(",") if h.strip()]:
            events = sorted((item for item in READERS[host](since) if item[0] >= since), key=lambda item: item[0])
            shell = failures = 0
            pairs = []
            for at, hook_input in events:
                shell += hook_input.get("tool_name") == "Bash"
                out = error_fix.observe(hook_input, now=at)
                failures += bool(out.get("pending"))
                if out.get("paired"):
                    pairs.append(out["paired"])
            real = [p for p in pairs if not p.get("retry_only")]
            report[host] = {"shell_results": shell, "usable_failures": failures, "pairs": len(pairs), "real_fixes": len(real)}
            print(json.dumps({host: report[host]}, ensure_ascii=False), flush=True)
            for pair in (real[-args.samples:] if args.samples > 0 else []):
                print("   ", error_fix.render([pair])[:240].replace("\n", " "))
    finally:
        error_fix.persist = persist
    print(json.dumps({"dry_run": args.dry_run, "total_real_fixes": sum(v["real_fixes"] for v in report.values())}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
