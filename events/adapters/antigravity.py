"""Antigravity native transcript translator (~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript[_full].jsonl).

Both files hold the same lines in the same order, so event ids (step index + line number) do not depend on which is read;
only transcript.jsonl cuts long text. replay.py prefers the full one."""
import json
import os
import re

from adapters import codex
from adapters._common import count, count_strip, load_line, new_stats, note_generated, origin, outcome, result_tool
from envelope import tool_target


def _tool_args(tc):
    """Antigravity stores call args under ``args`` with JSON-encoded string values
    (e.g. ``{"Path": "\\"/Users/..\\""}``); older builds used ``arguments``."""
    args = tc.get("args")
    if args is None:
        args = tc.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, TypeError):
            return args
    if not isinstance(args, dict):
        return args
    out = {}
    for k, v in args.items():
        if isinstance(v, str) and v[:1] in ('"', '{', '['):
            try:
                v = json.loads(v)
            except (ValueError, TypeError):
                pass
        out[k] = v
    return out


_FILE_TOOLS = ("write_file", "edit_file", "multi_edit_file", "delete_file")


def _tool_name(tc, args):
    name = tc.get("name")
    if name == "call_mcp_tool" and isinstance(args, dict) and args.get("ToolName"):
        return "mcp__%s__%s" % (args.get("ServerName") or "unknown", args["ToolName"])
    return name


def _tool_input(name, args):
    if isinstance(args, dict) and str(name).startswith("mcp__") and "Arguments" in args:
        return args["Arguments"]
    if name in _FILE_TOOLS and isinstance(args, dict):
        path = args.get("Path") or args.get("TargetFile") or args.get("AbsolutePath")
        if isinstance(path, str) and path:
            return {"path": path}       # the target is the file, not a cut dump of the arguments
    return args


def _finished_tasks(lines):
    """{task id: Outcome} of background commands whose end the host reported later in the same transcript."""
    done = {}
    for _lineno, raw in lines:
        if "Task id " not in raw:
            continue
        try:
            d = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(d, dict) and d.get("type") == "SYSTEM_MESSAGE":
            found = outcome.antigravity_finished_task(str(d.get("content") or ""))
            if found:
                done.setdefault(*found)
    return done


def _session_id_from_path(path):
    parts = os.path.normpath(path).split(os.sep)
    if "brain" in parts:
        idx = parts.index("brain")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return os.path.splitext(os.path.basename(path))[0]


def _infer_project_path(lines):
    """Best-effort generic project directory inference from Antigravity tool_calls."""
    from collections import Counter
    import json

    counts = Counter()
    home = os.path.expanduser("~")
    # Tool, skill and app-data dirs are where the agent looks things up, not the user's project.
    skip_markers = ("/.gemini/", "/.evolving-profile/", "/.cache/", "/tmp/", "/var/", "/.codex/", "/.claude/",
                    "/.workbuddy/", "/.trae", "/.npm/", "/node_modules/", "/Library/", "/Applications/", "/opt/",
                    "/Downloads", "/Desktop/截屏", "/.Trash/")
    for _lineno, raw in lines:
        try:
            d = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(d, dict) or d.get("type") != "PLANNER_RESPONSE":
            continue
        for tc in d.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            args = _tool_args(tc)
            if not isinstance(args, dict):
                continue
            for key in ("Path", "TargetFile", "DirectoryPath", "Cwd", "SearchPath"):
                val = args.get(key)
                if not isinstance(val, str) or not val.startswith("/"):
                    continue
                if any(m in val for m in skip_markers):
                    continue
                p = os.path.dirname(val) if os.path.splitext(val)[1] else val
                # Normalize to depth <= 3 under $HOME if inside $HOME
                if p.startswith(home + "/"):
                    rel = p[len(home) + 1 :].split("/")
                    if len(rel) >= 2 and rel[0] in ("Projects", "Documents", "Code", "Workspace", "Repos", "dev", "src"):
                        # e.g. ~/Projects/<proj> or ~/Documents/Codex/2026-11-18/<proj>
                        if len(rel) >= 4 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", rel[2]):
                            p = os.path.join(home, *rel[:4])
                        else:
                            p = os.path.join(home, *rel[:2])
                counts[p] += 1
    return counts.most_common(1)[0][0] if counts else None


def _has_real_user_input(lines):
    """Return True if the transcript has at least one non-empty USER_INPUT (excludes subagents)."""
    for _lineno, raw in lines:
        try:
            d = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(d, dict) and d.get("type") == "USER_INPUT":
            content = d.get("content")
            if isinstance(content, str) and origin.antigravity_request(content):
                return True
    return False


def parse(path, stats=None):
    stats = new_stats(stats)
    session_id = _session_id_from_path(path)
    seq = 0
    with open(path, "rb") as fh:
        data = fh.read()
    all_lines = list(codex._split(data))
    if not _has_real_user_input(all_lines):
        count(stats["ignored"], "antigravity/subagent_no_user_input")
        return
    inferred_project_path = _infer_project_path(all_lines)
    finished = _finished_tasks(all_lines)
    waiting = []        # (call id, tool name) still without a result; results come one per call, in call order
    for lineno, line in all_lines:
        d = load_line(line, path, lineno, stats)
        if d is None:
            continue
        if not isinstance(d, dict):
            count(stats["unmapped"], "antigravity/non_object")
            continue
        ts = d.get("created_at")
        step_index = d.get("step_index", lineno)
        stype = d.get("type")
        source = d.get("source")

        def make(event_type, role, body=None, tool=None, suffix="", automated=False):
            nonlocal seq
            seq += 1
            row = {
                "host": "antigravity",
                "source_kind": "native_file",
                "time_quality": "native",
                "session_id": session_id,
                "seq": seq,
                "turn_key": None,
                "event_type": event_type,
                "role": role,
                "occurred_at": ts,
                "project_path": inferred_project_path,
                "body": body or None,
                "tool": tool,
                "is_sidechain": False,
                "source_uri": path,
                "source_locator": str(lineno),
                "native_key": "%s:%s%s" % (step_index, lineno, suffix),
            }
            if automated:
                row["is_automated"] = True
            return row

        if stype == "USER_INPUT":
            content = d.get("content")
            if isinstance(content, str) and content.strip():
                if origin.antigravity_request(content):
                    part = {}
                    said = origin.antigravity_user(d, stats=part)
                    count_strip(stats, "antigravity", part)
                    if not said.text:
                        count(stats["ignored"], "antigravity/injection_only_user_message")
                    else:
                        yield make("user_message", "user", said.text, automated=bool(note_generated(said, "antigravity", stats)))
                else:
                    count(stats["ignored"], "antigravity/empty_user_input")
            else:
                count(stats["ignored"], "antigravity/empty_user_input")
        elif stype == "PLANNER_RESPONSE":
            tool_calls = d.get("tool_calls") if isinstance(d.get("tool_calls"), list) else []
            if tool_calls:
                waiting = []
            for idx, tc in enumerate(tool_calls):
                if not isinstance(tc, dict):
                    continue
                args = _tool_args(tc)
                name = _tool_name(tc, args)
                call_id = tc.get("id") or "step:%s:%s:%d" % (step_index, lineno, idx)
                waiting.append((call_id, name))
                yield make(
                    "tool_call",
                    "assistant",
                    tool={
                        "name": name,
                        "call_id": call_id,
                        "target": tool_target(name, _tool_input(name, args)),
                    },
                    suffix=":call:%d" % idx,
                )
            content = d.get("content")
            if isinstance(content, str) and content.strip():
                yield make("assistant_message", "assistant", content, suffix=":msg")
            elif not tool_calls:
                count(stats["ignored"], "antigravity/empty_planner_response")
        elif stype == "GENERIC" and source == "MODEL":
            content = d.get("content") or ""
            text = content if isinstance(content, str) else ""
            call_id, name = waiting.pop(0) if waiting else (None, None)
            found = outcome.antigravity(d.get("status"), name, text)
            if found.state == outcome.RUNNING:
                found = finished.get(outcome.antigravity_task_id(text), found)
            yield make("tool_result", "tool", suffix=":result",
                       tool=result_tool(found, call_id, len(text), "antigravity", name, stats))
        elif stype == "SYSTEM_MESSAGE":
            count(stats["ignored"], "antigravity/system_message")
        elif stype == "CHECKPOINT":
            count(stats["ignored"], "antigravity/checkpoint")
        elif stype == "ERROR_MESSAGE" and source == "SYSTEM":
            # Host-side API retry notices (timeouts, 503 capacity), not conversation.
            count(stats["ignored"], "antigravity/system_error")
        else:
            count(stats["unmapped"], "antigravity/%s/%s" % (stype, source))
