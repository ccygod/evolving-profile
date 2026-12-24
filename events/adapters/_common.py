"""Shared helpers for the native-file translators (counting, bad lines)."""
import importlib.util
import json
import os


class UnmappedRowType(RuntimeError):
    """Raised only with strict=True (unit tests); normally unmapped types are counted."""


def new_stats(stats):
    stats = stats if stats is not None else {}
    stats.setdefault("ignored", {})
    stats.setdefault("unmapped", {})
    stats.setdefault("bad_lines", {})   # path -> [physical line numbers]
    stats.setdefault("lines_read", 0)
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
def load_message_origin(paths=None):
    """The shared module. Missing or broken it is an error: a second set of rules here is what made fixes miss a chain."""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in paths or (os.path.join(here, "..", "..", "host-adapter", "lib", "message_origin.py"),
                          os.path.join(here, "..", "..", "runtime", "host-adapter", "lib", "message_origin.py"),
                          os.path.expanduser("~/.evolving-profile/runtime/host-adapter/lib/message_origin.py")):
        if os.path.isfile(path):
            spec = importlib.util.spec_from_file_location("ep_message_origin", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise ImportError("host-adapter/lib/message_origin.py is not installed next to events/")


origin = load_message_origin()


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
