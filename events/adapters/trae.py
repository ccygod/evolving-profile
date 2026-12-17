"""Trae hook-record translator (trae/raw/DATE.jsonl and trae/tool-events/SESSION.jsonl)."""
import json
import os

from adapters import codex
from adapters._common import clean_user_text, count, load_line, new_stats
from envelope import redact, tool_target


def parse(path, stats=None):
    stats = new_stats(stats)
    kind = os.path.basename(os.path.dirname(path))
    fname = os.path.basename(path)
    seq = 0
    with open(path, "rb") as fh:
        data = fh.read()
    if True:
        for lineno, line in codex._split(data):
            d = load_line(line, path, lineno, stats)
            if d is None:
                continue
            if not isinstance(d, dict):
                count(stats["unmapped"], "trae_%s/non_object" % kind)
                continue
            ts = d.get("ts")
            if kind == "tool-events":
                session_id = d.get("session_id")
                cwd = None
            else:
                raw = d.get("raw") if isinstance(d.get("raw"), dict) else {}
                session_id = raw.get("session_id") or raw.get("sessionId")
                cwd = raw.get("cwd") or raw.get("workspaceFolder")

            def make(event_type, role, body=None, tool=None, suffix="", automated=False):
                nonlocal seq
                seq += 1
                row = {
                    "host": "trae", "source_kind": "hook_live", "time_quality": "hook",
                    "session_id": session_id, "seq": seq, "turn_key": None,
                    "event_type": event_type, "role": role, "occurred_at": ts,
                    "project_path": cwd, "body": body or None, "tool": tool,
                    "is_sidechain": False, "source_uri": path, "source_locator": str(lineno),
                    "native_key": "%s:%s%s" % (fname, lineno, suffix),
                }
                if automated:
                    row["is_automated"] = True
                return row

            if kind == "tool-events":
                tool = {"name": d.get("tool_name"), "call_id": d.get("tool_use_id"),
                        "target": redact(d.get("input_head"))[:500], "input_chars": d.get("input_chars")}
                yield make("tool_call", "assistant", tool=tool, suffix=":call")
                if "ok" in d:
                    yield make("tool_result", "tool", suffix=":result",
                               tool={"call_id": d.get("tool_use_id"), "output_chars": d.get("output_chars"),
                                     "ok": d.get("ok")})
                continue
            ev = d.get("event")
            if ev == "session":
                yield make("session_start", "system")
            elif ev == "recall":
                prompt = raw.get("prompt")
                if isinstance(prompt, str):
                    # The hook payload can carry what the host assembled, not only what was typed.
                    prompt, generated = clean_user_text(prompt, "trae", stats)
                    if prompt is None:
                        continue
                    yield make("user_message", "user", prompt, automated=bool(generated))
                else:
                    yield make("user_message", "user", prompt)
            elif ev == "posttool":
                name = raw.get("toolName")
                resp = raw.get("toolResponse") if isinstance(raw.get("toolResponse"), dict) else {}
                yield make("tool_call", "assistant", suffix=":call",
                           tool={"name": name, "target": tool_target(name, raw.get("toolInput"))})
                yield make("tool_result", "tool", suffix=":result",
                           tool={"output_chars": resp.get("bytes"), "ok": resp.get("success")})
            elif ev == "retain":
                # Trae's Stop hook carries the turn's final answer; it was dropped, so the ledger held
                # 264 Trae requests and 8 answers (2026-12-10). Redacted like every other body.
                answer = raw.get("last_assistant_message")
                if isinstance(answer, str) and answer.strip():
                    yield make("assistant_message", "assistant", redact(answer), suffix=":answer")
                yield make("turn_end", "system")
            elif ev == "precompact":
                yield make("compaction", "system")
            else:
                count(stats["unmapped"], "trae_raw/%s" % ev)
