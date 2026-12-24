#!/usr/bin/env python3
"""Build the console, put it beside the running one, switch, and go back when the new one does not answer.

    deploy-console.py            build and check, change nothing
    deploy-console.py --apply    switch the LaunchAgent to the new release
    deploy-console.py --rollback go back to the release before

By hand this went wrong twice: a failed build was switched to, and a release was laid out one folder too deep, so the
page was down until somebody looked. The release is therefore started on a spare port first.
"""
from __future__ import annotations

import argparse
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

LABEL = "com.evolving-profile.console"
ROOT = Path(__file__).resolve().parents[1] / "console"
STATE = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
RELEASES = STATE / "runtime" / "releases"
KEPT = STATE / "backups" / "console-previous.plist"


def app_folder(standalone: Path) -> Path:
    """Where server.js lies: Next puts it at the top or under the name of the project."""
    found = [p.parent for p in standalone.rglob("server.js") if "node_modules" not in p.relative_to(standalone).parts]
    found.sort(key=lambda folder: len(folder.parts))  # an old release inside the project is traced along, further down
    if not found or len(found) > 1 and len(found[0].parts) == len(found[1].parts):
        raise SystemExit(f"cannot tell which server.js is the console: {[str(p) for p in found]}")
    return found[0]


def next_name(names: list[str], day: str) -> str:
    numbers = [int(m.group(1)) for name in names if (m := re.search(r"-r(\d+)$", name))]
    return f"console-ep7-{day}-r{max(numbers, default=0) + 1}"


def assemble(build: Path, target: Path) -> Path:
    """The build as one folder that runs by itself; packages of an outer folder are taken along."""
    standalone = build / "standalone"
    app = app_folder(standalone)
    out = target / "standalone"
    shutil.copytree(app, out, symlinks=True)
    for outer in [p for p in app.parents if standalone in (p, *p.parents)]:
        if (outer / "node_modules").is_dir():
            shutil.copytree(outer / "node_modules", out / "node_modules", symlinks=True, dirs_exist_ok=True)
    shutil.copytree(build / "static", out / ".next" / "static", dirs_exist_ok=True)
    if (build.parent / "public").is_dir():
        shutil.copytree(build.parent / "public", out / "public", dirs_exist_ok=True)
    return out


def answers(port: int, seconds: float = 40) -> str:
    """"" when the page and one of its scripts are served, else what is wrong."""
    problem, until = "no answer", time.time() + seconds
    while time.time() < until:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as reply:
                page = reply.read().decode("utf-8", "replace")
            script = re.search(r"/_next/static/chunks/[^\"\\]+\.js", page)
            if not script:
                problem = "the page names no script"
            else:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{script.group(0)}", timeout=10):
                    return ""
        except OSError as error:
            problem = str(error)
        time.sleep(1)
    return problem


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def try_out(folder: Path, agent: dict) -> str:
    port = free_port()
    env = {**os.environ, **{k: str(v) for k, v in (agent.get("EnvironmentVariables") or {}).items()}, "PORT": str(port), "HOSTNAME": "127.0.0.1"}
    process = subprocess.Popen(agent["ProgramArguments"], cwd=folder, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        return answers(port)
    finally:
        process.terminate()
        process.wait(timeout=10)


def load(agent: dict) -> None:
    tmp = PLIST.with_suffix(".tmp")
    tmp.write_bytes(plistlib.dumps(agent))
    os.replace(tmp, PLIST)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    for _ in range(15):  # refused while the old one is still leaving
        if subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], capture_output=True).returncode == 0:
            return
        time.sleep(1)
    raise SystemExit("launchctl did not take the console back; load it with: launchctl bootstrap " + domain + " " + str(PLIST))


def port_of(agent: dict) -> int:
    return int((agent.get("EnvironmentVariables") or {}).get("PORT") or 9999)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--rollback", action="store_true")
    args = parser.parse_args(argv)
    agent = plistlib.loads(PLIST.read_bytes())
    if args.rollback:
        load(plistlib.loads(KEPT.read_bytes()))
        problem = answers(port_of(agent))
        print("back on the release before" if not problem else f"still not answering: {problem}")
        return 1 if problem else 0
    shutil.rmtree(ROOT / ".next", ignore_errors=True)
    built = subprocess.run(["npm", "run", "build"], cwd=ROOT, capture_output=True, text=True)
    if built.returncode or not (ROOT / ".next" / "BUILD_ID").is_file():
        print((built.stdout + built.stderr)[-3000:])
        raise SystemExit("the build failed; nothing was changed")
    target = RELEASES / next_name([p.name for p in RELEASES.glob("console-*")], time.strftime("%Y%m%d"))
    folder = assemble(ROOT / ".next", target)
    problem = try_out(folder, agent)
    if problem or not args.apply:
        shutil.rmtree(target)
        print(f"the new release does not work: {problem}; nothing was changed" if problem else "built and answering on a spare port; --apply switches to it")
        return 1 if problem else 0
    KEPT.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(PLIST, KEPT)
    load({**agent, "WorkingDirectory": str(folder)})
    problem = answers(port_of(agent))
    if problem:
        load(agent)
        print(f"{problem}; went back to {agent['WorkingDirectory']}")
        return 1
    print("switched to", target.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
