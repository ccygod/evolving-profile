#!/usr/bin/env python3
"""Bring the running installation up to a commit of this repository, keeping its local edits.

The runtime under ``~/.evolving-profile`` is a copy of this repository plus a few local values
(bank id, names). Copying files by hand either loses those values or leaves files behind. This
command merges instead: for every file that changed between the commit deployed last time and the
new one, it applies that change to the live file (``git merge-file``), so local edits survive and
nothing that changed is skipped.

    python3 scripts/deploy-runtime.py --adopt HEAD     # once: "the runtime matches this commit"
    python3 scripts/deploy-runtime.py                  # show what deploying HEAD would do
    python3 scripts/deploy-runtime.py --apply          # do it
    python3 scripts/deploy-runtime.py --rollback       # undo the last --apply

A directory added to MODULES later is copied whole on the next --apply. A script that ran only from
the installation and is new in the repository stops the deploy as long as the two differ; after
comparing them, ``--replace scripts/NAME`` takes the repository's version (the old one is backed up).

Only committed content is deployed, and only when scripts/arch-ratchet.py finds nothing that grew. A change
that reaches the automatic recall is first tried on real prompts beside the installed code
(scripts/hook-replay.py, a minute and a half); if it delivers less, nothing is written. ``--skip-replay REASON``
goes ahead without that, for a repair that cannot wait or services that are down. If any file conflicts or a merged Python file does not
compile, nothing is written. Services are never restarted; the ones affected are listed.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# repository prefix -> directory under the state root, and the launchd jobs that keep the code in memory.
MODULES = {
    "host-adapter/": ("runtime/host-adapter", ("query-controller-shadow", "status-shadow")),
    "controller/": ("runtime/controller", ("query-controller-shadow",)),
    "guidance/": ("runtime/guidance", ("query-controller-shadow", "status-shadow")),
    "status/": ("runtime/status", ("status-shadow",)),
    "ham-os/": ("runtime/ham-os", ("query-controller-shadow",)),
    "config/": ("runtime/config", ()),
    "api/": ("runtime/api", ("api-shadow", "worker")),
    "events/": ("events", ()),
    "claude-code/": ("claude-code", ()),
    "v6/": ("runtime/v6", ("v6-daemon", "v6-model-router")),
    # Operational scripts: only those the installation already carries.
    "scripts/": ("bin", ()),
}
# A resident service that also holds one file of another module in memory.
FILE_JOBS = {"v6/artifact_index.py": ("query-controller-shadow",)}
# Deploy records written before a module joined MODULES do not list modules; these were not deployed then.
ADDED_LATER = ("v6/",)
STATE = "state/runtime-deploy.json"


def git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True).stdout


def commit_id(ref: str) -> str:
    return git("rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()


def blob(commit: str, path: str) -> bytes | None:
    result = subprocess.run(["git", "-C", str(ROOT), "show", f"{commit}:{path}"], capture_output=True)
    return result.stdout if result.returncode == 0 else None


def live_path(path: str, state_root: Path) -> Path | None:
    for prefix, (target, _jobs) in MODULES.items():
        if path.startswith(prefix):
            live = state_root / target / path[len(prefix):]
            return live if prefix != "scripts/" or live.exists() else None
    return None


def merge(live: bytes, base: bytes, new: bytes) -> bytes | None:
    """``new`` with the edits that turn ``base`` into ``live``; None when they conflict."""
    if live in (base, new):
        return new
    with tempfile.TemporaryDirectory() as tmp:
        names = []
        for name, content in (("live", live), ("base", base), ("new", new)):
            (Path(tmp) / name).write_bytes(content)
            names.append(str(Path(tmp) / name))
        result = subprocess.run(["git", "merge-file", "-p", *names], capture_output=True)
    return result.stdout if result.returncode == 0 else None


def new_modules(state: dict) -> tuple[str, ...]:
    """Modules the installation does not carry yet: copied whole, not by what changed since the last deploy."""
    known = state.get("modules")
    return tuple(p for p in MODULES if (p in ADDED_LATER if known is None else p not in known))


def plan(base: str, new: str, state_root: Path, whole: tuple[str, ...] = (),
         replace: tuple[str, ...] = ()) -> tuple[list[dict], list[str]]:
    """(actions, problems). An action is {path, live, content}; content None removes the file."""
    actions, problems = [], []
    changed = [p for p in git("diff", "--name-only", "--no-renames", "-z", base, new).decode().split("\0")
               if p and not p.startswith(whole)]
    if whole:
        changed += filter(None, git("ls-tree", "-r", "-z", "--name-only", new, "--", *whole).decode().split("\0"))
    # A file named by --replace may have entered the repository in an earlier commit.
    changed += [p for p in replace if p not in changed]
    for path in changed:
        live_file = live_path(path, state_root)
        if live_file is None:
            continue
        before, after = None if path.startswith(whole) else blob(base, path), blob(new, path)
        live = live_file.read_bytes() if live_file.exists() else None
        if path in replace:
            content = after
        elif after is None:
            if live is None:
                continue
            if live != before:
                problems.append(f"{path}: removed in the repository but edited locally")
                continue
            content = None
        elif live is None or before is None:
            if live is not None and live != after:
                problems.append(f"{path}: new in the repository but a different local file exists "
                                "(compare them, then --replace it)")
                continue
            content = after
        else:
            content = merge(live, before, after)
            if content is None:
                problems.append(f"{path}: the change overlaps a local edit")
                continue
        if content == live:
            continue
        if content is not None and path.endswith(".py"):
            try:
                compile(content, path, "exec")
            except (SyntaxError, ValueError) as error:
                problems.append(f"{path}: merged file does not compile ({error})")
                continue
        actions.append({"path": path, "live": live_file, "content": content})
    return actions, problems


def write_atomic(path: Path, content: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    handle, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def read_state(state_root: Path) -> dict:
    path = state_root / STATE
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def write_state(state_root: Path, state: dict) -> None:
    write_atomic(state_root / STATE, (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode(), 0o600)


def restore(backup: Path, state_root: Path) -> None:
    for row in json.loads((backup / "manifest.json").read_text(encoding="utf-8"))["files"]:
        live = state_root / row["live"]
        if row["existed"]:
            saved = backup / "files" / row["live"]
            write_atomic(live, saved.read_bytes(), saved.stat().st_mode & 0o777)
        else:
            live.unlink(missing_ok=True)


def apply(actions: list[dict], base: str, new: str, state_root: Path, modules: list[str] | None = None) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = state_root / "backups" / "runtime-deploy" / stamp
    rows = []
    for action in actions:
        relative = action["live"].relative_to(state_root)
        existed = action["live"].exists()
        if existed:
            saved = backup / "files" / relative
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(action["live"], saved)
        rows.append({"live": str(relative), "existed": existed})
    backup.mkdir(parents=True, exist_ok=True)
    (backup / "manifest.json").write_text(
        json.dumps({"from": base, "to": new, "modules": modules, "files": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        for action in actions:
            if action["content"] is None:
                action["live"].unlink()
            else:
                write_atomic(action["live"], action["content"])
    except BaseException:
        restore(backup, state_root)
        raise
    return backup


def ratchet(commit: str) -> list[str]:
    """What the commit adds to the recurring kinds of defect; empty for a repository without that gate."""
    script = ROOT / "scripts" / "arch-ratchet.py"
    if not script.is_file():
        return []
    spec = importlib.util.spec_from_file_location("arch_ratchet", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ROOT = ROOT
    return module.check(commit)[0]


def replay(state_root: Path, actions: list[dict]) -> tuple[bool, str]:
    """(may be installed, what the comparison on real prompts said); allowed where there is nothing to compare."""
    script = ROOT / "scripts" / "hook-replay.py"
    if not script.is_file():
        return True, ""
    spec = importlib.util.spec_from_file_location("hook_replay", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    questions = module.read_questions(state_root)
    if not module.relevant([a["path"] for a in actions]):
        return True, ""
    if not questions:
        return True, "not tried on real prompts: no questions yet (scripts/hook-replay.py collect)"
    try:
        result = module.compare(state_root, actions)
    except Exception as error:  # noqa: BLE001 - a comparison that could not run is reported, not passed over
        return False, f"the comparison on real prompts could not run: {type(error).__name__}: {error}"
    return result["passed"], module.report(result, len(questions))


def affected_jobs(actions: list[dict]) -> list[str]:
    extra = {job for action in actions for job in FILE_JOBS.get(action["path"], ())}
    return sorted(extra | {job for action in actions for prefix, (_target, jobs) in MODULES.items()
                   if action["path"].startswith(prefix) and "/tests/" not in action["path"]
                   and not Path(action["path"]).name.startswith("test_") for job in jobs})


def still_running_from(state_root: Path, backup: Path) -> list[str]:
    """launchd jobs whose module this rollback would delete while they are configured to load it."""
    gone = {Path(row["live"]).parts[:2] for row in json.loads((backup / "manifest.json").read_text(encoding="utf-8"))["files"]
            if not row["existed"] and row["live"] in ("runtime/v6/daemon.py", "runtime/v6/model_router.py")}
    if not gone:
        return []
    agents = Path.home() / "Library" / "LaunchAgents"
    return [p.name for p in sorted(agents.glob("com.evolving-profile.v6-*.plist"))
            if plistlib.loads(p.read_bytes()).get("WorkingDirectory") == str(state_root / "runtime")]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("ref", nargs="?", default="HEAD", help="commit to deploy (default: HEAD)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="write the files")
    mode.add_argument("--rollback", action="store_true", help="undo the last --apply")
    mode.add_argument("--adopt", metavar="COMMIT", help="record the commit the runtime already matches")
    parser.add_argument("--replace", action="append", default=[], metavar="PATH",
                        help="take the repository's version of this file although the local one differs (repeatable)")
    parser.add_argument("--skip-replay", metavar="REASON", help="install without trying the change on real prompts first")
    parser.add_argument("--state-root", type=Path,
                        default=Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile"))
    args = parser.parse_args(argv)
    state_root = args.state_root.expanduser().resolve()
    state = read_state(state_root)

    if args.adopt:
        present = [prefix for prefix, (target, _jobs) in MODULES.items() if (state_root / target).is_dir()]
        write_state(state_root, {"commit": commit_id(args.adopt), "modules": present})
        print(f"adopted {commit_id(args.adopt)[:12]}")
        return 0
    if args.rollback:
        if not state.get("backup"):
            print("nothing to roll back")
            return 1
        backup = state_root / state["backup"]
        users = still_running_from(state_root, backup)
        if users:
            print("nothing undone: this would delete code these services run (scripts/switch-v6-runtime.py --rollback first): "
                  + ", ".join(users))
            return 1
        restore(backup, state_root)
        manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        known = manifest.get("modules")
        write_state(state_root, {"commit": manifest["from"], **({"modules": known} if known is not None else {})})
        print(f"restored {backup}")
        return 0
    if not state.get("commit"):
        print("no deployed commit recorded; run once with --adopt <commit the runtime matches>")
        return 2

    base, new = state["commit"], commit_id(args.ref)
    grown = ratchet(new)
    if grown:
        print("this commit adds constructs that keep causing defects (scripts/arch-ratchet.py):")
        for row in grown:
            print(f"  GREW {row}")
        if args.apply:
            print("nothing written")
            return 1
    unknown = [p for p in args.replace if live_path(p, state_root) is None or blob(new, p) is None]
    if unknown:
        print("--replace names no deployable file: " + ", ".join(unknown))
        return 2
    whole = new_modules(state)
    actions, problems = plan(base, new, state_root, whole, tuple(args.replace))
    print(f"{base[:12]} -> {new[:12]}: {len(actions)} file(s) to change")
    for action in actions:
        print(f"  {'remove' if action['content'] is None else 'write '} {action['path']}")
    for problem in problems:
        print(f"  CONFLICT {problem}")
    if problems:
        print("nothing written; settle the conflicts in the live files or the repository first")
        return 1
    if args.apply and args.skip_replay:
        print(f"not tried on real prompts: {args.skip_replay}")
    elif args.apply:
        passed, said = replay(state_root, actions)
        if said:
            print(said)
        if not passed:
            print("nothing written; fix it, or --skip-replay REASON")
            return 1
    if args.apply and (actions or base != new or whole):
        backup = apply(actions, base, new, state_root, state.get("modules"))
        write_state(state_root, {"commit": new, "modules": list(MODULES), "backup": str(backup.relative_to(state_root)),
                                 **({"replay_skipped": args.skip_replay} if args.skip_replay else {})})
        print(f"done; previous files in {backup}")
    jobs = affected_jobs(actions)
    if jobs:
        if "api-shadow" in jobs:
            print("changes under api/ were not part of the comparison on real prompts; it uses the running API")
        print("restart to load the new code: " + ", ".join(f"com.evolving-profile.{job}" for job in jobs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
