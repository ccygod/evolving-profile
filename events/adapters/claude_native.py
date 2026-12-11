"""Claude Code native transcript translator."""
import json

from adapters._common import UnmappedRowType, count, load_line, new_stats, unmapped  # noqa: F401

from adapters import codex  # noqa: E402  (shared byte-level line splitter)
from envelope import classify_error, error_head, tool_target


IGNORED_ROWS = {"system", "attachment", "summary", "file-history-snapshot", "queue-operation",
                "progress", "custom-title", "ai-title", "last-prompt", "permission-mode",
                "atis-latch", "api-request", "api-request-shape", "api-request-blob", "agent-name",
                "cost-state", "mode", "file-history-delta", "tools-used", "pr-link", "relocated",
                "derived-from", "data-flow-records", "data-flow-incomplete"}
IGNORED_BLOCKS = {"thinking", "redacted_thinking", "image"}
MAPPED_BLOCKS = {"user": {"text", "tool_result"}, "assistant": {"text", "tool_use"}}


def _block_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return "" if content is None else json.dumps(content, ensure_ascii=False)


def parse(path, strict=False, stats=None):
    stats = new_stats(stats)
    seq = 0
    last_prompt = None
    with open(path, "rb") as fh:
        data = fh.read()
    if True:
        for lineno, line in codex._split(data):
            d = load_line(line, path, lineno, stats)
            if d is None:
                continue
            typ = d.get("type")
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
            turn = d.get("promptId") if typ == "user" else last_prompt
            if typ == "assistant" and d.get("promptId"):
                turn = d["promptId"]
            uuid = d.get("uuid")

            def make(event_type, role, idx, body=None, tool=None):
                nonlocal seq
                seq += 1
                return {
                    "host": "claude-code", "source_kind": "native_file", "time_quality": "native",
                    "session_id": d.get("sessionId"), "seq": seq, "turn_key": turn,
                    "event_type": event_type, "role": role, "occurred_at": d.get("timestamp"),
                    "project_path": d.get("cwd"), "body": body or None, "tool": tool,
                    "is_sidechain": bool(d.get("isSidechain")), "source_uri": path,
                    "source_locator": str(lineno), "native_key": "%s:%d" % (uuid, idx),
                }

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
                    yield make("user_message", "user", idx, txt)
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
