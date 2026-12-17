"""Codex rollout translator. Yields row dicts; replay.py adds hashes and batch fields."""
import json
import re
import subprocess

from adapters._common import UnmappedRowType, clean_user_text, count, load_line, new_stats, unmapped  # noqa: F401
from envelope import classify_error, error_head, redact, tool_target

_EXIT_RE = re.compile(r"[Ee]xit code:? (\d+)")

# Ignore list (WP-203 step 2). Counted by label, payload never read.
IGNORED_TOP = {"world_state", "token_usage_record", "inter_agent_communication_metadata"}
IGNORED_RESPONSE = {"reasoning", "agent_message", "additional_tools", "configuration_update"}
IGNORED_EVENT = {"token_count", "item_completed", "thread_settings_applied", "thread_goal_updated"}
MAPPED_TOP = {"session_meta", "turn_context", "response_item", "event_msg", "compacted"}
MAPPED_RESPONSE = {"message", "function_call", "custom_tool_call", "function_call_output",
                   "custom_tool_call_output", "web_search_call", "tool_search_call",
                   "tool_search_output", "image_generation_call", "compaction"}
MAPPED_EVENT = {"task_complete", "turn_aborted", "task_started"}

# Codex hands these to the model with role=user although nobody typed them (structure seen in real rollouts:
# environment/plugin/app/browser context blocks, automation heartbeats, hook prompts, abort and subagent
# notices, delegated tasks, skill bodies, the AGENTS.md block, the auto-review prompt). They stay in the ledger
# (turns still anchor on them) but are marked is_automated so the handoff card and the host rollouts skip them.
# Names ending in "_" are prefixes. <send_user_message_question_reply> is the user's own answer in an envelope:
# not listed.
CODEX_GENERATED_TAGS = ("environment_context", "external_codex_apps_", "recommended_plugins", "heartbeat",
                        "in-app-browser-context", "hook_prompt", "turn_aborted", "subagent_notification",
                        "codex_internal_context", "codex_delegation", "skill", "user_instructions")
CODEX_GENERATED_PREFIXES = ("# AGENTS.md instructions", "The following is the Codex agent history")


def _split(data):
    """Split on b'\\n' only (str.splitlines would also cut at U+2028/U+2029 inside JSON strings)."""
    parts = data.split(b"\n")
    if parts and parts[-1] == b"":
        parts.pop()
    for n, raw in enumerate(parts, 1):
        yield n, raw.decode("utf-8", errors="replace")


def _lines(path):
    if path.endswith(".zst"):
        data = subprocess.run(["/opt/homebrew/bin/zstd", "-dc", path], capture_output=True, check=True).stdout
    else:
        with open(path, "rb") as fh:
            data = fh.read()
    yield from _split(data)


def _text_of(content):
    if isinstance(content, str):
        return content
    return "".join(b["text"] for b in content or [] if isinstance(b, dict) and isinstance(b.get("text"), str))


def _output_text(output):
    if isinstance(output, str):
        return output
    return "" if output is None else json.dumps(output, ensure_ascii=False)


def _exit_code(output):
    obj = output
    if isinstance(output, str):
        try:
            obj = json.loads(output)
        except ValueError:
            obj = None
    if isinstance(obj, dict):
        if isinstance(obj.get("exit_code"), int):
            return obj["exit_code"]
        md = obj.get("metadata")
        if isinstance(md, dict) and isinstance(md.get("exit_code"), int):
            return md["exit_code"]
    m = _EXIT_RE.search(_output_text(output))
    return int(m.group(1)) if m else None


def _status_ok(status):
    if status == "completed":
        return True
    if status in ("failed", "error", "incomplete"):
        return False
    return None


def _jlen(x):
    return len(x) if isinstance(x, str) else len(json.dumps(x if x is not None else "", ensure_ascii=False))


def parse(path, strict=False, stats=None):
    stats = new_stats(stats)
    session_id = None
    cwd = None
    current_turn = None
    seq = 0
    for lineno, line in _lines(path):
        d = load_line(line, path, lineno, stats)
        if d is None:
            continue
        typ = d.get("type")
        p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        ts = d.get("timestamp")
        ordinal = d.get("ordinal", lineno)
        ptype = p.get("type") if typ in ("response_item", "event_msg") else None
        label = typ if ptype is None else "%s/%s" % (typ, ptype)

        # --- ignore list / unlisted types (nothing below reads the payload of these)
        if typ in IGNORED_TOP or (typ == "response_item" and ptype in IGNORED_RESPONSE) \
                or (typ == "event_msg" and ptype in IGNORED_EVENT):
            count(stats["ignored"], label)
            continue
        if typ == "response_item" and ptype == "message":
            if p.get("role") == "developer":
                count(stats["ignored"], "response_item/message:role=developer")
                continue
            if p.get("role") not in ("user", "assistant"):
                unmapped("response_item/message:role=%s" % p.get("role"), path, lineno, strict, stats)
                continue
        elif (typ not in MAPPED_TOP
              or (typ == "response_item" and ptype not in MAPPED_RESPONSE)
              or (typ == "event_msg" and ptype not in MAPPED_EVENT)):
            unmapped(label, path, lineno, strict, stats)
            continue

        turn = (p.get("turn_id") or (p.get("internal_chat_message_metadata_passthrough") or {}).get("turn_id")
                or current_turn)

        def make(event_type, role, body=None, tool=None, automated=False):
            nonlocal seq
            seq += 1
            row = {
                "host": "codex", "source_kind": "native_file", "time_quality": "native",
                "session_id": session_id, "seq": seq, "turn_key": turn,
                "event_type": event_type, "role": role, "occurred_at": ts,
                "project_path": cwd, "body": body or None, "tool": tool,
                "is_sidechain": False, "source_uri": path, "source_locator": str(lineno),
                "native_key": "%s:%s" % (ordinal, event_type),
            }
            if automated:
                row["is_automated"] = True
            return row

        if typ == "session_meta":
            session_id = p.get("session_id") or p.get("id")
            cwd = p.get("cwd") or cwd
            yield make("session_start", "system")
            continue
        if typ == "turn_context":
            cwd = p.get("cwd") or cwd
            continue
        if session_id is None:
            continue
        if typ == "compacted":
            yield make("compaction", "system")
        elif typ == "event_msg":
            if ptype == "task_started":
                if p.get("turn_id"):
                    current_turn = p["turn_id"]
            elif ptype == "task_complete":
                yield make("assistant_final", "assistant", p.get("last_agent_message"))
                yield make("turn_end", "system")
            elif ptype == "turn_aborted":
                yield make("turn_abort", "system")
        elif ptype == "message":
            if p["role"] == "user":
                text, kind = clean_user_text(_text_of(p.get("content")), "codex", stats,
                                             CODEX_GENERATED_TAGS, CODEX_GENERATED_PREFIXES)
                if text is None:
                    continue
                yield make("user_message", "user", text, automated=bool(kind))
            else:
                yield make("assistant_message", p["role"], _text_of(p.get("content")))
        elif ptype in ("function_call", "custom_tool_call"):
            raw = p.get("arguments") if ptype == "function_call" else p.get("input")
            inp = raw
            if isinstance(raw, str):
                try:
                    inp = json.loads(raw)
                except ValueError:
                    inp = raw
            yield make("tool_call", "assistant", tool={
                "name": p.get("name"), "call_id": p.get("call_id"),
                "target": tool_target(p.get("name"), inp), "input_chars": _jlen(raw)})
        elif ptype in ("function_call_output", "custom_tool_call_output"):
            out = p.get("output")
            text = _output_text(out)
            code = _exit_code(out)
            ok = None if code is None else code == 0
            tool = {"call_id": p.get("call_id"), "output_chars": len(text), "ok": ok,
                    "exit_code": code, "error_class": None}
            if ok is False:
                tool["error_class"] = classify_error(text)
                tool["error_head"] = error_head(text)
            yield make("tool_result", "tool", tool=tool)
        elif ptype == "web_search_call":
            act = p.get("action") if isinstance(p.get("action"), dict) else {}
            tgt = act.get("query") or act.get("url") or act.get("type") or ""
            yield make("tool_call", "assistant", tool={
                "name": "web_search", "target": redact(str(tgt))[:500], "ok": _status_ok(p.get("status"))})
        elif ptype == "tool_search_call":
            args = p.get("arguments")
            yield make("tool_call", "assistant", tool={
                "name": "tool_search", "call_id": p.get("call_id"),
                "target": tool_target("tool_search", args), "input_chars": _jlen(args)})
        elif ptype == "tool_search_output":
            yield make("tool_result", "tool", tool={
                "call_id": p.get("call_id"), "output_chars": _jlen(p.get("tools")),
                "ok": _status_ok(p.get("status"))})
        elif ptype == "image_generation_call":
            yield make("tool_call", "assistant", tool={
                "name": "image_generation", "call_id": p.get("id"),
                "output_chars": _jlen(p.get("result")), "ok": _status_ok(p.get("status"))})
        elif ptype == "compaction":
            yield make("compaction", "system")
