"""Codex rollout translator. Yields row dicts; replay.py adds hashes and batch fields."""
import json
import subprocess
from datetime import datetime

from adapters._common import (UnmappedRowType, count, count_strip, load_line, new_stats, note_generated,  # noqa: F401
                              origin, outcome, result_tool, unmapped)
from envelope import redact, tool_target

# Ignore list (WP-203 step 2). Counted by label, payload never read.
IGNORED_TOP = {"world_state", "token_usage_record", "inter_agent_communication_metadata"}
IGNORED_RESPONSE = {"reasoning", "agent_message", "additional_tools", "configuration_update"}
IGNORED_EVENT = {"token_count", "item_completed", "thread_settings_applied", "thread_goal_updated"}
MAPPED_TOP = {"session_meta", "turn_context", "response_item", "event_msg", "compacted"}
MAPPED_RESPONSE = {"message", "function_call", "custom_tool_call", "function_call_output",
                   "custom_tool_call_output", "web_search_call", "tool_search_call",
                   "tool_search_output", "image_generation_call", "compaction"}
MAPPED_EVENT = {"task_complete", "turn_aborted", "task_started"}

# Which user-role texts nobody typed: message_origin. They stay in the ledger (turns still anchor on them) but are
# marked is_automated so the handoff card and the host rollouts skip them.
CODEX_GENERATED_TAGS, CODEX_GENERATED_PREFIXES = origin.CODEX_TAGS, origin.CODEX_PREFIXES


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


class _Records:
    """What the CLI recorded about the commands, patches and MCP calls behind each tool call.

    ``item_completed`` rows carry the real exit code, which a code-mode script usually does not print. A row names its
    call directly, or belongs to the script that was running when it started. It can follow the call's own output
    (a command left running), so the file is read once ahead. With two scripts running at once a row counts for both:
    its success proves nothing extra, and its failure is left undecided."""
    KINDS = ('"CommandExecution"', '"FileChange"', '"McpToolCall"')

    def __init__(self, lines):
        self.names, self.sources, self.items, self.cells = {}, {}, {}, {}
        spans, rows = {}, []
        for _lineno, line in lines:
            if '_call' not in line and not ("item_completed" in line and any(k in line for k in self.KINDS)):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            p = d.get("payload") if isinstance(d, dict) and isinstance(d.get("payload"), dict) else {}
            kind, cid = p.get("type"), p.get("call_id")
            if kind in ("function_call", "custom_tool_call"):
                raw = p.get("arguments") if kind == "function_call" else p.get("input")
                self.names[cid], self.sources[cid] = p.get("name"), raw if isinstance(raw, str) else json.dumps(raw)
                if p.get("name") == "exec":
                    spans[cid] = [_ms(d.get("timestamp")), None]
            elif kind in ("function_call_output", "custom_tool_call_output"):
                self._close(cid, outcome.text_of(p.get("output")), _ms(d.get("timestamp")), spans)
            elif kind == "item_completed" and isinstance(p.get("item"), dict):
                if '"%s"' % p["item"].get("type") in self.KINDS:
                    started = p.get("started_at_ms")
                    rows.append((p["item"], started if isinstance(started, (int, float)) else _ms(d.get("timestamp"))))
        for item, started in rows:
            found = outcome.codex_item(item)
            if item.get("id") in self.names:
                self.items.setdefault(item["id"], []).append(found)
                continue
            owners = [c for c, (begin, end) in spans.items()
                      if begin is not None and started is not None and begin <= started and (end is None or started <= end)]
            if len(owners) > 1 and found.state != outcome.OK:
                found = outcome.Outcome(outcome.UNKNOWN, None, found.text)
            for c in owners:
                self.items.setdefault(c, []).append(found)

    def _close(self, cid, text, at, spans):
        cell = outcome.codex_cell(text)
        if cid in spans:
            if cell:
                self.cells[cell] = cid      # still running: a later ``wait`` reports its end
            else:
                spans[cid][1] = at
        elif self.names.get(cid) == "wait":
            args = outcome.as_json(self.sources.get(cid))
            owner = self.cells.get(str(args.get("cell_id"))) if isinstance(args, dict) else None
            if owner and not cell:
                spans[owner][1] = at
                self.sources[cid], self.items[cid] = self.sources[owner], self.items.setdefault(owner, [])

    def result(self, cid, output):
        """The wait that ends a script is judged by that script's own commands."""
        return outcome.codex(self.names.get(cid), output, self.sources.get(cid) or "", self.items.get(cid) or ())


def _ms(timestamp):
    try:
        return datetime.fromisoformat(str(timestamp).replace("Z", "+00:00")).timestamp() * 1000
    except ValueError:
        return None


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
    rollout = None      # what the first session_meta says; a copied history carries the parent's further down
    cwd = None
    current_turn = None
    seq = 0
    records = _Records(_lines(path))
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
            rollout = rollout or origin.CodexSession(p)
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
                part = {}
                said = origin.codex_user(p, _text_of(p.get("content")), rollout, turn_id=turn, stats=part)
                count_strip(stats, "codex", part)
                if not said.text:
                    count(stats["ignored"], "codex/injection_only_user_message")
                    continue
                yield make("user_message", "user", said.text, automated=bool(note_generated(said, "codex", stats)))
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
            chars = len(out) if isinstance(out, str) else 0 if out is None else len(json.dumps(out, ensure_ascii=False))
            cid = p.get("call_id")
            yield make("tool_result", "tool", tool=result_tool(records.result(cid, out), cid, chars, "codex",
                                                               records.names.get(cid), stats))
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
            found = outcome.Outcome({True: outcome.OK, False: outcome.FAILED}.get(_status_ok(p.get("status")), outcome.UNKNOWN))
            yield make("tool_result", "tool", tool=result_tool(found, p.get("call_id"), _jlen(p.get("tools")), "codex",
                                                               "tool_search", stats))
        elif ptype == "image_generation_call":
            yield make("tool_call", "assistant", tool={
                "name": "image_generation", "call_id": p.get("id"),
                "output_chars": _jlen(p.get("result")), "ok": _status_ok(p.get("status"))})
        elif ptype == "compaction":
            yield make("compaction", "system")
