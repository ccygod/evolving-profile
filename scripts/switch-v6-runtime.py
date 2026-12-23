#!/usr/bin/env python3
"""Make the v6 services load the deployed copy (<state root>/runtime) instead of a source checkout.

Run after scripts/deploy-runtime.py --apply has put v6/ into the runtime.

    switch-v6-runtime.py              check: which files point at a checkout, does the runtime copy start
    switch-v6-runtime.py --apply      edit them, restart the services, verify; undone by itself on failure
    switch-v6-runtime.py --rollback   put the files of the last --apply back and restart the services

Edited: the two v6 launchd plists (EP_CODE_ROOT, PYTHONPATH, WorkingDirectory; every other value stays), the
controller launcher and the Antigravity hook (their EP_CODE_ROOT default). The check runs no job: every job
handler is called with the command runner replaced by a recorder, against a temporary state root.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
DOMAIN = f"gui/{os.getuid()}" if hasattr(os, "getuid") else ""
SERVICES = {"com.evolving-profile.v6-model-router": "http://127.0.0.1:12095/health",
            "com.evolving-profile.v6-daemon": "http://127.0.0.1:12096/health"}
CONTROLLER = ("com.evolving-profile.query-controller-shadow", "http://127.0.0.1:12079/health")
BACKUPS = "backups/v6-runtime-switch"
# KEY="${EP_CODE_ROOT:-<path>}" in the launcher, os.environ.get("EP_CODE_ROOT", "<path>") in the hook
DEFAULTS = (re.compile(r'(\$\{EP_CODE_ROOT:-)([^}"]+)(\})'), re.compile(r'(environ\.get\("EP_CODE_ROOT",\s*")([^"]+)(")'))

PROBE = r'''
import importlib.util, json, sys, threading, urllib.request
from pathlib import Path
from v6 import daemon as d, model_router
root = Path(sys.argv[1])
switches = d.enable_switch_file(root)
calls, current = [], [""]
def record(cmd, **kw):
    calls.append((current[0], [str(c) for c in cmd])); return {"status": "ok"}
d._run_cmd = record
sched = d.SchedulerDaemon(root / "state" / "v6-scheduler.sqlite3")
jobs = d.build_production_jobs(root, bank_id="probe-bank")
for job in jobs:
    sched.register(job); current[0] = job.name; job.handler()
server = d.create_daemon_control_server(sched, host="127.0.0.1", port=0)
threading.Thread(target=server.serve_forever, daemon=True).start()
with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/jobs", timeout=10) as r:
    listed = json.loads(r.read())
server.shutdown()
loaded = {"daemon": d.__file__, "model_router": model_router.__file__}
missing = []
for name, cmd in calls:
    if cmd[1] == "-m":
        spec = importlib.util.find_spec(cmd[2]); target = spec.origin if spec else None
    else:
        target = cmd[1]
    if not target or not Path(target).is_file(): missing.append([name, cmd[1:3]])
    else: loaded[f"{name}:{Path(target).name}"] = str(Path(target).resolve())
silent = sorted({j.name for j in jobs} - {name for name, _ in calls})
print(json.dumps({"jobs": sorted(j.name for j in jobs), "listed": len(listed.get("jobs", listed)), "loaded": loaded,
                  "missing": missing, "silent": silent, "switch_file": switches["status"]}))
'''


def python_of(state_root: Path) -> str:
    own = state_root / "runtime" / "python-3.11" / "bin" / "python"
    return str(own) if own.exists() else sys.executable


def probe(state_root: Path) -> dict:
    """Import daemon and router from the runtime layout and resolve every job's script; ``problems`` is empty when
    all of them exist below the state root."""
    runtime = state_root / "runtime"
    if not (runtime / "v6" / "daemon.py").is_file():
        return {"problems": [f"{runtime}/v6 is not deployed; run scripts/deploy-runtime.py --apply first"]}
    with tempfile.TemporaryDirectory(prefix="ep-v6-probe-") as tmp:
        fake = Path(tmp) / "state-root"
        (fake / "state").mkdir(parents=True)
        for name in ("runtime", "bin", "events", "claude-code"):
            if (state_root / name).exists():
                (fake / name).symlink_to(state_root / name, target_is_directory=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("EP_", "EVOLVING_PROFILE_", "PYTHON"))}
        env |= {"PYTHONPATH": str(runtime), "EP_CODE_ROOT": str(runtime), "EP_DATA_ROOT": str(fake),
                "PYTHONDONTWRITEBYTECODE": "1"}
        done = subprocess.run([python_of(state_root), "-c", PROBE, str(fake)], cwd=runtime, env=env,
                              capture_output=True, text=True, timeout=120)
    if done.returncode:
        return {"problems": ["the runtime copy does not start: " + (done.stderr.strip().splitlines() or ["?"])[-1]]}
    report = json.loads(done.stdout.strip().splitlines()[-1])
    base = str(state_root.resolve()) + os.sep
    outside = {k: v for k, v in report["loaded"].items() if not str(Path(v).resolve()).startswith(base)}
    report["problems"] = ([f"loaded from outside the installation: {k} -> {v}" for k, v in outside.items()]
                          + [f"job {name}: {' '.join(cmd)} not found" for name, cmd in report["missing"]]
                          + [f"job {name} started nothing" for name in report["silent"]])
    return report


def edits(state_root: Path, agents: Path, hook: Path) -> dict[Path, bytes]:
    """{file: new content} for every file that still points somewhere else than the runtime."""
    runtime, out = str(state_root / "runtime"), {}
    for label in SERVICES:
        path = agents / f"{label}.plist"
        data = plistlib.loads(path.read_bytes())
        env = data.setdefault("EnvironmentVariables", {})
        if (env.get("EP_CODE_ROOT"), env.get("PYTHONPATH"), data.get("WorkingDirectory")) != (runtime,) * 3:
            env["EP_CODE_ROOT"] = env["PYTHONPATH"] = data["WorkingDirectory"] = runtime
            out[path] = plistlib.dumps(data)
    for path in (state_root / "bin" / "evolving-profile-controller-shadow.zsh", hook):
        if path.is_file():
            text = new = path.read_text(encoding="utf-8")
            for pattern in DEFAULTS:
                new = pattern.sub(lambda m: m.group(1) + runtime + m.group(3), new)
            if new != text:
                out[path] = new.encode()
    return out


def write(path: Path, content: bytes) -> None:
    tmp = path.with_name(f".{path.name}.switch")
    tmp.write_bytes(content)
    shutil.copymode(path, tmp)
    os.replace(tmp, path)


def launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=60)


def healthy(url: str, seconds: float = 60) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                if response.status == 200:
                    return True
        except OSError:
            pass
        time.sleep(1)
    return False


def restart(label: str, url: str, agents: Path) -> None:
    """bootout + bootstrap, so that launchd reads the plist again (kickstart keeps the old one)."""
    launchctl("bootout", f"{DOMAIN}/{label}")
    for _ in range(60):  # bootout returns before the process is gone; bootstrap then fails with error 5
        if launchctl("print", f"{DOMAIN}/{label}").returncode:
            break
        time.sleep(1)
    for attempt in range(10):
        done = launchctl("bootstrap", DOMAIN, str(agents / f"{label}.plist"))
        if done.returncode == 0:
            break
        time.sleep(2 + attempt)
    else:
        raise RuntimeError(f"{label}: bootstrap failed: {done.stderr.strip()}")
    if not healthy(url):
        raise RuntimeError(f"{label}: not healthy at {url}")


def restart_all(agents: Path, controller: bool) -> None:
    for label, url in SERVICES.items():
        restart(label, url, agents)
    if controller:
        done = launchctl("kickstart", "-k", f"{DOMAIN}/{CONTROLLER[0]}")
        if done.returncode or not healthy(CONTROLLER[1], 120):
            raise RuntimeError(f"{CONTROLLER[0]}: not healthy after restart {done.stderr.strip()}")


def running_jobs() -> list[str]:
    try:
        with urllib.request.urlopen(SERVICES["com.evolving-profile.v6-daemon"], timeout=10) as response:
            return [job["name"] for job in json.loads(response.read())["jobs"] if job.get("running")]
    except OSError:
        return []  # not running: nothing to interrupt


def wait_idle(seconds: float) -> list[str]:
    deadline = time.time() + seconds
    while (busy := running_jobs()) and time.time() < deadline:
        time.sleep(2)
    return busy


def wrong_directory(state_root: Path) -> list[str]:
    """Services whose process does not have the runtime as its working directory."""
    out = []
    for label in SERVICES:
        shown = re.search(r"^\s*pid = (\d+)", launchctl("print", f"{DOMAIN}/{label}").stdout, re.M)
        cwd = subprocess.run(["lsof", "-a", "-p", shown.group(1), "-d", "cwd", "-Fn"], capture_output=True, text=True,
                             timeout=30).stdout if shown else ""
        if f"n{(state_root / 'runtime').resolve()}\n" not in cwd:
            out.append(label)
    return out


def put_back(backup: Path) -> list[Path]:
    rows = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    for name, target in rows.items():
        write(Path(target), (backup / name).read_bytes())
    return [Path(t) for t in rows.values()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--rollback", action="store_true")
    parser.add_argument("--wait-seconds", type=float, default=900, help="wait this long for running jobs to finish")
    parser.add_argument("--state-root", type=Path, default=HOME / ".evolving-profile")
    parser.add_argument("--agents-dir", type=Path, default=HOME / "Library" / "LaunchAgents")
    parser.add_argument("--antigravity-hook", type=Path, default=HOME / ".gemini/config/hooks/ep_antigravity_hook.py")
    args = parser.parse_args(argv)
    state_root = args.state_root.expanduser().resolve()
    agents = args.agents_dir

    if args.rollback:
        done = sorted((state_root / BACKUPS).glob("*/manifest.json"))
        if not done:
            print("nothing to roll back")
            return 1
        files = put_back(done[-1].parent)
        done[-1].rename(done[-1].with_name("manifest.rolled-back.json"))
        restart_all(agents, any(p.suffix == ".zsh" for p in files))
        print("restored and restarted:", ", ".join(p.name for p in files))
        return 0

    report = probe(state_root)
    if report.get("jobs"):
        print(f"runtime copy starts: {len(report['jobs'])} jobs, {len(report['loaded'])} modules and scripts resolved, "
              f"switch file {report['switch_file']}")
    todo = edits(state_root, agents, args.antigravity_hook)
    for path in todo:
        print(f"  points elsewhere: {path}")
    for problem in report["problems"]:
        print(f"  PROBLEM {problem}")
    if report["problems"]:
        return 1
    if not args.apply or not todo:
        print("nothing written" if todo else "already switched")
        return 0
    busy = wait_idle(args.wait_seconds)
    if busy:
        print("nothing written; still running: " + ", ".join(busy))
        return 1
    backup = state_root / BACKUPS / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup.mkdir(parents=True)
    for path in todo:
        shutil.copy2(path, backup / path.name)
    (backup / "manifest.json").write_text(  # ratchet: a new file in a new directory
        json.dumps({p.name: str(p) for p in todo}, indent=2), encoding="utf-8")
    controller = any(p.suffix == ".zsh" for p in todo)
    try:
        for path, content in todo.items():
            write(path, content)
        restart_all(agents, controller)
        wrong = wrong_directory(state_root)
        if wrong:
            raise RuntimeError("not running from the runtime: " + ", ".join(wrong))
    except Exception as error:  # whatever went wrong, the services must come back with the old files
        print(f"FAILED {error}; putting the old files back")
        put_back(backup)
        (backup / "manifest.json").rename(backup / "manifest.rolled-back.json")
        restart_all(agents, controller)
        return 1
    print(f"done; previous files in {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
