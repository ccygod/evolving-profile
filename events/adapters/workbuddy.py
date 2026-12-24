"""WorkBuddy / CodeBuddy native transcript translator (~/.workbuddy/projects/*/*.jsonl)."""
from datetime import datetime, timezone
import json
import os
import re

from adapters import codex
from adapters._common import count, count_strip, load_line, new_stats, observed_blocks, origin
from envelope import tool_target


_IGNORED_TYPES = frozenset({
    "session-meta",
    "ai-title",
    "file-history-snapshot",
    "reasoning",
    "credit-usage",
    "summary",
    "checkpoint",
    # terminal snapshots and usage counters of the host, no conversation text
    "acp-terminal-state",
    "context-usage",
    "model-usage",
})


# Host recaps, notifications, teammates' reports and a test runner's prompt: message_origin.workbuddy_user.
is_runner_prompt = origin.is_runner_prompt


def classify_user_text(text):
    """Return (kind, text): kind is "user" or the injected host kind to ignore."""
    said = origin.workbuddy_user({}, text)
    injected = not said.text and said.reason.startswith("tag:")
    return (said.reason[4:], "") if injected else ("user", said.text)


def _ms_to_iso(ts):
    if isinstance(ts, (int, float)):
        secs = ts / 1000.0 if ts > 1e11 else float(ts)
        return datetime.fromtimestamp(secs, tz=timezone.utc).isoformat()
    if isinstance(ts, str) and ts.strip():
        return ts.strip()
    return None


def _raw_text(content):
    parts = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                itype = item.get("type")
                if itype in ("input_text", "output_text", "text"):
                    txt = item.get("text")
                    if isinstance(txt, str):
                        parts.append(txt)
    return "\n".join(parts)


def _user_texts(all_lines):
    for _lineno, raw in all_lines:
        try:
            d = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(d, dict) and d.get("type") == "message" and d.get("role") == "user":
            yield _raw_text(d.get("content"))


def _session_id_from_path(path):
    return os.path.splitext(os.path.basename(path))[0]


def parse(path, stats=None):
    stats = new_stats(stats)
    session_id = _session_id_from_path(path)
    # <session>/subagents/agent-*.jsonl: the "user" there is the parent agent, so the run is a sidechain
    sidechain = os.path.basename(os.path.dirname(path)) == "subagents"
    seq = 0
    automated = False  # set by a runner prompt (its whole turn is test output), cleared by the next user message
    project_path = None
    with open(path, "rb") as fh:
        data = fh.read()
    all_lines = list(codex._split(data))
    delivered = observed_blocks(_user_texts(all_lines))
    if not any(origin.workbuddy_user({}, text).text for text in _user_texts(all_lines)):
        count(stats["ignored"], "workbuddy/no_user_message")
        return

    # First pass: capture sessionId / cwd metadata if present
    for _lineno, raw in all_lines:
        try:
            d = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(d, dict):
            continue
        if not project_path and isinstance(d.get("cwd"), str) and d["cwd"].strip():
            project_path = d["cwd"].strip()
        if isinstance(d.get("sessionId"), str) and d["sessionId"].strip():
            session_id = d["sessionId"].strip()
        if project_path and session_id:
            break

    for lineno, line in all_lines:
        d = load_line(line, path, lineno, stats)
        if d is None:
            continue
        if not isinstance(d, dict):
            count(stats["unmapped"], "workbuddy/non_object")
            continue

        stype = d.get("type")
        role = d.get("role")
        ts = _ms_to_iso(d.get("timestamp"))
        row_id = d.get("id") or str(lineno)
        if isinstance(d.get("cwd"), str) and d["cwd"].strip():
            project_path = d["cwd"].strip()

        def make(event_type, ev_role, body=None, tool=None, suffix="", by_person=True):
            nonlocal seq
            seq += 1
            return {
                "host": "workbuddy",
                "source_kind": "native_file",
                "time_quality": "native",
                "session_id": session_id,
                "seq": seq,
                "turn_key": None,
                "event_type": event_type,
                "role": ev_role,
                "occurred_at": ts,
                "project_path": project_path,
                "body": body or None,
                "tool": tool,
                "is_sidechain": sidechain,
                "is_automated": automated or not by_person,
                "source_uri": path,
                "source_locator": str(lineno),
                "native_key": "%s:%s%s" % (row_id, lineno, suffix),
            }

        if stype == "message" and role == "user":
            part = {}
            said = origin.workbuddy_user(d, _raw_text(d.get("content")), sidechain=sidechain, delivered=delivered, stats=part)
            count_strip(stats, "workbuddy", part)
            if said.text:
                automated = said.reason == "runner_prompt"
                if not said.by_person:
                    count(stats["ignored"], "workbuddy/%s" % said.reason)
                yield make("user_message", "user", said.text, by_person=said.by_person or said.reason == "sidechain")
            elif said.reason.startswith("tag:"):
                count(stats["ignored"], "workbuddy/host_injected/%s" % said.reason[4:])
            else:
                count(stats["ignored"], "workbuddy/empty_user_message")
        elif stype == "message" and role == "assistant":
            text = _raw_text(d.get("content")).strip()
            if text:
                yield make("assistant_message", "assistant", text)
            else:
                count(stats["ignored"], "workbuddy/empty_assistant_message")
        elif stype == "function_call":
            name = d.get("name")
            args = d.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except (ValueError, TypeError):
                    pass
            yield make(
                "tool_call",
                "assistant",
                tool={
                    "name": name,
                    "call_id": d.get("callId") or d.get("id"),
                    "target": tool_target(name, args),
                },
                suffix=":call",
            )
        elif stype == "function_call_result":
            out = d.get("output")
            out_len = len(out) if isinstance(out, str) else len(json.dumps(out, ensure_ascii=False)) if out is not None else 0
            yield make(
                "tool_result",
                "tool",
                tool={
                    "output_chars": out_len,
                    "ok": d.get("status") != "error",
                },
                suffix=":result",
            )
        elif stype in _IGNORED_TYPES or (stype == "message" and role == "system"):
            count(stats["ignored"], "workbuddy/%s" % (stype or "unknown"))
        else:
            count(stats["unmapped"], "workbuddy/%s/%s" % (stype, role))
