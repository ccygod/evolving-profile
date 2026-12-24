"""Claude Code native transcript translator."""
import json
import os

from adapters._common import (UnmappedRowType, count, count_strip, load_line, new_stats, observed_blocks, origin,  # noqa: F401
                              unmapped)

from adapters import codex  # noqa: E402  (shared byte-level line splitter)
from envelope import classify_error, error_head, tool_target


IGNORED_ROWS = {"system", "attachment", "summary", "file-history-snapshot", "queue-operation",
                "progress", "custom-title", "ai-title", "last-prompt", "permission-mode",
                "atis-latch", "api-request", "api-request-shape", "api-request-blob", "agent-name",
                "cost-state", "mode", "file-history-delta", "tools-used", "pr-link", "relocated",
                "derived-from", "data-flow-records", "data-flow-incomplete"}
IGNORED_BLOCKS = {"thinking", "redacted_thinking", "image"}

def _user_text_of(d):
    msg = d.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _user_texts(lines):
    for _lineno, line in lines:
        try:
            d = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(d, dict) and d.get("type") == "user" and not d.get("isMeta"):
            yield _user_text_of(d)


MAPPED_BLOCKS = {"user": {"text", "tool_result"}, "assistant": {"text", "tool_use"}}


def _block_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return "" if content is None else json.dumps(content, ensure_ascii=False)


def _stream_lines(path, size):
    """codex._split without loading the file: b'\\n' separated, numbered from 1, no trailing empty line."""
    done = 0
    with open(path, "rb") as fh:
        for n, raw in enumerate(fh, 1):
            raw = raw[:size - done]
            if not raw:
                return
            done += len(raw)
            yield n, raw.rstrip(b"\n").decode("utf-8", errors="replace")


def parse(path, strict=False, stats=None):
    stats = new_stats(stats)
    seq = 0
    last_prompt = None
    # Two streamed passes instead of the whole file (100-200 MB for a long session) held three times over.
    # Both stop at the size seen first, so a transcript still being written gives both the same lines.
    size = os.path.getsize(path)
    delivered = observed_blocks(_user_texts(_stream_lines(path, size)))
    own_session = os.path.splitext(os.path.basename(path))[0]
    if True:
        boundary_pending = False
        for lineno, line in _stream_lines(path, size):
            d = load_line(line, path, lineno, stats)
            if d is None:
                continue
            typ = d.get("type")
            if (typ == "system" and d.get("subtype") == "compact_boundary") or isinstance(d.get("compactMetadata"), dict):
                boundary_pending = True
            if typ == "attachment":
                # What the person typed while the assistant was working; the desktop converter reads the same row.
                queued = d.get("attachment") if isinstance(d.get("attachment"), dict) else {}
                if queued.get("type") == "queued_command" and not d.get("isMeta"):
                    typed = origin.claude_user(d, _block_text(queued.get("prompt")), own_session=own_session, delivered=delivered)
                    if not typed.by_person:
                        count(stats["ignored"], "claude/queued/%s" % typed.reason)  # notifications and agent reports
                        continue
                    typ, d = "user", {**d, "message": {"content": typed.text}}
            if typ in IGNORED_ROWS:
                count(stats["ignored"], typ)
                continue
            if d.get("isMeta") is True or d.get("isSidechain") is True:
                count(stats["ignored"], "claude/meta_or_sidechain")
                continue
            if typ not in ("user", "assistant"):
                # Claude Code keeps adding bookkeeping rows (routing, ownership, cost...).
                # Rows that carry no message cannot hold conversation content, so count
                # them as metadata; only an unknown row with a message is a real gap.
                if "message" in d:
                    unmapped(str(typ), path, lineno, strict, stats)
                else:
                    count(stats["ignored"], "claude/metadata/%s" % typ)
                continue
            msg = d.get("message") or {}
            content = msg.get("content")
            if typ == "user":
                last_prompt = d.get("promptId") or last_prompt
            turn = (d.get("promptId") or (last_prompt if "attachment" in d else None)) if typ == "user" else last_prompt
            if typ == "assistant" and d.get("promptId"):
                turn = d["promptId"]
            uuid = d.get("uuid")
            adjacent_to_boundary, boundary_pending = boundary_pending, False

            def make(event_type, role, idx, body=None, tool=None, automated=False):
                nonlocal seq
                seq += 1
                row = {
                    "host": "claude-code", "source_kind": "native_file", "time_quality": "native",
                    "session_id": d.get("sessionId"), "seq": seq, "turn_key": turn,
                    "event_type": event_type, "role": role, "occurred_at": d.get("timestamp"),
                    "project_path": d.get("cwd"), "body": body or None, "tool": tool,
                    "is_sidechain": bool(d.get("isSidechain")), "source_uri": path,
                    "source_locator": str(lineno), "native_key": "%s:%d" % (uuid, idx),
                }
                if automated:
                    row["is_automated"] = True
                return row

            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            if not isinstance(content, list):
                continue
            for idx, b in enumerate(content):
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt in IGNORED_BLOCKS:
                    count(stats["ignored"], "%s/%s" % (typ, bt))
                    continue
                if bt not in MAPPED_BLOCKS[typ]:
                    unmapped("%s/%s" % (typ, bt), path, lineno, strict, stats)
                    continue
                if typ == "user" and bt == "text":
                    txt = str(b.get("text") or "").strip()
                    if not txt:
                        count(stats["ignored"], "claude/empty_user_text")
                        continue
                    part = {}
                    said = origin.claude_user(d, txt, own_session=own_session, delivered=delivered,
                                              after_boundary=adjacent_to_boundary, stats=part)
                    count_strip(stats, "claude", part)
                    if said.reason == "unclosed_host_block":
                        count(stats["ignored"], "claude/WARN_unclosed_host_block_kept")
                    if not said.text:
                        count(stats["ignored"], "claude/empty_user_text")
                    elif said.reason in ("compact_summary", "task_notification"):
                        count(stats["ignored"], "claude/%s" % said.reason)
                    elif said.reason in ("hand_back", "peer_message"):
                        yield make("assistant_message", "assistant", idx, said.text)
                    else:
                        if not said.by_person:   # kept: the work ledger still sees the turn
                            count(stats["ignored"], "claude/host_generated_user/%s" % said.reason)
                        yield make("user_message", "user", idx, said.text, automated=not said.by_person)
                elif typ == "user" and bt == "tool_result":
                    text = _block_text(b.get("content"))
                    ok = not bool(b.get("is_error"))
                    tool = {"call_id": b.get("tool_use_id"), "output_chars": len(text), "ok": ok}
                    if not ok:
                        tool["error_class"] = classify_error(text)
                        tool["error_head"] = error_head(text)
                    yield make("tool_result", "tool", idx, tool=tool)
                elif typ == "assistant" and bt == "text":
                    yield make("assistant_message", "assistant", idx, b.get("text"))
                elif typ == "assistant" and bt == "tool_use":
                    inp = b.get("input")
                    tool = {"name": b.get("name"), "call_id": b.get("id"),
                            "target": tool_target(b.get("name"), inp),
                            "input_chars": len(json.dumps(inp, ensure_ascii=False))}
                    yield make("tool_call", "assistant", idx, tool=tool)
