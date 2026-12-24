"""Claude Code native transcript translator."""
import json
import os

from adapters._common import UnmappedRowType, count, load_line, new_stats, unmapped  # noqa: F401

from adapters import codex  # noqa: E402  (shared byte-level line splitter)
from envelope import classify_error, error_head, tool_target


IGNORED_ROWS = {"system", "attachment", "summary", "file-history-snapshot", "queue-operation",
                "progress", "custom-title", "ai-title", "last-prompt", "permission-mode",
                "atis-latch", "api-request", "api-request-shape", "api-request-blob", "agent-name",
                "cost-state", "mode", "file-history-delta", "tools-used", "pr-link", "relocated",
                "derived-from", "data-flow-records", "data-flow-incomplete"}
IGNORED_BLOCKS = {"thinking", "redacted_thinking", "image"}
COMPACT_SUMMARY_PREFIX = "This session is being continued from a previous conversation"


def _load_block_strip():
    """按路径加载 host-adapter/lib/host_block_strip.py（events 与 host-adapter 分开安装）；取不到返回 None，调用方不剥。"""
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, "..", "..", "host-adapter", "lib", "host_block_strip.py"),
                 os.path.join(here, "..", "..", "runtime", "host-adapter", "lib", "host_block_strip.py"),
                 os.path.expanduser("~/.evolving-profile/runtime/host-adapter/lib/host_block_strip.py")):
        if os.path.isfile(path):
            try:
                spec = importlib.util.spec_from_file_location("ep_host_block_strip_claude_native", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                if hasattr(module, "Delivered"):
                    return module
            except Exception:  # noqa: BLE001
                continue
    return None


_BLOCK_STRIP = _load_block_strip()


def _is_task_notification(text):
    return (text.startswith("<task-notification>") and "<task-id>" in text
            and ("<status>" in text or "<event>" in text) and "</task-notification>" in text)


def _is_subagent_hand_back(text):
    return ((text.startswith("Another Claude session sent a message:") and "<agent-message " in text and "[Subagent hand-back]" in text)
            or (text.startswith("<agent-message ") and "[Subagent hand-back]" in text))


def _user_text_of(d):
    msg = d.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _build_delivered(lines):
    """本会话送达记录：同一转录里用户条目开头位置的注入块（注入总在最前面）。"""
    if _BLOCK_STRIP is None:
        return None
    delivered = _BLOCK_STRIP.Delivered()
    for _lineno, line in lines:
        try:
            d = json.loads(line)
        except (ValueError, TypeError):  # noqa: BLE001
            continue
        if isinstance(d, dict) and d.get("type") == "user" and not d.get("isMeta"):
            delivered.observe_leading(_user_text_of(d))
    return delivered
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
    delivered = _build_delivered(_stream_lines(path, size))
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
                    typed = _block_text(queued.get("prompt")).strip()
                    if typed.startswith("<") and not typed.startswith("<pasted_content"):
                        count(stats["ignored"], "claude/queued_host_block")  # notifications and agent reports
                        continue
                    typ, d = "user", {**d, "message": {"content": typed}}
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
                    # 用户角色不等于用户写的：先剥开头的宿主/EP 注入块（中段的块只剥对上送达记录的），再认信封与续接摘要
                    if _BLOCK_STRIP is not None:
                        part = {}
                        txt = _BLOCK_STRIP.strip_host_blocks(txt, delivered=delivered, stats=part).strip()
                        for key, value in part.items():
                            if value:
                                count(stats["ignored"], "claude/host_blocks/%s" % key, value)
                        if txt and _BLOCK_STRIP.has_unclosed_leading_block(txt):
                            count(stats["ignored"], "claude/WARN_unclosed_host_block_kept")
                    if not txt:
                        count(stats["ignored"], "claude/empty_user_text")
                        continue
                    flag = d.get("isCompactSummary")
                    summary = (flag is True) if flag is not None else (txt.startswith(COMPACT_SUMMARY_PREFIX) and adjacent_to_boundary)
                    if summary:
                        count(stats["ignored"], "claude/compact_summary")
                        continue
                    if _is_task_notification(txt):
                        count(stats["ignored"], "claude/host_envelope/task_notification")
                        continue
                    if _is_subagent_hand_back(txt):
                        yield make("assistant_message", "assistant", idx, txt)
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
