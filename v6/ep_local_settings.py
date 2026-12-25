"""Loaded by this installation's Python at every start (site-packages/ep_local_settings.pth).

Hooks, the MCP server and scripts are started by other programs, which know nothing about EP's ports, bank or
database. The installer writes them once into ``state/local-env.json``; a value already in the environment wins.
"""
import json
import os
import sys
from pathlib import Path


def load() -> None:
    if os.name == "nt":  # Python programs started from here exchange Chinese text with this one
        os.environ.setdefault("PYTHONUTF8", "1")
    # <state root>/runtime/python-3.11 is this interpreter's prefix.
    root = Path(sys.prefix).parents[1]
    chosen = os.environ.get("EVOLVING_PROFILE_STATE_ROOT")
    if chosen and Path(chosen) != root:
        return  # a test or a second copy with its own settings
    try:
        values = json.loads((root / "state" / "local-env.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    for name, value in values.items():
        os.environ.setdefault(name, value)


load()
