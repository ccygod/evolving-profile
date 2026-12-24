"""Error -> fix pairs learned from tool calls (EP, 2026-12-22).

A failed shell call is kept as *pending* for its session. When a later call of the
same tool with a similar command succeeds within ``PAIR_WINDOW_SECONDS``, the two
become one pair: what failed, the error text, and what worked (plus the files
edited in between when the very same command was simply re-run).

Pairs live only in ``error-fixes.jsonl`` next to the process-memory store. They were
briefly also written as Agent Process Memory traces (12-22): ~1,400 raw command dumps
crowded real experience out of ``agent_recall`` and made it 10x slower, so the ledger is
now the single home; ``agent_recall`` returns ledger hits in a separate field.

Not every pair teaches something. ``reject_reason`` drops the mispairings found by
reading 100+ samples (guard denials, code-mode scripts, rewritten commands, ...), both
before writing and when reading older rows.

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
MATCH_THRESHOLD = 0.6  # calibrated 12-22 on 62 real failures; see fixes_what_failed for what that missed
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


_SHELL_PREFIX = re.compile(r"^(?:\(eval\)|zsh|bash|sh)(?::(?: line)? ?\d+)?:\s*", re.I)


def _error_class(line: str) -> str:
    # "(eval):1: no matches found: a/*" and "zsh: no matches found" are the same failure
    return re.sub(r":\s*<path>$", "", error_signature("", _SHELL_PREFIX.sub("", line)).split(":", 1)[1])


_ASKED_ERROR = re.compile(r"(?:报错|错误|出错|error)[:：\s]*(.+)", re.I | re.S)
_ASK_TAIL = re.compile(r"[，,。；;？?]\s*(?=[^，,。；;？?]*[\u4e00-\u9fff]).*$", re.S)


def lookup_question(question: str, *, limit: int = 2, path: Path | None = None) -> list[dict]:
    """``lookup`` for a person's question: "pytest 报错 <报错原文>，过去怎么修"."""
    pairs = lookup(question, limit=limit, path=path)
    asked = _ASKED_ERROR.search(question or "")
    if pairs or not asked:
        return pairs
    return lookup(_ASK_TAIL.sub("", asked.group(1)).strip(), limit=limit, path=path)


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


def observe(hook_input: dict, *, now: float | None = None) -> dict:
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
        reason = reject_reason(pair)
        if reason:
            result["rejected"] = reason
            return result
        persist(pair)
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


_GUARD = re.compile(r"Rejected\(|PreToolUse|denied by the Claude Code auto|tool_use_error|\buse Monitor\b|Blocked:|"
                    r"Failed to create unified exec", re.I)
_CODE_MODE = re.compile(r"^\s*(?:const|let|var|await)\b|^\s*text\(")
_TEST_OR_BUILD = re.compile(r"\b(?:pytest|unittest|vitest|jest|npm (?:run )?test|playwright test|tsc|ruff|"
                            r"npm run (?:build|lint|typecheck))\b")
_USAGE = re.compile(r"unrecognized arguments|No module named|command not found|unknown (?:flag|option)|no such option|"
                    r"invalid choice|not found: |usage:|unrecognized option|requires an argument", re.I)
_JUNK_LINE = re.compile(
    r"^(?:=+|def |class |\{\"is_error\"|Script error:?$|\.?F+$|E?RROR: test_|\d+ failed|if |print\(|' exited|return )"
    r"|^Stdout:?\s*$|^AssertionError$|\d+ failed, \d+ passed|[;{]$|^\{\"(?:chunk_id|id)\"|\"exit_code\":0")
_BROWSE = {"sed", "tail", "head", "cat", "find", "ls", "rg", "nl", "wc", "sleep", "for", "echo"}
_BROWSE_ERROR = re.compile(r"no such file|no matches found|not found|illegal option|unrecognized", re.I)
_JS_SYNTAX = re.compile(r"SyntaxError: (?:missing \)|Unexpected|Invalid or)")
_SCRIPT_FILE = re.compile(r"(?:^|[\s/])([\w.-]+\.(?:py|js|mjs|ts|sh|zsh|rb))(?=\s|$)")


_NAMED = re.compile(r"['\"`‘“]([^'\"`’”]{2,80})['\"`’”]|(?<![\w-])(--?[A-Za-z][\w-]*)|([^\s:'\"`(),]*[/\\][^\s:'\"`(),]+)|"
                    r"(?:not found|no such[^:]*|unknown[^:]*|unsupported[^:]*|invalid[^:]*|unexpected[^:]*): *([^\s,;(]+)|"
                    r"([\w.-]+)(?=:? (?:command )?not found)", re.I)
_INLINE_SCRIPT = re.compile(r"<<-?\s*['\"]?\w+|\s-c\s+[\"'$]")


def _named_in_error(line: str) -> set[str]:
    """What the error complains about: a quoted word, an option, a path (by its last part), a command."""
    found = {next(part for part in match.groups() if part) for match in _NAMED.finditer(line or "")}
    return {name.rstrip("/").rsplit("/", 1)[-1].lower() for name in found if name.strip("/.")}


def fixes_what_failed(pair: dict) -> bool:
    """The change removed or replaced the very thing the error named, or was the only change.

    "The next command that worked" is mostly just the next command: of 33 hints shown on 12-22..12-24 about 22 had
    nothing to do with the error. A changed script says nothing either, it was usually rewritten for another reason.
    """
    failed, fixed = str(pair.get("failed_command") or ""), str(pair.get("fix_command") or "")
    if failed == fixed:
        return True  # an edited file and the same command again; ``lookup`` asks for the same command
    line = str(pair.get("error_line") or "")
    if lesson(line):
        return True  # shown as the lesson, not as this pair
    named = _named_in_error(line)
    if _INLINE_SCRIPT.search(failed) and not _missing_name(line):
        old, new = set(failed.splitlines()), set(fixed.splitlines())
        return len(old - new) <= 2 and len(new - old) <= 2  # one spot corrected; more is another script
    if _missing_name(line) and command_head(failed) != command_head(fixed):
        return True  # another interpreter or tool, or the missing one installed
    if similarity(tokens(failed), tokens(fixed)) >= 0.75:
        return True  # the same command with one thing changed
    before, after = failed.lower(), fixed.lower()
    return any(before.count(name) > after.count(name) for name in named)


# Mistakes whose lesson is the same every time; the pairs of others only distract from it.
_LESSONS = ((re.compile(r"(?:zsh|\(eval\)):.*no matches found", re.I), "zsh-glob",
             "zsh 里通配符一个都没命中，整条命令就不执行（后面的 && 或管道也不会跑）。路径里的 [ ] * ? 要加引号；"
             "允许没命中时写成 *.py(N)，或改用 find / rg --files。"),)


def lesson(line: str) -> dict | None:
    for pattern, name, text in _LESSONS:
        if pattern.search(line or ""):
            return {"id": "lesson:" + name, "lesson": text, "error_line": line, "fix": text}
    return None


def reject_reason(pair: dict) -> str:
    """Why this pair must not be taught, or "" when it looks like a real correction."""
    failed, fixed = str(pair.get("failed_command") or ""), str(pair.get("fix_command") or "")
    line, error, head = str(pair.get("error_line") or ""), str(pair.get("error") or ""), pair.get("head") or ""
    if "*** Begin Patch" in failed or _CODE_MODE.match(failed):
        return "code_mode_or_patch"
    if _GUARD.search(error) or _NOT_A_FIX_CASE.search(error):
        return "guard_or_sandbox_denial"  # never teach a way around a guard
    if not line or _JUNK_LINE.search(line):
        return "no_real_error_line"
    if head in _BROWSE and not _BROWSE_ERROR.search(line):
        return "browsing_output_mistaken_for_error"
    if _JS_SYNTAX.match(line) and head != "node":
        return "outer_script_error"
    if failed == fixed:
        return ""
    usage = bool(_USAGE.search(error))
    if _TEST_OR_BUILD.search(failed) and not usage:
        return "test_went_green_by_editing_code"
    before = [part.strip() for part in failed.splitlines() if part.strip()]
    after = {part.strip() for part in fixed.splitlines() if part.strip()}
    if len(before) > 3:
        if len(set(before) & after) / len(set(before)) < 0.4:
            return "script_rewritten"
        return "" if fixes_what_failed(pair) else "change_unrelated_to_error"
    scripts = _SCRIPT_FILE.search(failed), _SCRIPT_FILE.search(fixed)
    if head.startswith(("python", "node", "bash", "zsh", "sh")) and all(scripts) and scripts[0][1] != scripts[1][1]:
        return "different_script"
    if not usage and similarity(tokens(failed), tokens(fixed)) < 0.4:
        return "different_command"
    return "" if fixes_what_failed(pair) else "change_unrelated_to_error"


def persist(pair: dict) -> None:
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


# Errors whose text says little about the cause: the command must look alike too.
_GENERIC_ERROR = re.compile(
    r"^(?:KeyError|IndexError|AssertionError|FileNotFoundError|SyntaxError: invalid syntax|json\.decoder|TypeError|"
    r"ValueError|AttributeError|During handling|NameError)|no such file", re.I)
_MISSING_NAME = re.compile(
    r"(?:No module named|command not found:|unknown (?:flag|option):?|unrecognized (?:arguments?|option):?|no such option:?|"
    r"illegal option(?: --)?|invalid option(?: --)?)\s*['\"`]?([^\s'\"`]+)|([A-Za-z][\w.-]*): command not found(?!:)", re.I)


def _missing_name(line: str) -> str:
    match = _MISSING_NAME.search(line or "")
    return (match.group(1) or match.group(2) or "").lower() if match else ""


def lookup(error_text: str, tool: str = "", command: str = "", *, limit: int = 2, path: Path | None = None) -> list[dict]:
    """Past corrections for the same kind of failure, best first. Empty beats a wrong hint."""
    line = error_line(error_text)
    if not line:
        return []
    general = lesson(line)
    if general:
        return [general]
    try:
        rows = (path or ledger_path()).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    want, want_class = tokens(error_text), _error_class(line)
    want_class_tokens, name = tokens(want_class), _missing_name(line)
    head, command_tokens = command_head(command), tokens(command)
    generic = bool(_GENERIC_ERROR.search(line))
    scored, seen = [], set()
    for row in reversed(rows[-5000:]):
        try:
            pair = json.loads(row)
        except ValueError:
            continue
        signature = (pair.get("head"), pair.get("error_line"), pair.get("fix"))
        if signature in seen or pair.get("retry_only"):
            continue
        seen.add(signature)
        pair_line = pair.get("error_line") or ""
        pair_class = _error_class(pair_line)
        same_class, same_head = want_class == pair_class, bool(head) and head == pair.get("head")
        command_score = similarity(command_tokens, tokens(pair.get("failed_command")))
        if name or _missing_name(pair_line):
            if name != _missing_name(pair_line):
                continue  # another missing module/flag is another problem
        elif generic:
            if not (same_head and command_score >= 0.35):
                continue
        elif not (same_class or same_head):
            continue
        if pair.get("failed_command") == pair.get("fix_command") and command and command_score < 0.6:
            continue  # "edited that file and ran it again" only helps with that command
        # Paths and numbers dominate raw token overlap, so the error class counts as much.
        score = (0.5 * similarity(want, tokens(pair.get("error"))) + 0.5 * similarity(want_class_tokens, tokens(pair_class))
                 + (0.3 if same_class else 0) + (0.1 if same_head else 0) + 0.2 * command_score)
        if score >= MATCH_THRESHOLD and not reject_reason(pair):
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
        if pair.get("lesson"):
            rows.append("- " + pair["lesson"])
            continue
        fix = pair.get("fix", "")
        if fix.startswith("改用：") and "\n" not in str(pair.get("fix_command") or ""):
            fix = "改用：" + one_line(pair.get("fix_command"), 200)
        rows.append(f"- {pair.get('at', '')[:10]} 报错「{one_line(pair.get('error_line'), 160)}」"
                    f"（命令：{one_line(pair.get('failed_command'), 140)}）→ {fix[:260]}")
    return "\n".join(rows)
