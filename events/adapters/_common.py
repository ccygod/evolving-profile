"""Shared helpers for the native-file translators (counting, bad lines)."""
import json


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
