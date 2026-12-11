"""EP self-stored transcript translator (claude-code/transcripts, trae/transcripts). Rows: {role, content}."""
import json
import os

from adapters import codex
from adapters._common import count, load_line, new_stats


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
            res = classify_line(d.get("role"), d.get("content"))
            if res is None:
                count(stats["unmapped"], "transcript/role=%s" % d.get("role"))
                continue
            et, role, body, tool = res
            seq += 1
            yield {
                "host": host, "source_kind": "ep_transcript", "time_quality": "unknown",
                "session_id": session_id, "seq": seq, "turn_key": None,
                "event_type": et, "role": role, "occurred_at": None,
                "project_path": None, "body": body or None, "tool": tool,
                "is_sidechain": False, "source_uri": path, "source_locator": str(lineno),
                "native_key": str(lineno),
            }
