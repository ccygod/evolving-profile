"""EP's own switch file: ``<state root>/config/switches.env``.

Hook processes, the MCP adapter and scheduled scripts read their feature switches from the
process environment, and that environment comes from the host (Claude Code settings, Codex
config) or a LaunchAgent — layers EP does not own. This file is the one layer EP does own.

Semantics (kept deliberately small; this runs at the start of every hook process):

* ``KEY=VALUE`` lines, ``#`` comments and blank lines; an optional leading ``export`` and
  matching surrounding quotes are accepted; an unquoted `` #`` starts a trailing comment.
* Only keys starting with ``EP_`` or ``EVOLVING_PROFILE_`` are considered. Keys that look
  like secrets, connection strings, addresses or paths are refused, and so are values that
  look like URLs or filesystem paths: the file holds feature switches only.
* Applied with ``os.environ.setdefault``: a value the host or a LaunchAgent already set
  always wins.
* A missing or unreadable file, or a malformed line, never raises; bad lines are skipped and
  reported by :func:`describe`.

Standard library only, no network, no database. ``EVOLVING_PROFILE_SWITCH_FILE`` (process
environment only) points at another file, or disables the layer with ``off``/``0``.
"""
from __future__ import annotations

import os
import re
import time

FILE_NAME = "switches.env"
ALLOWED_PREFIXES = ("EP_", "EVOLVING_PROFILE_")
OVERRIDE_ENV = "EVOLVING_PROFILE_SWITCH_FILE"
BACKUP_KEEP = 10

_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
# Anywhere in the name: credentials and connection strings.
_SECRET_PARTS = ("KEY", "TOKEN", "SECRET", "PASSW", "CREDENTIAL", "COOKIE", "DSN", "DATABASE",
                 "BASE_URL", "CONNECTION")
# Whole underscore-separated words: addresses and locations. ("HOST" is not here: in EP it names
# the host application, e.g. EVOLVING_PROFILE_HOST_FIT_DEGRADE; host values that are addresses
# are refused by value_problem.)
_ADDRESS_WORDS = {"URL", "URI", "URLS", "PORT", "ENDPOINT", "PROXY", "ADDR", "ADDRESS",
                  "AUTH", "ROOT", "DIR", "PATH", "FILE", "HOME", "SOCKET"}
# Markers and identities that must come from the launching process, never from a shared file.
_RESERVED = {"EP_SYNTHETIC_TYPE", "EVOLVING_PROFILE_AGENT_NAME", "EVOLVING_PROFILE_BANK_ID",
             "EP_CODE_ROOT", "EP_DATA_ROOT", OVERRIDE_ENV}

_LAST_REPORT: dict | None = None


def key_problem(name: str) -> str | None:
    """Why ``name`` may not live in the switch file, or None when it may."""
    if not isinstance(name, str) or not _NAME.match(name):
        return "bad_name"
    if not name.startswith(ALLOWED_PREFIXES):
        return "not_ep_prefix"
    if name in _RESERVED:
        return "reserved"
    if any(part in name for part in _SECRET_PARTS):
        return "secret_like"
    if _ADDRESS_WORDS.intersection(name.split("_")):
        return "address_or_path_like"
    return None


def value_problem(value: str) -> str | None:
    text = str(value)
    if "\n" in text or "\r" in text:
        return "multiline"
    if "://" in text:
        return "url_like"
    if text.startswith(("/", "~", "\\")) or re.match(r"^[A-Za-z]:[\\/]", text):
        return "path_like"
    if len(text) > 200:
        return "too_long"
    return None


def state_root(environ=None) -> str:
    env = os.environ if environ is None else environ
    return os.path.expanduser(env.get("EVOLVING_PROFILE_STATE_ROOT") or "~/.evolving-profile")


def switch_file_path(root: str | os.PathLike | None = None, environ=None) -> str | None:
    """Path of the switch file; None when the layer is disabled via EVOLVING_PROFILE_SWITCH_FILE=off."""
    env = os.environ if environ is None else environ
    override = (env.get(OVERRIDE_ENV) or "").strip()
    if override.lower() in ("off", "0", "false", "no", "none"):
        return None
    if override:
        return os.path.expanduser(override)
    return os.path.join(os.fspath(root) if root is not None else state_root(env), "config", FILE_NAME)


def _split_line(raw: str):
    """(key, value) or a reason string for a malformed line; None for blanks and comments."""
    line = raw.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("export "):
        line = line[7:].lstrip()
    if "=" not in line:
        return "no_equals"
    key, _, value = line.partition("=")
    key, value = key.strip(), value.strip()
    if value[:1] in ("'", '"'):
        quote = value[0]
        end = value.find(quote, 1)
        if end < 0:
            return "unclosed_quote"
        rest = value[end + 1:].strip()
        if rest and not rest.startswith("#"):
            return "text_after_quote"
        value = value[1:end]
    else:
        hash_at = value.find(" #")
        if hash_at >= 0:
            value = value[:hash_at].rstrip()
        if "\t#" in value:
            value = value.split("\t#", 1)[0].rstrip()
    return key, value


def parse_text(text: str) -> dict:
    """{values, skipped, ignored_non_ep, order}. Later lines win over earlier ones for the same key."""
    values: dict[str, str] = {}
    skipped: list[dict] = []
    ignored = 0
    for number, raw in enumerate(text.splitlines(), 1):
        parsed = _split_line(raw)
        if parsed is None:
            continue
        if isinstance(parsed, str):
            skipped.append({"line": number, "key": None, "reason": parsed})
            continue
        key, value = parsed
        reason = key_problem(key)
        if reason == "not_ep_prefix":
            ignored += 1
            skipped.append({"line": number, "key": key if _NAME.match(key) else None, "reason": reason})
            continue
        reason = reason or value_problem(value)
        if reason:
            skipped.append({"line": number, "key": key if _NAME.match(key) else None, "reason": reason})
            continue
        values[key] = value
    return {"values": values, "skipped": skipped, "ignored_non_ep": ignored}


def read_switch_file(path: str | os.PathLike | None) -> dict:
    """{path, status: read|missing|unreadable|disabled, values, skipped, ignored_non_ep}. Never raises."""
    report = {"path": os.fspath(path) if path is not None else None, "status": "disabled",
              "values": {}, "skipped": [], "ignored_non_ep": 0}
    if path is None:
        return report
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(256 * 1024)
    except FileNotFoundError:
        report["status"] = "missing"
        return report
    except (OSError, ValueError) as error:
        report["status"] = "unreadable"
        report["error"] = type(error).__name__
        return report
    try:
        report.update(parse_text(text))
        report["status"] = "read"
    except Exception as error:  # pragma: no cover - parse_text is total; belt and braces for hooks
        report["status"] = "unreadable"
        report["error"] = type(error).__name__
    return report


def apply(path: str | os.PathLike | None = ..., environ=None) -> dict:
    """Set every valid key that the environment does not already have. Returns the report:
    loaded (applied keys), overridden (keys the environment already set), skipped, status."""
    global _LAST_REPORT
    started = time.perf_counter()
    env = os.environ if environ is None else environ
    try:
        target = switch_file_path(environ=env) if path is ... else path
        report = read_switch_file(target)
        loaded, overridden = [], []
        for key, value in report["values"].items():
            if key in env:
                overridden.append(key)
            else:
                env[key] = value
                loaded.append(key)
        report["loaded"], report["overridden"] = loaded, overridden
    except Exception as error:  # never let a hook fail because of this layer
        report = {"path": None, "status": "unreadable", "error": type(error).__name__, "values": {},
                  "skipped": [], "ignored_non_ep": 0, "loaded": [], "overridden": []}
    report["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 3)
    if environ is None:
        _LAST_REPORT = report
    return report


def apply_once() -> dict:
    """Process entry point: apply to os.environ once per process."""
    return _LAST_REPORT if _LAST_REPORT is not None else apply()


def overlay(base: dict, path: str | os.PathLike | None = ...) -> dict:
    """A copy of ``base`` with file values filled in where ``base`` has no value (for child processes)."""
    out = dict(base)
    apply(path, environ=out)
    return out


def describe(path: str | os.PathLike | None = ..., environ=None) -> dict:
    """Diagnostics without touching the environment: per key, the file value and whether the
    environment overrides it."""
    env = os.environ if environ is None else environ
    target = switch_file_path(environ=env) if path is ... else path
    report = read_switch_file(target)
    keys = []
    for key, value in sorted(report["values"].items()):
        in_env = key in env
        keys.append({"key": key, "file_value": value, "env_value": env.get(key) if in_env else None,
                     "overridden_by_env": in_env and env.get(key) != value, "in_env": in_env})
    report["keys"] = keys
    report["loaded_in_this_process"] = list((_LAST_REPORT or {}).get("loaded") or [])
    return report


# ----------------------------------------------------------------------------- writing (ep switch)

def _render_value(value: str) -> str:
    if value == "" or any(ch in value for ch in " #'\"\t"):
        return '"' + value.replace('"', "") + '"'
    return value


def _rotate_backups(path: str, keep: int) -> None:
    folder, base = os.path.split(path)
    prefix = base + ".bak-"
    try:
        names = sorted(n for n in os.listdir(folder or ".") if n.startswith(prefix))
    except OSError:
        return
    for name in names[:-keep] if keep > 0 else names:
        try:
            os.remove(os.path.join(folder, name))
        except OSError:
            pass


def _write_lines(path: str, lines: list[str], keep: int = BACKUP_KEEP) -> str | None:
    """Atomic replace; the previous file is kept as ``switches.env.bak-<timestamp>``. Returns the backup path."""
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    backup = None
    if os.path.exists(path):
        stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1_000_000) % 1_000_000:06d}"
        backup = f"{path}.bak-{stamp}"
        with open(path, "rb") as src, open(backup, "wb") as dst:
            dst.write(src.read())
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines).rstrip("\n") + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    _rotate_backups(path, keep)
    return backup


def _read_lines(path: str) -> list[str]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().splitlines()
    except FileNotFoundError:
        return []


def set_value(path: str, key: str, value: str, keep: int = BACKUP_KEEP) -> dict:
    """Validate and write ``key=value``; the last active line for the key is replaced, other lines kept."""
    problem = key_problem(key) or value_problem(value)
    if problem:
        raise ValueError(f"{key}: {problem}")
    lines = _read_lines(path)
    rendered = f"{key}={_render_value(value)}"
    hits = [i for i, raw in enumerate(lines) if isinstance(_split_line(raw), tuple) and _split_line(raw)[0] == key]
    previous = _split_line(lines[hits[-1]])[1] if hits else None
    if hits:
        lines[hits[-1]] = rendered
        for i in reversed(hits[:-1]):
            del lines[i]
    else:
        if not lines:
            lines = ["# EP switch file: feature switches only. Managed by `ep switch`; see docs/CONFIG-REFERENCE.md."]
        lines.append(rendered)
    backup = _write_lines(path, lines, keep)
    return {"key": key, "value": value, "previous": previous, "backup": backup, "path": path}


def unset_value(path: str, key: str, keep: int = BACKUP_KEEP) -> dict:
    lines = _read_lines(path)
    hits = [i for i, raw in enumerate(lines) if isinstance(_split_line(raw), tuple) and _split_line(raw)[0] == key]
    if not hits:
        return {"key": key, "removed": False, "backup": None, "path": path}
    previous = _split_line(lines[hits[-1]])[1]
    for i in reversed(hits):
        del lines[i]
    backup = _write_lines(path, lines, keep)
    return {"key": key, "removed": True, "previous": previous, "backup": backup, "path": path}
