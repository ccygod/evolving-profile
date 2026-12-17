"""EP self-stored transcript translator (claude-code/transcripts, trae/transcripts). Rows: {role, content}."""
import json
import os

from adapters import codex
from adapters._common import clean_user_text, count, load_line, new_stats


def classify_line(role, content):
    """Return (event_type, row_role, body, tool) for one {role, content} message."""
    content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    if content.startswith("[tool_call"):
        head = content.split("]", 1)[0].lstrip("[").split()
        name = head[1] if len(head) > 1 else None
        return "tool_call", "assistant", None, {"name": name, "input_chars": len(content)}
    if content.startswith("[tool_result"):
        return "tool_result", "tool", None, {"output_chars": len(content), "ok": None}
    if role == "user":
        return "user_message", "user", content, None
    if role == "assistant":
        return "assistant_message", "assistant", content, None
    return None


def clean_message(role, content, host, stats):
    """classify_line plus the shared user-role treatment (strip leading EP blocks, flag host-generated texts).

    Returns (event_type, row_role, body, tool, automated), None for an unmapped role, or False when the user
    text was nothing but injected blocks (the caller drops the row; counted in ``stats``)."""
    res = classify_line(role, content)
    if res is None:
        return None
    et, row_role, body, tool = res
    automated = False
    if et == "user_message":
        body, kind = clean_user_text(body, host, stats)
        if body is None:
            return False
        automated = bool(kind)
    return et, row_role, body, tool, automated


def parse(path, host, stats=None):
    stats = new_stats(stats)
    session_id = os.path.splitext(os.path.basename(path))[0]
    seq = 0
    with open(path, "rb") as fh:
        data = fh.read()
    if True:
        for lineno, line in codex._split(data):
            d = load_line(line, path, lineno, stats)
            if d is None:
                continue
            if not isinstance(d, dict):
                count(stats["unmapped"], "transcript/non_object")
                continue
            res = clean_message(d.get("role"), d.get("content"), host, stats)
            if res is None:
                count(stats["unmapped"], "transcript/role=%s" % d.get("role"))
                continue
            if res is False:
                continue
            et, role, body, tool, automated = res
            seq += 1
            row = {
                "host": host, "source_kind": "ep_transcript", "time_quality": "unknown",
                "session_id": session_id, "seq": seq, "turn_key": None,
                "event_type": et, "role": role, "occurred_at": None,
                "project_path": None, "body": body or None, "tool": tool,
                "is_sidechain": False, "source_uri": path, "source_locator": str(lineno),
                "native_key": str(lineno),
            }
            if automated:
                row["is_automated"] = True
            yield row
