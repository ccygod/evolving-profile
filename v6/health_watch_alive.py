"""Is the health watch itself still running?

scripts/ep-health-watch.py watches everything, this daemon included, every 20 minutes. When it stops, its last result
simply stays there and nothing reports anything any more. So the daemon looks back at it: a result older than two hours
on two runs in a row (one alone is normal right after the Mac wakes up) is shown as a notification, at most every
6 hours, and makes this job fail.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

STALE_SECONDS = 2 * 3600
RENOTIFY_SECONDS = 6 * 3600


def notify(message: str) -> bool:
    try:
        return subprocess.run(["osascript", "-e", f'display notification "{message}" with title "EP health watch"'],
                              capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def check(root: Path, *, now: float | None = None, send=notify) -> dict[str, Any]:
    now = time.time() if now is None else now
    state_path = root / "state" / "health-watch-alive.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    try:
        age = now - (root / "control-plane" / "health-alerts.json").stat().st_mtime
    except FileNotFoundError:
        age = None
    if age is not None and age < STALE_SECONDS:
        new = {"stale_runs": 0, "notified_at": 0}
    else:
        new = {"stale_runs": int(state.get("stale_runs") or 0) + 1, "notified_at": float(state.get("notified_at") or 0)}
    confirmed = new["stale_runs"] >= 2
    hours = None if age is None else round(age / 3600, 1)
    if confirmed and now - new["notified_at"] >= RENOTIFY_SECONDS:
        if send(f"EP health checks have not run for {hours if hours is not None else 'an unknown number of'} hours"):
            new["notified_at"] = now
    if new != state:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(new), encoding="utf-8")
        os.replace(tmp, state_path)
    return {"status": "stopped" if confirmed else "ok", "age_hours": hours, "stale_runs": new["stale_runs"]}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--state-root", type=Path, required=True)
    out = check(ap.parse_args().state_root.expanduser())
    print(json.dumps(out))
    if out["status"] == "stopped":
        print(f"health watch has not run for {out['age_hours']} h", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
