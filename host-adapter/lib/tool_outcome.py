"""Did a tool call succeed? One place that reads each host's result format.

Used by the event adapters (loaded by path, like message_origin.py) and by backfill_error_fixes.py.

States. Only OK and FAILED are verdicts. A format nobody described here is UNKNOWN, never OK, so a host that changes
its output shows up as a rising unknown rate (events/outcome_stats.py) instead of as false successes.

  ok           the host says so, or the command exited 0
  failed       the host reports an error, or the command exited non-zero
  interrupted  stopped before it finished (by the person, a newer message, or a time limit that killed it)
  rejected     never ran or not answered: the person, a permission rule, a hook or the sandbox said no
  running      moved to the background; its verdict comes later, if at all
  unknown      none of the above could be established
"""
import json
import re
from collections import namedtuple

OK, FAILED, INTERRUPTED, REJECTED, RUNNING, UNKNOWN = "ok", "failed", "interrupted", "rejected", "running", "unknown"
#: verdict-less states with a known reason; stored as error_class beside ok = NULL
UNDECIDED = (INTERRUPTED, REJECTED, RUNNING)
#: tools whose call is the delivery of finished files to the person
DELIVERY_TOOLS = frozenset({"present_files"})

Outcome = namedtuple("Outcome", "state exit_code text")
Outcome.__new__.__defaults__ = (None, "")
Outcome.ok = property(lambda self: {OK: True, FAILED: False}.get(self.state))


def _exit(code, text=""):
    return Outcome(OK if int(code) == 0 else FAILED, int(code), text)


def as_json(value):
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def text_of(value):
    """Text of a result: a string, a list of content blocks, or anything else as JSON."""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and any(isinstance(b, dict) for b in value):
        return "\n".join(str(b.get("text") or "") for b in value if isinstance(b, dict))
    return "" if value is None else json.dumps(value, ensure_ascii=False)


# ---------------------------------------------------------------- Claude Code
_REJECTED = re.compile(r"\s*(?:<tool_use_error>)?\s*(?:Error: )?(?:The user doesn't want to (?:proceed|take this action)"
                       r"|Permission (?:for this (?:action|command) was|to use .{0,2000}?has been) denied"
                       r"|PreToolUse:\S+ hook (?:error|blocked)|Blocked: |The server-side auto mode classifier gave no verdict)",
                       re.S)
_INTERRUPTED = re.compile(r"\s*(?:<tool_use_error>)?\s*(?:\[Request interrupted by user|Cancelled: parallel tool call"
                          r"|This tool call did not complete: a new message)")
_CLAUDE_EXIT = re.compile(r"\s*(?:Error: )?Exit code (\d+)")


def claude(is_error, text):
    if not is_error:
        return Outcome(OK, None, text)
    if _REJECTED.match(text):
        return Outcome(REJECTED, None, text)
    if _INTERRUPTED.match(text):
        return Outcome(INTERRUPTED, None, text)
    m = _CLAUDE_EXIT.match(text)
    return Outcome(FAILED, int(m.group(1)) if m and m.group(1) != "0" else None, text)


# ---------------------------------------------------------------- Antigravity
_AG_HEAD = re.compile(r"(?:(?:Created|Completed) At: [^\n]*\n?)+")
_AG_EXIT = re.compile(r"^Command exited with code (-?\d+)", re.M)
_AG_TASK = re.compile(r"background task with task id: (\S+)")
_AG_DONE = re.compile(r'Task id "([^"]+)" (finished with result|was canceled)[^\n]*\n(.*)', re.S)


def antigravity(status, name, text):
    """``status`` of the GENERIC step; a command's exit code is in the text."""
    text = _AG_HEAD.sub("", text or "", count=1)
    if status == "RUNNING":
        return Outcome(RUNNING, None, text)
    if status == "CANCELED":
        return Outcome(INTERRUPTED, None, text)
    if status in ("ERROR", "INVALID"):
        return Outcome(FAILED, None, text)
    if status != "DONE":
        return Outcome(UNKNOWN, None, text)
    if name != "run_command":
        return Outcome(OK, None, text)
    # Only the part above the command's own output is the host's.
    head, _, body = text.partition("Command output:")
    m = _AG_EXIT.search(head)
    return _exit(m.group(1), body.strip() or text) if m else Outcome(UNKNOWN, None, text)


def antigravity_task_id(text):
    m = _AG_TASK.search(text or "")
    return m.group(1).rstrip(".,") if m else None


def antigravity_finished_task(text):
    """(task id, Outcome) of the host message that reports the end of a background command, else None."""
    m = _AG_DONE.search(text or "")
    if not m:
        return None
    if m.group(2) == "was canceled":
        return m.group(1), Outcome(INTERRUPTED, None, m.group(3))
    out = antigravity("DONE", "run_command", m.group(3))
    return (m.group(1), out) if out.state != UNKNOWN else None


# ---------------------------------------------------------------- WorkBuddy
_WB_EXIT = re.compile(r"\nExit Code: (-?\d+)\nSignal: ([^\n]*)")
_WB_BACKGROUND = re.compile(r"^(?:Status: Running in background with task_id|Launched directly in background)", re.M)
_WB_TASK = re.compile(r"^Status: (\w+)", re.M)


def workbuddy(row):
    """``row``: a function_call_result line. providerData keeps the structured result; the text is the fallback."""
    name, status = row.get("name"), row.get("status")
    output = row.get("output")
    text = str(output.get("text") or "") if isinstance(output, dict) else text_of(output)
    provider = row.get("providerData") if isinstance(row.get("providerData"), dict) else {}
    result = provider.get("toolResult") if isinstance(provider.get("toolResult"), dict) else {}
    raw = result.get("rawResponse") if isinstance(result.get("rawResponse"), dict) else {}
    if raw.get("sandboxDenied") is True or _REJECTED.match(text) or re.match(r"Error: Permission to use ", text) \
            or text.startswith("The user chose not to answer"):
        return Outcome(REJECTED, None, text)
    if raw.get("interrupted") is True:
        return Outcome(INTERRUPTED, None, text)
    if name == "Bash":
        if type(raw.get("exitCode")) is int:
            return _exit(raw["exitCode"], text)
        if _WB_BACKGROUND.search(text):
            return Outcome(RUNNING, None, text)
        found = _WB_EXIT.findall(text)
        if found:       # the last one: the command and its output are printed above it
            code, signal = found[-1]
            return _exit(code, text) if signal.strip() == "(none)" else Outcome(INTERRUPTED, None, text)
    if status in ("incomplete", "error", "failed") or raw.get("is_error") is True:
        return Outcome(FAILED, None, text)
    if status != "completed" or name == "Bash":
        return Outcome(UNKNOWN, None, text)
    if name == "TaskOutput":
        m = _WB_TASK.search(text)
        state = {"running": RUNNING, "failed": FAILED, "killed": INTERRUPTED}.get(m.group(1).lower() if m else "", UNKNOWN)
        return Outcome(state, None, text)
    if text.startswith("Error:"):
        # "completed" with an error text: certain for tools that return no foreign text, open for the others.
        return Outcome(FAILED if name in ("Skill", "DeferExecuteTool") else UNKNOWN, None, text)
    return Outcome(OK, None, text)


# ---------------------------------------------------------------- Doubao
_DB_EXIT = re.compile(r"['\"] exited with code (-?\d+)")
_DB_FAILED = re.compile(r"\s*(?:<tool_use_error>|\[result status=error\]|工具调用失败|Function\([^)\n]*\) not found|Tool \"[^\"\n]*\" failed"
                        r"|[\w.]+ 执行失败|File has not been read yet|File does not exist|File has been modified since read"
                        r"|No changes to make|String to replace not found|\w+ invalid parameter|\[\"\w*Error\"\]|Error:"
                        r"|This tool cannot read |\w+ failed\.\s*$)")
_DB_OK = re.compile(r"\s*(?:\[result status=ok\]|The file .* has been updated successfully|File created successfully at"
                    r"|\d+\t|Read media file |Updated task #|Task #\d+ created successfully|Task \S+ stopped successfully"
                    r"|<search query=|<fetch>|<video url=|tool_search returned |\[[^\]\n]*\] 共 \d+ 条结果|\{\"uri\":\""
                    r"|\{\"type\":\"(?:local_file|link|url|web_page)\",|PDF file read: |Found \d+ match|Plan submitted"
                    r"|<persisted-output>\nOutput too large \([^)\n]*\) from tool `(?:general_search|web_fetch|web\.fetch)`)")
_DB_TASK = re.compile(r"\s*(?:Task \S+ has finished with final status \w+, exit code (-?\d+)|Shell task '[^']*' is \w+\.\s?exit code (-?\d+))")


def doubao(name, text, command=None):
    """``command``: the shell command of the call; the result repeats it, so the exit code is read right behind it."""
    if _INTERRUPTED.match(text):
        return Outcome(INTERRUPTED, None, text)
    if name == "Bash" and not text.startswith("Bash is unavailable"):
        if text.startswith("Started background command"):
            return Outcome(RUNNING, None, text)
        if text.startswith("Command "):
            at = 9 + len(command) if command and text[9:9 + len(command)] == command else 0
            m = _DB_EXIT.match(text, at) if at else _DB_EXIT.search(text)
            # Without the command to skip, a second candidate means one of them may be the command's own words.
            if m and (at or len(_DB_EXIT.findall(text)) == 1):
                return _exit(m.group(1), text[m.end():].lstrip(". "))
            if at and "moved to the background" in text[at:at + 400]:
                return Outcome(RUNNING, None, text)
        return Outcome(FAILED if _DB_FAILED.match(text) else UNKNOWN, None, text)
    if name == "TaskOutput":
        m = _DB_TASK.match(text)
        if m:
            return _exit(m.group(1) or m.group(2), text)
        return Outcome(RUNNING if re.match(r"\s*Task \S+ is running\b", text) else UNKNOWN, None, text)
    if text.startswith("No response after ") or re.match(r"\w+ is unavailable in plan mode", text):
        return Outcome(REJECTED, None, text)
    if _DB_FAILED.match(text):
        return Outcome(FAILED, None, text)
    if text.startswith("<image_generation_result"):
        states = set(re.findall(r'<image_generation_result[^>]*\bstatus="(\w+)"', text))
        made = "<uri>" in text if not states else states == {"success"}
        return Outcome(OK if made else UNKNOWN, None, text)
    return Outcome(OK if _DB_OK.match(text) else UNKNOWN, None, text)


# ---------------------------------------------------------------- Codex
_CX_WALL = re.compile(r"\s*Wall time:? [\d.]+ seconds\s*(?:Output:\n?)?")
_CX_PROCESS = re.compile(r"^Process (?:exited with code (-?\d+)|running with session)", re.M)
_CX_OLD_EXIT = re.compile(r"\s*Exit code: (-?\d+)\n")
_CX_FAILED = re.compile(r"\s*(?:tool call error:|\w+ failed for `|\w+ verification failed|failed to parse |js execution timed out"
                        r"|Computer Use server error|Internal Error|unsupported call|execution error)", re.I)
_CX_REJECTED = re.compile(r"\s*(?:exec command rejected by user|patch rejected by user|rejected by user)", re.I)
_CX_INNER = re.compile(r'"wall_time_seconds":[\d.eE+-]+,"exit_code":(-?\d+)')
_CX_NEEDS_PROOF = re.compile(r"\b(?:exec_command|write_stdin|mcp__\w+)\s*\(")
_CX_CELL = re.compile(r"Script running with cell ID (\S+)")
#: tools that answer with a fixed receipt; anything else they say is unknown
_CX_RECEIPT = {"update_plan": re.compile(r"Plan updated"), "send_message": re.compile(r"$"), "followup_task": re.compile(r"$"),
               "wait_agent": re.compile(r'\{"message":'), "list_agents": re.compile(r'\{"agents":'),
               "spawn_agent": re.compile(r'\{"task_name":'), "interrupt_agent": re.compile(r'\{"previous_status":'),
               "request_user_input_async": re.compile(r'\{"accepted":true')}


def codex_item(item):
    """Outcome of an ``item_completed`` record: what the CLI itself noted about one command, patch or MCP call."""
    status, code = item.get("status"), item.get("exit_code")
    result = item.get("result") if isinstance(item.get("result"), dict) else {}
    text = str(item.get("aggregated_output") or item.get("stderr") or "") or text_of(item.get("error") or result.get("content"))
    if status == "declined":
        return Outcome(REJECTED, None, text)
    if type(code) is int:
        return _exit(code, text)
    if status == "failed" or item.get("error") or result.get("isError") is True:
        return Outcome(FAILED, None, text)
    return Outcome(OK if status == "completed" else UNKNOWN, None, text)


def codex_cell(text):
    m = _CX_CELL.match(text or "")
    return m.group(1) if m else None


def codex(name, output, source="", items=()):
    """``source``: the script of a code-mode call. ``items``: outcomes of the records that belong to this call."""
    obj = as_json(output)
    text = text_of(output)
    if re.match(r"\s*aborted\b", text):
        return Outcome(INTERRUPTED, None, text)
    if _CX_REJECTED.match(text):
        return Outcome(REJECTED, None, text)
    if name in ("exec", "wait") and re.match(r"Script (?:completed|failed|running|terminated)", text):
        return _codex_script(text, source, items)
    if len(items) == 1 and items[0].state != UNKNOWN:
        return items[0]
    if isinstance(obj, dict):
        meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
        code = obj.get("exit_code", meta.get("exit_code"))
        if type(code) is int:
            return _exit(code, text_of(obj.get("output")) or text)
    head = text.split("\nOutput:\n", 1)[0]
    m = _CX_PROCESS.search(head) if name in ("exec_command", "write_stdin", "shell", "local_shell") else None
    if m:
        return _exit(m.group(1), text) if m.group(1) is not None else Outcome(RUNNING, None, text)
    m = _CX_OLD_EXIT.match(text)
    if m:
        return _exit(m.group(1), text)
    body = _CX_WALL.sub("", text, count=1)
    if _CX_FAILED.match(body):
        return Outcome(FAILED, None, body)
    if name == "view_image" and isinstance(output, list) and any(b.get("type") == "input_image" for b in output if isinstance(b, dict)):
        return Outcome(OK, None, text)
    receipt = _CX_RECEIPT.get(name)
    return Outcome(OK if receipt and receipt.match(text) else UNKNOWN, None, text)


def _codex_script(text, source, items):
    """Code mode: "Script completed" only says the script ended. Whether its commands worked is in the items, or in the
    exit codes the script printed; with neither, a script that ran commands stays unknown."""
    if text.startswith("Script running"):
        return Outcome(RUNNING, None, text)
    if text.startswith("Script terminated"):
        return Outcome(INTERRUPTED, None, text)
    bad = next((i for i in items if i.state == FAILED), None)
    if text.startswith("Script failed"):
        return Outcome(FAILED, bad.exit_code if bad else None, text)
    if bad:
        return Outcome(FAILED, bad.exit_code, bad.text or text)
    if any(i.state == REJECTED for i in items):
        return Outcome(REJECTED, None, text)
    codes = [int(c) for c in _CX_INNER.findall(text)]
    if any(codes):
        return Outcome(FAILED, next(c for c in codes if c), text)
    if any(i.state != OK for i in items):
        return Outcome(UNKNOWN, None, text)
    need = len(_CX_NEEDS_PROOF.findall(source))
    seen = max(len(codes), len(items))
    ran = bool(codes) or any(i.exit_code == 0 for i in items)
    return Outcome(OK if source and seen >= need else UNKNOWN, 0 if ran and seen >= need else None, text)


# ---------------------------------------------------------------- files handed to the person
def delivered_files(name, args):
    """Paths or links a delivery call hands over; [] for any other tool."""
    args = as_json(args)
    if name not in DELIVERY_TOOLS or not isinstance(args, dict):
        return []
    entries = args.get("artifacts") or args.get("files") or []
    found = [e.get("source") or e.get("path") if isinstance(e, dict) else e for e in entries if entries and isinstance(entries, list)]
    return [f for f in found if isinstance(f, str) and f.strip()]


def delivery_text(tools):
    """The answer of a turn that ended with files and no words. ``tools``: tool fields of its delivery calls, in order."""
    files = list(dict.fromkeys(f for t in tools if isinstance(t, dict) for f in t.get("files") or []))
    return "[交付文件，未附文字]\n" + "\n".join(files) if files else None
