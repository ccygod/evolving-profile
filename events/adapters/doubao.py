"""Doubao / DoubaoWork agent-mode translator.

Each conversation of Doubao's agent ("工作") mode keeps, per agent,
  <workspace>/.sessions/<conversation>/agents/<agent>/system/assignment.md   the user's requests, append-only,
                                                                               one "## [<RFC3339>] 需求" block per turn
  <workspace>/.sessions/<conversation>/agents/<agent>/system/trajectory.jsonl assistant / tool / later user messages,
                                                                               no timestamps
The first request lives only in assignment.md; trajectory.jsonl carries the user messages of the
later turns. Combining the two gives the whole dialogue. Rows of a turn take that turn's request
time, since the trajectory has none of its own: a request carries its own time ("native"),
every other row only that anchor ("unknown").

An agent assigned by another agent (not by the user) is a subagent and is skipped, like
Antigravity's subagent runs. Doubao has no retain hook: these events reach the Bank through
v6.ledger_bank_bridge and Scenario Summaries through host-adapter/lib/host_rollout.py.
"""
import json
import os
import re

from adapters._common import clean_user_text, count, load_line, new_stats, outcome, result_tool
from envelope import tool_target

_TURN = re.compile(r"^## \[([^\]]+)\][^\n]*\n(.*?)(?=^## \[|\Z)", re.M | re.S)
_ASSIGNED_BY = re.compile(r"^- Assigned by:\s*(\S+)", re.M)


def _text(content):
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in (None, "text", "input_text", "output_text"):
                parts.append(str(item.get("text") or ""))
        return "\n".join(p for p in parts if p).strip()
    return ""


def _same_request(a, b):
    a, b = " ".join(a.split()), " ".join(b.split())
    if not a or not b:
        return False
    head = min(len(a), len(b), 200)
    return a[:head] == b[:head]


def requests(assignment_text):
    """[(timestamp, text)] in order; the trailing '---' separator is not part of the request."""
    out = []
    for ts, body in _TURN.findall(assignment_text):
        text = re.sub(r"\n-{3,}\s*$", "", body.strip()).strip()
        out.append((ts.strip(), text))
    return out


def is_subagent(assignment_text):
    m = _ASSIGNED_BY.search(assignment_text)
    return bool(m) and m.group(1).lower() != "user"


def session_parts(path):
    """(conversation id, agent id, workspace label) from a trajectory path."""
    parts = os.path.normpath(path).split(os.sep)
    i = parts.index(".sessions")
    label = "doubaowork" if ".doubaowork" in parts else "doubao"
    return parts[i + 1], parts[i + 3], label


def parse(path, stats=None):
    stats = new_stats(stats)
    assignment = os.path.join(os.path.dirname(path), "assignment.md")
    try:
        with open(assignment, encoding="utf-8", errors="replace") as fh:
            assigned = fh.read()
    except OSError:
        count(stats["ignored"], "doubao/no_assignment")
        return
    if is_subagent(assigned):
        count(stats["ignored"], "doubao/subagent")
        return
    turns = requests(assigned)
    if not turns:
        count(stats["ignored"], "doubao/no_user_request")
        return
    conversation, agent, label = session_parts(path)
    rows = []
    with open(path, "rb") as fh:
        for lineno, raw in enumerate(fh.read().splitlines(), 1):
            d = load_line(raw.decode("utf-8", "replace"), path, lineno, stats)
            if isinstance(d, dict):
                rows.append((lineno, d))
    seq = 0
    calls = {}      # call id -> (tool name, arguments)

    def make(event_type, role, ts, locator, body=None, tool=None, suffix="", native_time=False, automated=False):
        nonlocal seq
        seq += 1
        row = {"host": "doubao", "source_kind": "native_file",
                "time_quality": "native" if native_time else "unknown",
                "session_id": conversation, "seq": seq, "turn_key": None, "event_type": event_type,
                "role": role, "occurred_at": ts, "project_path": None, "body": body or None, "tool": tool,
                "is_sidechain": False, "source_uri": path, "source_locator": locator,
                "native_key": "%s:%s:%s%s" % (label, agent, locator, suffix)}
        if automated:
            row["is_automated"] = True
        return row

    def user_event(ts, locator, text, native_time):
        """A user request or mid-run user message; EP blocks that rode along are stripped first."""
        text, generated = clean_user_text(text, "doubao", stats)
        if text is None:
            return None
        return make("user_message", "user", ts, locator, text, native_time=native_time, automated=bool(generated))

    # Align by text, not position: the trajectory may hold the first request too, and messages typed
    # mid-run appear there without a "需求" block, while some requests exist only in assignment.md.
    matched, cursor = {}, 0
    for lineno, d in rows:
        if d.get("role") != "user":
            continue
        text = _text(d.get("content"))
        for k in range(cursor, len(turns)):
            if _same_request(turns[k][1], text):
                matched[lineno], cursor = k, k + 1
                break
    used = set(matched.values())
    emitted = [False] * len(turns)

    def requests_before(limit):
        for k in range(limit):
            if k not in used and not emitted[k] and turns[k][1]:
                emitted[k] = True
                ev = user_event(turns[k][0], "assignment:%d" % (k + 1), turns[k][1], True)
                if ev is not None:
                    yield ev

    first = min(matched.values()) if matched else len(turns)
    yield from requests_before(first if rows and rows[0][1].get("role") == "user" else max(first, 1))
    ts = turns[0][0]
    for lineno, d in rows:
        role = d.get("role")
        if role == "user":
            if lineno in matched:
                yield from requests_before(matched[lineno])
                ts = turns[matched[lineno]][0]
            text = _text(d.get("content"))
            if text:
                ev = user_event(ts, str(lineno), text, lineno in matched)
                if ev is not None:
                    yield ev
            continue
        if role == "assistant":
            for idx, call in enumerate(d.get("tool_calls") or []):
                fn = (call or {}).get("function") or {}
                name, args = fn.get("name"), fn.get("arguments")
                args = outcome.as_json(args) if outcome.as_json(args) is not None else args
                calls[call.get("id")] = (name, args)
                tool = {"name": name, "call_id": call.get("id"), "target": tool_target(name, args)}
                files = outcome.delivered_files(name, args)
                if files:
                    tool["files"] = files
                yield make("tool_call", "assistant", ts, str(lineno), tool=tool, suffix=":call:%d" % idx)
            text = _text(d.get("content"))
            if text:
                yield make("assistant_message", "assistant", ts, str(lineno), text, suffix=":msg")
        elif role == "tool":
            text = outcome.text_of(d.get("content"))
            name, args = calls.get(d.get("tool_call_id"), (None, None))
            command = args.get("command") if isinstance(args, dict) else None
            yield make("tool_result", "tool", ts, str(lineno),
                       tool=result_tool(outcome.doubao(name, text, command if isinstance(command, str) else None),
                                        d.get("tool_call_id"), len(text), "doubao", name, stats),
                       suffix=":result")
        else:
            count(stats["unmapped"], "doubao/role/%s" % role)
    yield from requests_before(len(turns))
