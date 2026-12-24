"""Shared helpers for the native-file translators (counting, bad lines)."""
import importlib.util
import json
import os

from envelope import classify_error, error_head


class UnmappedRowType(RuntimeError):
    """Raised only with strict=True (unit tests); normally unmapped types are counted."""


def new_stats(stats):
    stats = stats if stats is not None else {}
    stats.setdefault("ignored", {})
    stats.setdefault("unmapped", {})
    stats.setdefault("bad_lines", {})   # path -> [physical line numbers]
    stats.setdefault("lines_read", 0)
    stats.setdefault("unknown_outcomes", {})   # "host/tool" -> results in a format tool_outcome.py does not know
    return stats


def count(table, label, n=1):
    table[label] = table.get(label, 0) + n


def load_line(line, path, lineno, stats):
    """Return the parsed JSON object, or None for blank/bad lines (bad ones are counted)."""
    stats["lines_read"] += 1
    line = line.strip()
    if not line:
        return None
    try:
        return json.loads(line)
    except ValueError:
        stats["bad_lines"].setdefault(path, []).append(lineno)
        return None


def unmapped(label, path, lineno, strict, stats):
    if strict:
        raise UnmappedRowType("%s at %s:%d" % (label, path, lineno))
    count(stats["unmapped"], label)


# ---------------------------------------------------------------------------------------------
# Who said a user-role message is decided in host-adapter/lib/message_origin.py, shared with the desktop
# converter and the ledger bridge (events/ is installed apart from host-adapter/, so it is loaded by path).
# ---------------------------------------------------------------------------------------------
def load_message_origin(paths=None, name="message_origin"):
    """The shared module. Missing or broken it is an error: a second set of rules here is what made fixes miss a chain."""
    here = os.path.dirname(os.path.abspath(__file__))
    file = name + ".py"
    for path in paths or (os.path.join(here, "..", "..", "host-adapter", "lib", file),
                          os.path.join(here, "..", "..", "runtime", "host-adapter", "lib", file),
                          os.path.expanduser("~/.evolving-profile/runtime/host-adapter/lib/" + file)):
        if os.path.isfile(path):
            spec = importlib.util.spec_from_file_location("ep_" + name, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise ImportError("host-adapter/lib/%s is not installed next to events/" % file)


origin = load_message_origin()
outcome = load_message_origin(name="tool_outcome")   # whether a tool call succeeded, one reader per host


def result_tool(found, call_id, output_chars, host, name, stats):
    """Tool fields of a tool_result event from a tool_outcome.Outcome; unknown formats are counted per tool."""
    tool = {"call_id": call_id, "output_chars": output_chars, "ok": found.ok, "exit_code": found.exit_code,
            "error_class": None, "outcome": found.state}
    if found.state == outcome.FAILED:
        tool["error_class"] = classify_error(found.text)
        tool["error_head"] = error_head(found.text)
    elif found.state in outcome.UNDECIDED:
        tool["error_class"] = found.state
    elif found.state == outcome.UNKNOWN:
        count(stats["unknown_outcomes"], "%s/%s" % (host, name))
    return tool


def count_strip(stats, host, part):
    """Blocks and characters removed go into the run's counts; never the text."""
    for key, value in part.items():
        if value:
            count(stats["ignored"], "%s/host_blocks/%s" % (host, key), value)


def observed_blocks(texts):
    """The session's record of injected blocks: those at the head of a user entry (where hosts put them)."""
    delivered = origin.strip.Delivered()
    for text in texts:
        delivered.observe_leading(text)
    return delivered


def clean_user_text(text, host, stats, tags=(), prefixes=()):
    """Shared treatment of a user-role text the host recorded nothing about. Returns (text_or_None, kind_or_None).

    Injected blocks at the start are stripped. Nothing left -> (None, None), counted. A host-generated structure
    is returned as ``kind`` so the caller marks the event ``is_automated`` (kept, not dropped: the work ledger
    still sees the turn)."""
    part = {}
    found = origin.text_origin(text, tags=tags, prefixes=prefixes, stats=part)
    count_strip(stats, host, part)
    if not found.text:
        count(stats["ignored"], "%s/injection_only_user_message" % host)
        return None, None
    return found.text, note_generated(found, host, stats)


def note_generated(found, host, stats):
    """The reason a text is not a person's (counted), or None."""
    if found.by_person:
        return None
    label = found.reason if found.reason == "unclosed_host_block" else "host_generated_user/" + found.reason
    count(stats["ignored"], "%s/%s" % (host, label))
    return found.reason
