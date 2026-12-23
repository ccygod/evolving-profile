#!/usr/bin/env python3
"""Entry point for the retention registry (bin/<delegate>): runs v6/events_retention.py, the one implementation.

    ep-events-retention.py [--dry-run] [--idle-days N] [--limit-sessions N]
    ep-events-retention.py restore <archive_id> | stats
"""
import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

if __name__ == "__main__":
    # installed: <state root>/bin beside <state root>/runtime/v6; checkout: scripts/ beside v6/
    base = next((b for b in (ROOT / "runtime", ROOT) if (b / "v6" / "events_retention.py").is_file()), None)
    if base is None:
        raise SystemExit("v6/events_retention.py is not installed; deploy it with scripts/deploy-runtime.py")
    sys.path.insert(0, str(base))
    runpy.run_module("v6.events_retention", run_name="__main__", alter_sys=True)
