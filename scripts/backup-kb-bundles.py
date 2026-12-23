#!/usr/bin/env python3
"""Pack every knowledge-plane mount (a local git repo) into a git bundle so the daily backup carries it.

Writes <state-root>/knowledge-plane/bundles/<safe-id>.bundle (temp file, `git bundle verify`, atomic replace;
a failed run never replaces an older good bundle), <safe-id>.uncommitted.tar.gz with files not yet committed, and <state-root>/knowledge-plane/bundle-status.json, which
ep-health-watch's backup check reads. Code repos listed in <state-root>/config/backup-code-repos.json
({"repos": [{"id", "path"}]}) are packed too: <safe-id>.base.bundle with everything, rebuilt monthly, and
<safe-id>.bundle with what came after it, so the daily backup does not store the whole history every day.
To restore: `git clone <base>`, then `git fetch <bundle> '+refs/*:refs/*'`. One failing repo never fails the others; exit code is 0 unless
--strict is given."""
from __future__ import annotations
import argparse, hashlib, json, os, re, subprocess, sys, tarfile, time
from pathlib import Path

SCHEMA = "evolving-profile.kb-bundles.v1"
CODE_REPOS = "config/backup-code-repos.json"
BASE_MAX_AGE = 30 * 86400


def safe_name(mount_id: str) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", str(mount_id or "")).strip("-.")[:60]
    digest = hashlib.sha1(str(mount_id).encode("utf-8")).hexdigest()[:8]
    # stable and unique even when different ids collapse to the same ascii form
    return f"{base}-{digest}" if base else f"kb-{digest}"


def load_mounts(state_root: Path) -> list[dict]:
    cfg = json.loads((state_root / "knowledge-plane" / "config.json").read_text(encoding="utf-8"))
    return [m for m in cfg.get("mounts", []) if isinstance(m, dict) and m.get("path")]


def load_code_repos(state_root: Path) -> list[dict]:
    path = state_root / CODE_REPOS
    if not path.exists():
        return []
    return [r for r in json.loads(path.read_text(encoding="utf-8")).get("repos", []) if isinstance(r, dict) and r.get("path")]


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=600)


def pack_uncommitted(repo: Path, target: Path) -> dict:
    """A bundle only carries commits; pack edited and untracked files next to it."""
    listed = _git(repo, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames")
    if listed.returncode != 0:
        raise RuntimeError("git_status_failed: " + listed.stderr.strip()[:200])
    names = [row[3:] for row in listed.stdout.split("\0") if row]
    present = [name for name in names if (repo / name).is_file()]
    if present:
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            with tarfile.open(tmp, "w:gz") as pack:
                for name in present:
                    pack.add(repo / name, arcname=name)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
    return {"uncommitted": len(names), **({"uncommitted_pack": target.name} if present else {})}


def bundle_one(mount: dict, out_dir: Path) -> dict:
    mount_id = str(mount.get("id") or "")
    repo = Path(str(mount["path"])).expanduser()
    entry = {"id": mount_id, "bundle": f"{safe_name(mount_id)}.bundle", "status": "ok", "error": ""}
    final = out_dir / entry["bundle"]
    tmp = out_dir / f".{entry['bundle']}.tmp"
    try:
        if not repo.is_dir():
            raise RuntimeError("repo_path_missing")
        if _git(repo, "rev-parse", "--git-dir").returncode != 0:
            raise RuntimeError("not_a_git_repo")
        if _git(repo, "rev-parse", "--verify", "-q", "HEAD").returncode != 0:
            entry["status"] = "skipped_empty"
            return entry
        out_dir.mkdir(parents=True, exist_ok=True)
        tmp.unlink(missing_ok=True)
        made = _git(repo, "bundle", "create", str(tmp), "--all")
        if made.returncode != 0:
            raise RuntimeError("bundle_create_failed: " + made.stderr.strip()[:200])
        if _git(repo, "bundle", "verify", str(tmp)).returncode != 0:
            raise RuntimeError("bundle_verify_failed")
        os.replace(tmp, final)
        entry["bytes"] = final.stat().st_size
        entry.update(pack_uncommitted(repo, out_dir / f"{safe_name(mount_id)}.uncommitted.tar.gz"))
    except Exception as exc:
        entry["status"] = "failed"
        entry["error"] = f"{type(exc).__name__}: {exc}"[:240]
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return entry


def _write_bundle(repo: Path, final: Path, *selection: str) -> bool:
    """Create, verify, then replace; False when there is nothing to pack."""
    tmp = final.with_name(f".{final.name}.tmp")
    try:
        made = _git(repo, "bundle", "create", str(tmp), "--all", *selection)
        if made.returncode != 0:
            if "empty bundle" in made.stderr:
                return False
            raise RuntimeError("bundle_create_failed: " + made.stderr.strip()[:200])
        if _git(repo, "bundle", "verify", str(tmp)).returncode != 0:
            raise RuntimeError("bundle_verify_failed")
        os.replace(tmp, final)
        return True
    finally:
        tmp.unlink(missing_ok=True)


def bundle_code_repo(spec: dict, out_dir: Path) -> dict:
    """A monthly bundle of everything and a daily one of what came after it."""
    name, repo = safe_name(str(spec.get("id") or "")), Path(str(spec["path"])).expanduser()
    entry = {"id": str(spec.get("id") or ""), "bundle": f"{name}.bundle", "status": "ok", "error": ""}
    base, later = out_dir / f"{name}.base.bundle", out_dir / entry["bundle"]
    try:
        if _git(repo, "rev-parse", "--verify", "-q", "HEAD").returncode != 0:
            raise RuntimeError("not_a_git_repo_with_commits")
        out_dir.mkdir(parents=True, exist_ok=True)
        tips: list[str] = []
        if base.exists() and time.time() - base.stat().st_mtime < BASE_MAX_AGE:
            heads = _git(repo, "bundle", "list-heads", str(base))
            tips = sorted({line.split()[0] for line in heads.stdout.splitlines() if line.strip()})
            # A tip dropped from the repo since cannot be excluded any more: start over.
            if any(_git(repo, "cat-file", "-e", tip).returncode != 0 for tip in tips):
                tips = []
        if not tips:
            _write_bundle(repo, base)
            later.unlink(missing_ok=True)
        elif not _write_bundle(repo, later, "--not", *tips):
            later.unlink(missing_ok=True)
        entry["base_bytes"] = base.stat().st_size
        entry["bytes"] = later.stat().st_size if later.exists() else 0
        entry.update(pack_uncommitted(repo, out_dir / f"{name}.uncommitted.tar.gz"))
    except Exception as exc:
        entry["status"] = "failed"
        entry["error"] = f"{type(exc).__name__}: {exc}"[:240]
    return entry


def write_status(state_root: Path, entries: list[dict], config_error: str) -> dict:
    status = {"schema": SCHEMA, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
              "config_error": config_error, "mounts": entries,
              "failed": [e["id"] for e in entries if e["status"] == "failed"] + (["<config>"] if config_error else [])}
    path = state_root / "knowledge-plane" / "bundle-status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return status


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--state-root", default=os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or str(Path.home() / ".evolving-profile"))
    ap.add_argument("--dry-run", action="store_true", help="list what would be bundled; write nothing")
    ap.add_argument("--strict", action="store_true", help="exit 1 when any mount failed")
    args = ap.parse_args(argv)
    root = Path(args.state_root)
    out_dir = root / "knowledge-plane" / "bundles"
    try:
        mounts = load_mounts(root)
        config_error = ""
    except Exception as exc:
        mounts, config_error = [], f"{type(exc).__name__}: {exc}"[:200]
    try:
        code_repos = load_code_repos(root)
    except Exception as exc:
        code_repos, config_error = [], (config_error + f" {CODE_REPOS}: {type(exc).__name__}: {exc}").strip()[:200]
    if args.dry_run:
        print(json.dumps({"dry_run": True, "config_error": config_error, "mounts": [
            {"id": m.get("id"), "repo_exists": Path(str(m["path"])).expanduser().is_dir(),
             "target": str(out_dir / f"{safe_name(str(m.get('id') or ''))}.bundle")} for m in [*mounts, *code_repos]]},
            ensure_ascii=False, indent=2))
        return 0
    entries = [bundle_one(m, out_dir) for m in mounts] + [bundle_code_repo(r, out_dir) for r in code_repos]
    status = write_status(root, entries, config_error)
    print(json.dumps(status, ensure_ascii=False))
    return 1 if args.strict and status["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
