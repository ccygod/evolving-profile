#!/usr/bin/env python3
"""EP's MCP server for every form of Claude Code.

It names the host exactly as the hooks do (``detect_host``): the id a hook gives a turn is only accepted by a
server that calls itself the same.
"""
import os
import runpy
import sys
from pathlib import Path

from hook_bridge_desktop import detect_host

os.environ.setdefault("EVOLVING_PROFILE_HOST_ID", detect_host())
os.environ.setdefault("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", "1")
os.environ.setdefault("EVOLVING_PROFILE_PROCESS_PRERANK", "1")
here = Path(__file__).resolve().parents[1]
adapter = next(p for p in (here / "runtime" / "host-adapter", here / "host-adapter") if p.is_dir())
sys.path.insert(0, str(adapter))
sys.argv[0] = str(adapter / "evolving_profile_controller_mcp.py")
runpy.run_path(sys.argv[0], run_name="__main__")
