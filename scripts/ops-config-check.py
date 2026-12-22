#!/usr/bin/env python3
"""Operations and configuration consistency check (read-only).

Looks for the small, silent mistakes that otherwise cost a few cents or a few hours every day:

  launchd         every scheduled job / resident service of EP (com.evolving-profile.*, com.ccy.kb.*): the program,
                  its scripts, working directory and the folders of its log files must exist; a path that runs
                  through a dated folder (".../2026-11-01-22-30-00/...") is the pattern a clean-up once deleted
                  underneath a running job; leftover ".pre-*" / ".bak*" copies next to the live plist are listed.
  env             a profile env file that sets the same key twice with different values (the last one wins and the
                  first is a trap); a model base URL that is plainly a web page (documentation host / path).
  providers       the same address screening for providers.primary / providers.fallbacks in runtime-settings.json.
  config-drift    repository config/*.json against the installed runtime/config copy.
  doc-keys        EVOLVING_PROFILE_* keys that the configuration docs mention but no code reads.
  repo            untracked files that are neither committed nor ignored; a git author e-mail that carries the host name.

Nothing is written. Exit 0 always unless --strict (then 1 when a warn/critical finding exists); the health watch and
release-check consume the --json form.

    ops-config-check.py [--state-root DIR] [--repo DIR] [--agents-dir DIR] [--json] [--strict]
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

PLIST_PREFIXES = ("com.evolving-profile.", "com.ccy.kb.")
DATED_PATH = re.compile(r"/(?:19|20)\d\d[-_]\d\d[-_]\d\d(?:[-_T0-9]*)(?=/|$)")
RESIDUE = re.compile(r"\.(pre-[\w-]+|bak[\w-]*|previous|orig)$")
DOC_HOSTS = ("docs.", "doc.", "help.", "support.")
DOC_PATH_HINTS = ("get-api-key", "/docs", "/doc/", "/help", "/guide", "/zh/", "/en/", "/model-studio")
KEY = re.compile(r"EVOLVING_PROFILE_[A-Z0-9_]*[A-Z0-9]")
CODE_SUFFIXES = {".py", ".zsh", ".sh", ".ts", ".tsx", ".js", ".mjs", ".cjs", ".plist"}
SKIP_DIRS = {"node_modules", ".git", ".next", "__pycache__", ".venv", "venv", "standalone", ".pytest_cache"}


def finding(fid, level, message, fix=None):
    row = {"id": fid, "level": level, "message": message}
    if fix:
        row["fix"] = fix
    return row


def endpoint_problem(base_url) -> str | None:
    """Same screening the model router applies at start-up (api/.../engine/multi_llm.py endpoint_problem)."""
    text = str(base_url or "").strip()
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "not an http(s) address"
    host, path = parsed.hostname.lower(), (parsed.path or "").lower()
    if host.startswith(DOC_HOSTS):
        return f"host {host} is a documentation or website host"
    if path.endswith((".html", ".htm", ".php")):
        return "path is a web page"
    for hint in DOC_PATH_HINTS:
        if hint in path:
            return f"path contains {hint!r}, which belongs to a documentation page"
    return None


# ---------------------------------------------------------------- launchd
def _paths_of(plist: dict) -> list[tuple[str, str]]:
    found = []
    for i, arg in enumerate(plist.get("ProgramArguments") or []):
        if isinstance(arg, str) and arg.startswith(("/", "~")):
            found.append((f"ProgramArguments[{i}]", arg))
    if plist.get("Program"):
        found.append(("Program", str(plist["Program"])))
    if plist.get("WorkingDirectory"):
        found.append(("WorkingDirectory", str(plist["WorkingDirectory"])))
    for key in ("StandardOutPath", "StandardErrorPath"):
        if plist.get(key):
            found.append((key, str(plist[key])))
    for name, value in sorted((plist.get("EnvironmentVariables") or {}).items()):
        if isinstance(value, str) and value.startswith("/") and "://" not in value:
            for part in value.split(":"):
                found.append((f"env:{name}", part))
    return found


def check_launchd(agents_dir: Path) -> list[dict]:
    out = []
    if not agents_dir.is_dir():
        return [finding("launchd:no_agents_dir", "info", f"{agents_dir} does not exist")]
    for path in sorted(agents_dir.iterdir()):
        name = path.name
        if not name.startswith(PLIST_PREFIXES):
            continue
        label = name.split(".plist")[0]
        if not name.endswith(".plist"):
            if RESIDUE.search(name.split(".plist", 1)[-1]) or ".plist." in name:
                out.append(finding(f"launchd:residue:{name}", "info", f"leftover copy next to the live job: {name}",
                                   fix=f"mv '{path}' ~/.evolving-profile/backups/launchd-residue/"))
            continue
        try:
            plist = plistlib.loads(path.read_bytes())
        except Exception as exc:  # noqa: BLE001
            out.append(finding(f"launchd:unreadable:{label}", "warn", f"{name} cannot be parsed: {type(exc).__name__}"))
            continue
        for where, raw in _paths_of(plist):
            target = Path(os.path.expanduser(raw))
            is_log = where in ("StandardOutPath", "StandardErrorPath")
            probe = target.parent if is_log else target
            if not probe.exists():
                out.append(finding(f"launchd:missing_path:{label}:{where}", "warn" if not is_log else "info",
                                   f"{label}: {where} -> {raw} does not exist" + (" (parent folder)" if is_log else "")))
            if DATED_PATH.search(raw) and not is_log:
                out.append(finding(f"launchd:dated_path:{label}:{where}", "warn",
                                   f"{label}: {where} runs through a dated folder ({raw}); a clean-up of old dated folders "
                                   "would break this job",
                                   fix="move the script under ~/.evolving-profile/ and point the job there"))
    return out


# ---------------------------------------------------------------- env files and providers
def parse_env(text: str) -> list[tuple[str, str]]:
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        rows.append((key, value))
    return rows


def check_env_file(path: Path) -> list[dict]:
    out = []
    if not path.is_file():
        return out
    seen: dict[str, list[str]] = {}
    for key, value in parse_env(path.read_text(encoding="utf-8", errors="replace")):
        seen.setdefault(key, []).append(value)
        if key.endswith("_BASE_URL"):
            problem = endpoint_problem(value)
            if problem:
                out.append(finding(f"env:bad_endpoint:{key}", "warn",
                                   f"{path.name}: {key} is not a model API address ({problem}); every call that reaches it "
                                   "fails first", fix=f"correct or remove {key} in {path}"))
    for key, values in seen.items():
        if len(values) > 1 and len(set(values)) > 1:
            shown = " then ".join(("<secret>" if re.search(r"KEY|TOKEN|SECRET|PASSWORD|DATABASE_URL", key) else v)[:60] for v in values)
            out.append(finding(f"env:duplicate_key:{key}", "warn",
                               f"{path.name}: {key} is set {len(values)} times with different values ({shown}); the last wins",
                               fix=f"delete the earlier line(s) of {key} in {path}"))
    return out


def check_providers(settings_path: Path) -> list[dict]:
    out = []
    try:
        providers = (json.loads(settings_path.read_text(encoding="utf-8")).get("providers")) or {}
    except (OSError, ValueError):
        return out
    rows = [("primary", providers.get("primary") or {})] + [(f"fallbacks[{i}]", row) for i, row in enumerate(providers.get("fallbacks") or [])]
    for where, row in rows:
        if isinstance(row, dict):
            problem = endpoint_problem(row.get("base_url"))
            if problem:
                out.append(finding(f"providers:bad_endpoint:{where}", "warn",
                                   f"{settings_path.name}: providers.{where} ({row.get('name')}) base_url is not a model API "
                                   f"address ({problem})", fix=f"correct or remove providers.{where} in {settings_path}"))
    return out


# ---------------------------------------------------------------- repository vs installed config
def _canon(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def check_config_drift(repo: Path, state_root: Path) -> list[dict]:
    out = []
    live = state_root / "runtime" / "config"
    if not live.is_dir() or not (repo / "config").is_dir():
        return out
    for path in sorted((repo / "config").glob("*.json")):
        mate = live / path.name
        if mate.is_file() and _canon(path) != _canon(mate):
            out.append(finding(f"config-drift:{path.name}", "info",
                               f"config/{path.name} differs from the installed runtime/config copy (content, not formatting)",
                               fix="compare the two first: the installed copy may hold deliberate local values "
                                   "(scripts/deploy-runtime.py merges repository changes and keeps them)"))
    return out


# ---------------------------------------------------------------- docs against code
def _keys_in(root: Path, suffixes, rels) -> set[str]:
    found: set[str] = set()
    for rel in rels:
        base = root / rel
        if not base.exists():
            continue
        files = [base] if base.is_file() else (Path(d) / f for d, dirs, fs in os.walk(base) for f in fs
                                               if not dirs.__setitem__(slice(None), [x for x in dirs if x not in SKIP_DIRS]))
        for file in files:
            if file.suffix in suffixes and not file.name.startswith("test_") and ".test." not in file.name:
                try:
                    found |= set(KEY.findall(file.read_text(encoding="utf-8", errors="ignore")))
                except OSError:
                    continue
    return found


def check_doc_keys(repo: Path) -> list[dict]:
    docs = _keys_in(repo, {".md"}, ["docs", "README.md", "README-中文.md"])
    code = _keys_in(repo, CODE_SUFFIXES, ["api", "guidance", "host-adapter", "controller", "status", "events", "scripts", "v6",
                                         "claude-code", "console", "evolving-client", "ham-os"])
    # keys that docs mention as prefixes or examples of other tools are tolerated when they are a prefix of a code key
    dead = sorted(k for k in docs - code if not any(c.startswith(k) for c in code))
    return [finding(f"doc-keys:documented_but_unread:{k}", "warn", f"docs mention {k} but no code reads it",
                    fix="remove it from the configuration docs, or restore the reader") for k in dead]


# ---------------------------------------------------------------- repository hygiene
def _git(repo: Path, *args) -> str | None:
    import subprocess
    try:
        done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def check_repo_hygiene(repo: Path) -> list[dict]:
    """Untracked files that are neither committed nor ignored (a result file left behind is easy to ship by accident or lose),
    and a commit identity that carries the machine's host name (it ends up in public history)."""
    out = []
    if _git(repo, "rev-parse", "--is-inside-work-tree") is None:
        return out
    status = _git(repo, "status", "--porcelain", "--untracked-files=normal") or ""
    untracked = [line[3:] for line in status.splitlines() if line.startswith("??")]
    for path in untracked[:10]:
        out.append(finding(f"repo:untracked:{path}", "info", f"{path} is neither committed nor ignored",
                           fix=f"git add '{path}' (or add it to .gitignore)"))
    email = (_git(repo, "config", "user.email") or "").strip()
    # The identity only leaks once commits are pushed; a repo with no remote (the
    # local state repo ~/.evolving-profile) never publishes, so it is not a finding.
    published = bool((_git(repo, "remote") or "").strip())
    if published and not email:
        out.append(finding("repo:author_email_unset", "warn",
                           "git user.email is not configured, so git builds one from this machine's host name (user@host.local) "
                           "and every commit exposes it in public history",
                           fix="git config --global user.email '<id>+<login>@users.noreply.github.com' (history stays as is)"))
    if published and email and (email.endswith((".local", ".lan", ".home", ".localdomain")) or "@localhost" in email):
        out.append(finding("repo:author_email_has_hostname", "warn",
                           "git user.email carries this machine's host name; every new commit exposes it in public history",
                           fix="git config user.email '<id>+<login>@users.noreply.github.com' (history stays as is; a local mailmap "
                               "file via 'git config mailmap.file <path>' only changes how git log displays old commits)"))
    return out


def run(state_root: Path, repo: Path, agents_dir: Path) -> dict:
    findings = []
    findings += check_launchd(agents_dir)
    findings += check_env_file(state_root / "profiles" / "evolving-profile-api.env")
    findings += check_env_file(state_root / "config" / "retrieval-models.env")
    findings += check_providers(state_root / "config" / "runtime-settings.json")
    findings += check_config_drift(repo, state_root)
    findings += check_doc_keys(repo)
    findings += check_repo_hygiene(repo)
    worst = "ok"
    for f in findings:
        if f["level"] == "critical" or (f["level"] == "warn" and worst != "critical"):
            worst = f["level"]
    return {"schema": "ep.ops-config-check.v1", "status": worst, "findings": findings}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--state-root", type=Path, default=Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile"))
    ap.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    ap.add_argument("--agents-dir", type=Path, default=Path.home() / "Library" / "LaunchAgents")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--strict", action="store_true")
    args = ap.parse_args()
    report = run(args.state_root, args.repo, args.agents_dir)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        for f in report["findings"]:
            print(f"[{f['level']:5s}] {f['id']}: {f['message']}" + (f"\n         fix: {f['fix']}" if f.get("fix") else ""))
        print(f"ops config check: {report['status']} ({len(report['findings'])} finding(s))")
    return 1 if args.strict and report["status"] != "ok" else 0


if __name__ == "__main__":
    sys.exit(main())
