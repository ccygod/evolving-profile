"""Error -> fix pairs learned from tool calls (EP, 2026-12-22).

A failed shell call is kept as *pending* for its session. When a later call of the
same tool with a similar command succeeds within ``PAIR_WINDOW_SECONDS``, the two
become one pair: what failed, the error text, and what worked (plus the files
edited in between when the very same command was simply re-run).

Each pair is written twice:

* ``error-fixes.jsonl`` next to the process-memory store - a small ledger the
  failure hook searches in milliseconds;
* a ``trace`` row in Agent Process Memory (``failure_signature`` +
  ``repair_actions``), so ``agent_recall`` and the existing distillation that
  promotes traces into episodes/patterns see it too.

Everything here is best-effort: a hook must never fail because of it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import time
from pathlib import Path
from typing import Any

from . import midtask
from . import platform_lock as fcntl

PAIR_WINDOW_SECONDS = 15 * 60
MAX_PENDING = 6
MAX_EDITS = 12
MATCH_THRESHOLD = 0.45  # calibrated 12-22: same class >= 0.58, unrelated <= 0.39
SHELL_TOOLS = {"bash", "shell", "execcommand", "exec_command", "localshell", "runcommand", "run_command",
               "terminal", "shellcommand", "runterminalcommand"}

_WORD = re.compile(r"[a-z][a-z0-9_.+-]{1,}|[\u4e00-\u9fff]{1,}", re.I)
_NOISE = re.compile(r"^(?:exit|code|error|the|and|for|with|from|line|eval|users|apple|tmp|private|var)$", re.I)
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _ep_root() -> Path:
    configured = os.environ.get("EP_ERROR_FIX_ROOT")
    return Path(configured).expanduser() if configured else Path.home() / ".evolving-profile" / "process-memory"


def ledger_path() -> Path:
    return _ep_root() / "error-fixes.jsonl"


def _pending_path(session_id: str) -> Path:
    return midtask._state_dir() / f"errorfix-{midtask._key(session_id)}.json"


def _norm_tool(tool: str) -> str:
    return str(tool or "").lower().replace("-", "").replace("_", "")


def is_shell(tool: str) -> bool:
    return _norm_tool(tool) in {t.replace("_", "") for t in SHELL_TOOLS}


def _command(hook_input: dict) -> str:
    tool_input = midtask._tool_input(hook_input)
    value = midtask._first_value(tool_input, ("command", "cmd", "script", "CommandLine", "commandLine"))
    if isinstance(value, list):
        value = " ".join(map(str, value))
    value = str(value or "")
    if value[:1] == '"' and value[-1:] == '"':  # Antigravity passes argument values JSON-encoded
        try:
            value = str(json.loads(value))
        except ValueError:
            pass
    return value


def command_head(command: str) -> str:
    """The program a command really runs: skips `cd x &&`, env assignments, sudo/time/env."""
    for part in re.split(r"&&|;|\|\|", command or ""):
        try:
            words = shlex.split(part.strip(), comments=False)
        except ValueError:
            words = part.strip().split()
        while words and (_ENV_ASSIGN.match(words[0]) or words[0] in {"sudo", "time", "env", "exec", "command", "nohup"}):
            words = words[1:]
        if not words or words[0] in {"cd", "set", "export", "source", "."}:
            continue
        return os.path.basename(words[0].strip("'\""))
    return ""


def tokens(text: str) -> set[str]:
    stripped = midtask._strip_home_prefix(str(text or "")).lower()
    out = set()
    for word in _WORD.findall(stripped):
        if _NOISE.match(word) or word.isdigit() or re.fullmatch(r"[0-9a-f]{8,}", word):
            continue
        if re.match(r"[\u4e00-\u9fff]", word):
            out.update(word[i:i + 2] for i in range(max(1, len(word) - 1)))
        else:
            out.add(word)
    return out


def similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


_PATHISH = re.compile(r"[^\s:'\"`]*[/\\][^\s:'\"`]*|[^\s:'\"`]+\.[a-z]{1,5}\b", re.I)


def error_signature(head: str, error_line: str) -> str:
    """Generic failure class, so the same mistake in another file or session groups together."""
    line = midtask._strip_home_prefix(error_line or "")
    line = re.sub(r"^\(eval\):\d+:\s*", "", line)
    line = _PATHISH.sub("<path>", line)
    line = re.sub(r"\d+", "N", line)
    line = re.sub(r"\s+", " ", line).strip()[:100]
    return f"{head or 'cmd'}:{line}"


_ERRORISH = re.compile(
    r"(?:error|exception|traceback|not found|no such|denied|failed|failure|fatal|cannot|can't|unable|"
    r"invalid|unrecognized|refused|timed? ?out|no matches|missing|syntax|undefined|conflict|rejected|"
    r"错误|失败|无法|找不到|不存在|拒绝)", re.I)
# Not a mistake in the command: a guard or a person said no. Pairing those teaches "go around the guard".
_NOT_A_FIX_CASE = re.compile(
    r"(?:hook error|hook blocked|permission to use .* (?:has been )?denied|user doesn't want to proceed|"
    r"user rejected|interrupted by user|request interrupted|已拦截|禁区)", re.I)


def error_line(error: str) -> str:
    """The line that names the failure: the last error-looking line (Python puts the exception last)."""
    lines = [line.strip() for line in str(error or "").splitlines() if line.strip()]
    lines = [line for line in lines if not line.lower().startswith(("exit code", "traceback (most recent"))]
    hits = [line for line in lines if _ERRORISH.search(line) and not line.startswith(("File \"", "at ", "|", "**", "#", ">"))]
    return (hits[-1] if hits else "")[:300]


def _error_class(line: str) -> str:
    return error_signature("", line).split(":", 1)[1]


def _error_text(hook_input: dict) -> str:
    response = midtask._tool_response(hook_input)
    if isinstance(response, list):
        return "\n".join(str(item.get("text") or "") for item in response if isinstance(item, dict))
    if isinstance(response, dict):
        parts = [response.get("error"), response.get("stderr"), response.get("output"), response.get("content")]
        text = "\n".join(str(p) for p in parts if p)
        return text or json.dumps(response, ensure_ascii=False)[:1500]
    return str(response or "")


def _load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save(path: Path, value) -> None:
    midtask._atomic_write(path, json.dumps(value, ensure_ascii=False))


def observe(hook_input: dict, *, now: float | None = None, store_factory=None) -> dict:
    """Call on every tool result. Returns {"pending": bool, "paired": pair-or-None}."""
    result: dict[str, Any] = {"pending": False, "paired": None}
    try:
        hook_input = hook_input or {}
        session_id = str(hook_input.get("session_id") or "unknown")
        tool = str(hook_input.get("tool_name") or hook_input.get("tool") or "")
        now = time.time() if now is None else now
        failed = bool(midtask._exit_code(midtask._tool_response(hook_input)))
        normalized = _norm_tool(tool)
        path = _pending_path(session_id)
        if normalized in midtask._EDIT_TOOLS and not failed:
            state = _load(path, None)
            if not state or not state.get("pending"):
                return result  # nothing waiting: edits are only interesting between an error and its fix
            target = midtask._path_from_input(midtask._tool_input(hook_input))
            if target:
                edits = [e for e in state.get("edits", []) if e != target] + [target]
                state["edits"] = edits[-MAX_EDITS:]
                _save(path, state)
            return result
        if not is_shell(tool):
            return result
        command = midtask._redact(_command(hook_input))[:1200]
        if not command:
            return result
        state = _load(path, {"pending": [], "edits": []})
        state["pending"] = [p for p in state.get("pending", []) if now - float(p.get("at", 0)) <= PAIR_WINDOW_SECONDS]
        if failed:
            error = midtask._redact(_error_text(hook_input))[:1500]
            if _NOT_A_FIX_CASE.search(error) or not error_line(error):
                return result
            state["pending"] = (state["pending"] + [{
                "at": now, "tool": tool, "command": command, "error": error,
                "head": command_head(command), "edits_before": len(state.get("edits", [])),
            }])[-MAX_PENDING:]
            _save(path, state)
            result["pending"] = True
            return result
        if not state["pending"]:
            return result
        head = command_head(command)
        cmd_tokens = tokens(command)
        best, best_score = None, 0.0
        for item in state["pending"]:
            if _norm_tool(item.get("tool")) != normalized:
                continue
            same = item.get("command") == command
            score = 1.0 if same else similarity(tokens(item.get("command")), cmd_tokens)
            if not same and (not head or head != item.get("head") or score < 0.2):
                continue
            if score > best_score:
                best, best_score = item, score
        if best is None:
            _save(path, state)
            return result
        edits = state.get("edits", [])[int(best.get("edits_before", 0)):]
        pair = make_pair(session_id, hook_input, best, command, edits, now)
        state["pending"] = [p for p in state["pending"] if p is not best]
        if not state["pending"]:
            state["edits"] = []
        _save(path, state)
        persist(pair, store_factory=store_factory)
        result["paired"] = pair
        return result
    except Exception:  # noqa: BLE001 - never break the hook
        return result


def command_change(before: str, after: str, limit: int = 220) -> tuple[str, str]:
    """For multi-line commands (heredoc scripts) the useful part is which lines changed."""
    a = [line.strip() for line in before.splitlines() if line.strip()]
    b = [line.strip() for line in after.splitlines() if line.strip()]
    removed = [line for line in a if line not in b]
    added = [line for line in b if line not in a]
    return (" / ".join(removed)[:limit] or "（无删除）", " / ".join(added)[:limit] or "（只删不加）")


def make_pair(session_id: str, hook_input: dict, failed: dict, fix_command: str, edits: list[str], now: float) -> dict:
    same = failed.get("command") == fix_command
    if same and edits:
        fix = f"改了 {', '.join(edits[-5:])} 之后重跑同一条命令成功"
    elif same:
        fix = "原命令重试即成功（可能是暂时性问题）"
    else:
        changed = command_change(str(failed.get("command") or ""), fix_command)
        fix = f"改用：{fix_command}" if "\n" not in fix_command else f"把命令里的「{changed[0]}」改成「{changed[1]}」"
    key = hashlib.sha256(f"{failed.get('command')}|{fix_command}|{failed.get('error','')[:200]}".encode()).hexdigest()[:16]
    first_error_line = error_line(failed.get("error"))
    return {
        "id": f"ef_{key}",
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "session_id": session_id,
        "host": str(hook_input.get("host_id") or os.environ.get("EVOLVING_PROFILE_AGENT_NAME") or ""),
        "cwd": midtask._strip_home_prefix(str(hook_input.get("cwd") or "")),
        "tool": failed.get("tool"),
        "head": failed.get("head"),
        "failed_command": failed.get("command"),
        "error": failed.get("error"),
        "error_line": first_error_line[:300],
        "fix_command": fix_command,
        "edits": edits[-5:],
        "fix": fix,
        "retry_only": same and not edits,
    }


def persist(pair: dict, *, store_factory=None) -> None:
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            handle.seek(0)
            if f'"id": "{pair["id"]}"' in handle.read():
                return  # replaying the same history must not duplicate pairs
            handle.seek(0, os.SEEK_END)
            handle.write(json.dumps(pair, ensure_ascii=False) + "\n")
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    if pair.get("retry_only"):
        return  # a bare retry teaches nothing durable; keep it out of process memory
    try:
        # Append to the journal like the MCP server does (every reader merges it); a full
        # rewrite of the 68 MB store took ~1.2 s inside the agent's tool call (12-22).
        if store_factory is None:
            from .process_memory import ProcessMemoryStore

            def store_factory():
                return ProcessMemoryStore(_ep_root() / "records.json")
        store = store_factory()
        previous = os.environ.get("EVOLVING_PROFILE_PROCESS_JOURNAL")
        os.environ["EVOLVING_PROFILE_PROCESS_JOURNAL"] = previous or "1"  # scoped: restored below
        try:
            _record(store, pair)
        finally:
            if previous is None:
                os.environ.pop("EVOLVING_PROFILE_PROCESS_JOURNAL", None)
    except Exception:  # noqa: BLE001
        pass


def _record(store, pair: dict) -> None:
    store.record_trajectory({
        "process_memory_id": f"pm_trace_{pair['id']}",
        "phase": "recover",
        "outcome": "recovered",
        "task_archetype": ["bugfix"],
        "process_dimensions": ["tool_error_recovery"],
        "failure_signature": [error_signature(pair.get("head"), pair.get("error_line", ""))],
        "repair_actions": [pair["fix"]],
        "text": (f"工具报错后修好：{pair.get('tool')} 命令 `{pair.get('failed_command')}` 报错「{pair.get('error_line')}」；"
                 f"{pair['fix']}。"),
        "primary_context": {"session_id": pair.get("session_id")},
        # Narrow, honest claim: the same failing step later exited 0. It proves the error
        # cleared, not that the surrounding task was right.
        "verification_evidence": [{"verifier_kind": "deterministic_tool", "status": "passed",
                                   "scope": "error_cleared_by_later_success", "command": pair.get("fix_command"),
                                   "at": pair.get("at")}],
        "source_type": "tool_observation",
    })


def lookup(error_text: str, tool: str, command: str = "", *, limit: int = 3, path: Path | None = None) -> list[dict]:
    """Past pairs whose error looks like this one, best first. Bare retries are kept last."""
    path = path or ledger_path()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    want = tokens(error_text)
    want_class = _error_class(error_line(error_text) or error_text)
    want_class_tokens = tokens(want_class)
    head = command_head(command)
    scored, seen = [], set()
    for line in reversed(lines[-5000:]):
        try:
            pair = json.loads(line)
        except ValueError:
            continue
        signature = (pair.get("head"), pair.get("error_line"), pair.get("fix"))
        if signature in seen:
            continue
        seen.add(signature)
        # Paths and numbers dominate raw token overlap; compare the error class too
        # ("no matches found: <path>"), so the same mistake in another file still matches.
        pair_class = _error_class(pair.get("error_line") or "")
        score = 0.5 * similarity(want, tokens(pair.get("error"))) + 0.5 * similarity(want_class_tokens, tokens(pair_class))
        if want_class and want_class == pair_class:
            score += 0.3
        if head and head == pair.get("head"):
            score += 0.1
        if _norm_tool(pair.get("tool")) != _norm_tool(tool):
            score -= 0.1
        if pair.get("retry_only"):
            score -= 0.15
        if score >= MATCH_THRESHOLD:
            scored.append((score, pair))
    scored.sort(key=lambda item: -item[0])
    return [pair for _, pair in scored[:limit]]


def unseen(session_id: str, pairs: list[dict]) -> list[dict]:
    """Keep pairs not yet shown in this session, and remember them as shown."""
    if not pairs:
        return []
    path = _pending_path(session_id)
    state = _load(path, {"pending": [], "edits": []})
    shown = set(state.get("shown", []))
    fresh = [pair for pair in pairs if pair.get("id") not in shown]
    if fresh:
        state["shown"] = (list(shown) + [pair.get("id") for pair in fresh])[-200:]
        _save(path, state)
    return fresh


def render(pairs: list[dict]) -> str:
    def one_line(text, limit):
        text = str(text or "").strip()
        first = text.splitlines()[0] if text else ""
        return (first[:limit] + ("…" if len(first) > limit or "\n" in text else "")) if first else ""

    rows = []
    for pair in pairs:
        fix = pair.get("fix", "")
        if fix.startswith("改用：") and "\n" not in str(pair.get("fix_command") or ""):
            fix = "改用：" + one_line(pair.get("fix_command"), 200)
        rows.append(f"- {pair.get('at', '')[:10]} 报错「{one_line(pair.get('error_line'), 160)}」"
                    f"（命令：{one_line(pair.get('failed_command'), 140)}）→ {fix[:260]}")
    return "\n".join(rows)
