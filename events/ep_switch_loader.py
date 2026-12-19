"""Locate and apply EP's own switch file from events/ entry scripts.

The implementation lives in host-adapter/lib/ep_switch_file.py (one copy). events/ is installed
apart from host-adapter/, so the module is loaded by path, like the host_block_strip loaders in
handoff.py and adapters/. Anything going wrong here is silent: a scheduled script must never
fail because of this layer.
"""
from __future__ import annotations

import os

_CANDIDATES = (
    ("..", "host-adapter", "lib", "ep_switch_file.py"),              # source tree
    ("..", "runtime", "host-adapter", "lib", "ep_switch_file.py"),   # installed state root
)


def load_module():
    import importlib.util

    here = os.path.dirname(os.path.abspath(__file__))
    paths = [os.path.join(here, *parts) for parts in _CANDIDATES]
    root = os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or os.path.expanduser("~/.evolving-profile")
    paths.append(os.path.join(root, "runtime", "host-adapter", "lib", "ep_switch_file.py"))
    for path in paths:
        if os.path.isfile(path):
            spec = importlib.util.spec_from_file_location("ep_switch_file_events", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    return None


def apply() -> dict | None:
    try:
        module = load_module()
        return module.apply_once() if module else None
    except Exception:
        return None
