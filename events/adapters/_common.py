"""Shared helpers for the native-file translators (counting, bad lines)."""
import importlib.util
import json
import os
import re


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
# "User role is not always user-written": host-generated items that arrive with the user role.
# The shared EP-block stripper lives in host-adapter/lib/host_block_strip.py (events/ is installed
# apart from host-adapter/, so it is loaded by path, like claude_native / workbuddy do).
# ---------------------------------------------------------------------------------------------
_STRIP_MODULE = None


def load_block_strip():
    """The shared host_block_strip module, or None when it is not installed (callers then strip nothing)."""
    global _STRIP_MODULE
    if _STRIP_MODULE is not None:
        return _STRIP_MODULE or None
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, "..", "..", "host-adapter", "lib", "host_block_strip.py"),
                 os.path.join(here, "..", "..", "runtime", "host-adapter", "lib", "host_block_strip.py"),
                 os.path.expanduser("~/.evolving-profile/runtime/host-adapter/lib/host_block_strip.py")):
        if os.path.isfile(path):
            try:
                spec = importlib.util.spec_from_file_location("ep_host_block_strip_common", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                if hasattr(module, "Delivered"):
                    _STRIP_MODULE = module
                    return module
            except Exception:  # noqa: BLE001
                continue
    _STRIP_MODULE = False
    return None


# Leading tags / prefixes that no human typed, whichever host carried them (Claude Code envelopes, agent
# hand-backs, compaction recaps). Host-specific lists are passed in by the adapter.
GENERIC_TAGS = ("task-notification", "local-command-caveat", "local-command-stdout", "local-command-stderr",
                "persisted-output", "scheduled-task", "agent-message", "teammate-message", "cross-session-message",
                "system-reminder", "side-sessions-event", "ci-monitor-event")
GENERIC_PREFIXES = ("This session is being continued from a previous conversation",
                    "Another Claude session sent a message:")


def host_generated_kind(text, tags=(), prefixes=()):
    """Name of the host-generated structure a user-role text starts with, or None for a human-looking text."""
    head = (text or "").lstrip()
    if not head:
        return None
    for pre in tuple(prefixes) + GENERIC_PREFIXES:
        if head.startswith(pre):
            return "prefix:" + pre[:24].strip()
    m = re.match(r"<([A-Za-z][\w\-]*)", head)
    if m and m.group(1) in tuple(tags) + GENERIC_TAGS:
        return "tag:" + m.group(1)
    if m:
        for t in tags:
            if t.endswith("_") and m.group(1).startswith(t):
                return "tag:" + m.group(1)
    return None


def clean_user_text(text, host, stats, tags=(), prefixes=()):
    """Shared treatment of a user-role text. Returns (text_or_None, kind_or_None).

    1. EP injection blocks and system-reminders at the start are stripped (shared module); counted per host.
       Blocks in the middle are left alone (no delivery record here, the user may have pasted a sample).
    2. Nothing left -> (None, None): the caller drops the event and the drop is counted.
    3. What remains is checked against the host's own generated structures; a hit is returned as ``kind`` so
       the caller can mark the event ``is_automated`` (kept, not dropped: the work ledger still sees the turn).
    """
    text = str(text or "").strip()
    module = load_block_strip()
    if module is None:
        if any(tag in text for tag in ("<evolving_profile", "<ep_", "<relevant_memories")):
            count(stats["ignored"], "%s/WARN_strip_unavailable" % host)
    else:
        part = {}
        try:
            stripped = module.strip_host_blocks(text, delivered=None, stats=part).strip()
        except Exception:  # noqa: BLE001  the text is kept as it is; the count shows that nothing was stripped
            count(stats["ignored"], "%s/WARN_strip_failed" % host)
            stripped = text
        for key, value in part.items():
            if value:
                count(stats["ignored"], "%s/host_blocks/%s" % (host, key), value)
        if not stripped:
            count(stats["ignored"], "%s/injection_only_user_message" % host)
            return None, None
        text = stripped
        if module.has_unclosed_leading_block(text):
            count(stats["ignored"], "%s/unclosed_host_block" % host)
            return text, "unclosed_host_block"
    kind = host_generated_kind(text, tags, prefixes)
    if kind:
        count(stats["ignored"], "%s/host_generated_user/%s" % (host, kind))
    return text, kind
